import contextlib
import hashlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "scripts"))
import zmstub  # noqa: E402

gr, introspect, sql_readonly, cv = zmstub.load("gql_replay", "introspect", "sql_readonly", "check_variables")
APP = zmstub.FIXTURES / "app"
KEY = "fake-app-key-0123456789abcdef"


def http_response(payload):
    cm = mock.MagicMock()
    cm.__enter__.return_value.read.return_value = json.dumps(payload).encode()
    return cm


class CompareTest(unittest.TestCase):
    def test_null_is_not_empty_string_or_zero(self):
        self.assertEqual(gr.scalar_equal(None, None), (True, False))
        self.assertFalse(gr.scalar_equal(None, "")[0])
        self.assertFalse(gr.scalar_equal(0, None)[0])
        self.assertFalse(gr.scalar_equal(False, 0)[0])
        self.assertEqual(gr.scalar_equal("123", 123), (True, True))  # BigInt rendered as string
        self.assertEqual(gr.scalar_equal(1, 1.0), (True, False))
        self.assertFalse(gr.scalar_equal("12a", 12)[0])

    def test_keyed_compare_missing_extra_and_field_diff(self):
        exp = [{"in_record_id": 1, "name": None}, {"in_record_id": 2, "name": "b"}, {"in_record_id": 3, "name": "c"}]
        act = [{"inRecordId": "1", "name": ""}, {"inRecordId": "2", "name": "b"}, {"inRecordId": "4", "name": "d"}]
        r = gr.compare_results(exp, act, "inRecordId")
        self.assertFalse(r["pass"])
        self.assertEqual((r["mode"], r["missing"], r["extra"], r["mismatched_rows"]), ("keyed", 1, 1, 1))
        whys = [d["why"] for d in r["diffs"]]
        self.assertIn("row missing in actual", whys)
        self.assertIn("extra row in actual", whys)
        self.assertIn({"path": "[inRecordId=1].name", "expected": None, "actual": "", "why": "value differs"},
                      r["diffs"])

    def test_first_five_diffs_only_and_sampling(self):
        exp = [{"id": i, "v": i} for i in range(50)]
        act = [{"id": i, "v": i + 1} for i in range(50)]
        r = gr.compare_results(exp, act, "id")
        self.assertEqual(len(r["diffs"]), 5)
        self.assertEqual(r["diff_count"], 50)
        r = gr.compare_results(exp, act, "id", sample=10)
        self.assertEqual(r["compared"], 10)
        self.assertEqual(r["diff_count"], 10)

    def test_pass_and_unkeyed(self):
        r = gr.compare_results({"a": [1, {"b": None}]}, {"a": [1, {"b": None}], "extra": 1})
        self.assertTrue(r["pass"])
        r = gr.compare_results([1, 2], [1, 2, 3])
        self.assertFalse(r["pass"])

    def test_get_path(self):
        self.assertEqual(gr.get_path({"a": {"b": [{"c": 5}]}}, "a.b.0.c"), 5)
        self.assertIsNone(gr.get_path({"a": None}, "a.b"))


class MainTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.cfg = {"app_repo": str(APP), "sample_size": 300, "dev_user_uuid": "user-1",
                    "envs": {"dev": {"graphql_url": "https://graphql.example.invalid/graphql",
                                     "db": {"host": "h", "dbname": "d", "user": "u"},
                                     "app_key_source": {"service": "demo", "property": "demo.app.id"},
                                     "user_uuid_source": "config:dev_user_uuid"}}}
        self.stub = zmstub.make_stub(cfg=self.cfg, ledger=self.tmp, active=("demo", "post-demo-list"),
                                     approvals={("net_read", "dev")},
                                     secrets={("demo", "demo.app.id"): KEY})
        zmstub.use(self.stub, gr, introspect, sql_readonly, cv)
        self.ledger_calls = []
        patcher = mock.patch.object(gr, "record_in_ledger",
                                    side_effect=lambda *a: self.ledger_calls.append(a))
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = gr.main(argv)
        return code, out.getvalue(), err.getvalue()

    def write(self, name, obj):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as fh:
            fh.write(obj if isinstance(obj, str) else json.dumps(obj))
        return p

    def test_refuses_mutation_before_network(self):
        with mock.patch.object(introspect.urllib.request, "urlopen") as op:
            code, _, err = self.run_main(["--env", "dev", "--doc", "demo-create"])
        self.assertEqual(code, 1)
        self.assertIn("refused", err)
        op.assert_not_called()

    def test_approval_missing_77(self):
        self.stub.require_approval = lambda *a, **k: (_ for _ in ()).throw(zmstub.ApprovalMissing("no"))
        with mock.patch.object(introspect.urllib.request, "urlopen") as op:
            code, _, _ = self.run_main(["--env", "dev", "--doc", "demo-list"])
        self.assertEqual(code, 77)
        op.assert_not_called()

    def test_compare_sql_needs_db_read(self):
        sqlf = self.write("q.sql", "SELECT in_record_id FROM requests")
        with mock.patch.object(introspect.urllib.request, "urlopen") as op:
            code, _, _ = self.run_main(["--env", "dev", "--doc", "demo-list", "--compare-sql", "@" + sqlf])
        self.assertEqual(code, 77)
        op.assert_not_called()

    def test_pass_with_expect_saves_evidence(self):
        resp = {"data": {"allRequests": {"nodes": [{"inRecordId": "10", "subject": None}]}}}
        expect = self.write("exp.json", [{"inRecordId": 10, "subject": None}])
        with mock.patch.object(introspect.urllib.request, "urlopen", return_value=http_response(resp)) as op:
            code, out, _ = self.run_main(["--env", "dev", "--doc", "demo-list", "--vars", '{"ids": ["10"]}',
                                          "--expect", "@" + expect, "--key-path", "allRequests.nodes"])
        self.assertEqual(code, 0, out)
        self.assertTrue(out.startswith("PASS"))
        req = op.call_args[0][0]
        body = json.loads(req.data)
        self.assertNotIn("scalar", body["query"])
        self.assertIn("fragment ReqParts", body["query"])
        self.assertEqual(body["variables"], {"ids": ["10"]})
        headers = {k.lower(): v for k, v in req.header_items()}
        self.assertEqual(headers["x-app-id"], KEY)
        self.assertEqual(headers["x-user-id"], "user-1")
        ev_dir = Path(self.tmp) / "endpoints/demo/post-demo-list/evidence"
        files = list(ev_dir.glob("replay-demo-list-dev-*.json"))
        self.assertEqual(len(files), 1)
        sha = hashlib.sha256(files[0].read_bytes()).hexdigest()
        self.assertNotIn(KEY, files[0].read_text())
        claim, kind, source = self.ledger_calls[0]
        self.assertEqual(kind, "replay")
        self.assertEqual(source, "evidence/%s#%s" % (files[0].name, sha))
        self.assertIn("PASS", claim)
        self.assertNotIn(KEY, out)

    def test_fail_on_graphql_errors_and_diff(self):
        resp = {"data": {"allRequests": {"nodes": [{"inRecordId": "10", "subject": ""}]}},
                "errors": [{"message": "partial failure"}]}
        expect = self.write("exp.json", {"data": {"allRequests": {"nodes": [{"inRecordId": 10, "subject": None}]}}})
        with mock.patch.object(introspect.urllib.request, "urlopen", return_value=http_response(resp)):
            code, out, _ = self.run_main(["--env", "dev", "--doc", "demo-list", "--expect", "@" + expect,
                                          "--key-path", "allRequests.nodes", "--json"])
        self.assertEqual(code, 1)
        data = json.loads(out)
        self.assertEqual(data["verdict"], "FAIL")
        self.assertEqual(data["comparison"]["graphql_errors"], ["partial failure"])
        self.assertEqual(data["comparison"]["diffs"][0]["path"], "[inRecordId=10].subject")
        self.assertEqual(self.ledger_calls[0][1], "check")

    def test_compare_sql_uses_readonly_runner(self):
        self.stub = zmstub.use(zmstub.make_stub(
            cfg=self.cfg, ledger=self.tmp, active=("demo", "post-demo-list"),
            approvals={("net_read", "dev"), ("db_read", "dev")},
            secrets={("demo", "demo.app.id"): KEY}), gr, introspect, sql_readonly, cv)
        sqlf = self.write("q.sql", "SELECT in_record_id, subject FROM requests")
        resp = {"data": {"allRequests": {"nodes": [{"inRecordId": "10", "subject": "s"}]}}}
        psql = mock.Mock(returncode=0, stdout='ok\n[{"in_record_id":10,"subject":"s"}]\n', stderr="")
        with mock.patch.object(introspect.urllib.request, "urlopen", return_value=http_response(resp)), \
                mock.patch.object(sql_readonly.shutil, "which", return_value="/usr/bin/psql"), \
                mock.patch.object(sql_readonly.subprocess, "run", return_value=psql) as run_:
            code, out, _ = self.run_main(["--env", "dev", "--doc", "demo-list", "--compare-sql", "@" + sqlf,
                                          "--key-path", "allRequests.nodes"])
        self.assertEqual(code, 0, out)
        self.assertNotIn(KEY, " ".join(run_.call_args[0][0]))

    def test_network_failure_75(self):
        with mock.patch.object(introspect.urllib.request, "urlopen",
                               side_effect=urllib.error.URLError("no route %s" % KEY)):
            code, out, err = self.run_main(["--env", "dev", "--doc", "demo-list"])
        self.assertEqual(code, 75)
        self.assertNotIn(KEY, out + err)

    def test_no_active_endpoint_and_unknown_doc(self):
        self.stub.active_endpoint = lambda: None
        self.assertEqual(self.run_main(["--env", "dev", "--doc", "demo-list"])[0], 2)
        self.stub.active_endpoint = lambda: ("demo", "x")
        self.assertEqual(self.run_main(["--env", "dev", "--doc", "nope"])[0], 2)

    def test_help(self):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            gr.main(["--help"])
        self.assertEqual(cm.exception.code, 0)


class LedgerRecordTest(unittest.TestCase):
    def test_record_in_ledger_calls_add_evidence(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        Path(tmp, "ledger.py").write_text("")
        with mock.patch.object(gr, "HERE", tmp), \
                mock.patch.object(gr.subprocess, "run", return_value=mock.Mock(returncode=0)) as run_:
            self.assertIsNone(gr.record_in_ledger("claim", "replay", "evidence/x.json#abc"))
        argv = run_.call_args[0][0]
        self.assertEqual(argv[1:4], ["-I", os.path.join(tmp, "ledger.py"), "add-evidence"])
        self.assertIn("--kind", argv)
        self.assertEqual(argv[argv.index("--source") + 1], "evidence/x.json#abc")


class IntrospectTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.cfg = {"envs": {"dev": {"graphql_url": "https://graphql.example.invalid/graphql",
                                     "app_key_source": {"service": "demo", "property": "demo.app.id"},
                                     "user_uuid_source": "config:dev_user_uuid"}}, "dev_user_uuid": ""}
        self.stub = zmstub.use(zmstub.make_stub(cfg=self.cfg, ledger=self.tmp, approvals={("net_read", "dev")},
                                                secrets={("demo", "demo.app.id"): KEY}), introspect)

    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = introspect.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_fetch_caches_and_prints_types(self):
        schema = json.loads((zmstub.FIXTURES / "ledger/cache/schema-dev.json").read_text())["schema"]
        with mock.patch.object(introspect.urllib.request, "urlopen",
                               return_value=http_response({"data": {"__schema": schema}})) as op:
            code, out, _ = self.run_main(["--env", "dev", "--types", "RequestCondition,Nope"])
        self.assertEqual(code, 0)
        self.assertIn("refRequestsInRecordId: BigInt", out)
        self.assertIn("Nope: not in schema", out)
        headers = {k.lower(): v for k, v in op.call_args[0][0].header_items()}
        self.assertEqual(headers["x-skip-permission"], "true")
        self.assertTrue(Path(self.tmp, "cache/schema-dev.json").is_file())
        with mock.patch.object(introspect.urllib.request, "urlopen") as op2:  # cache hit: no network
            self.stub.require_approval = mock.Mock(side_effect=zmstub.ApprovalMissing("x"))
            code, out, _ = self.run_main(["--env", "dev", "--types", "Request"])
        self.assertEqual(code, 0)
        op2.assert_not_called()

    def test_errors(self):
        with mock.patch.object(introspect.urllib.request, "urlopen", side_effect=OSError("down")):
            self.assertEqual(self.run_main(["--env", "dev"])[0], 75)
        self.stub.require_approval = mock.Mock(side_effect=zmstub.ApprovalMissing("x"))
        self.assertEqual(self.run_main(["--env", "dev", "--refresh"])[0], 77)

    def test_diff(self):
        a = {"types": [{"name": "A", "fields": [{"name": "x", "type": {"kind": "SCALAR", "name": "Int"}}]},
                       {"name": "OnlyA", "fields": []}]}
        b = {"types": [{"name": "A", "fields": [{"name": "x", "type": {"kind": "SCALAR", "name": "String"}}]}]}
        d = introspect.diff_schemas(a, b, "dev", "stage")
        self.assertEqual(d["only_dev"], ["OnlyA"])
        self.assertEqual(d["fields"]["A"]["x"], {"dev": "Int", "stage": "String"})



class IntrospectCompactTest(unittest.TestCase):
    """Pilot fix 6: compact type listing hides connection args and many-to-many shortcuts."""
    SCHEMA = {"types": [{"name": "Meeting", "kind": "OBJECT", "fields": [
        {"name": "title", "args": [], "type": {"kind": "SCALAR", "name": "JSON"}},
        {"name": "participants", "args": [{"name": "first", "type": {"kind": "SCALAR", "name": "Int"}},
                                          {"name": "orderBy", "type": {"kind": "SCALAR", "name": "X"}}],
         "type": {"kind": "OBJECT", "name": "ParticipantConnection"}},
        {"name": "usersByX", "args": [{"name": "first", "type": {"kind": "SCALAR", "name": "Int"}}],
         "type": {"kind": "OBJECT", "name": "MeetingUsersByXManyToManyConnection"}}]}]}

    def test_compact_and_full(self):
        compact = "\n".join(introspect.describe_types(self.SCHEMA, ["Meeting"]))
        self.assertIn("participants(…): ParticipantConnection", compact)
        self.assertNotIn("usersByX", compact)
        self.assertIn("+1 many-to-many", compact)
        full = "\n".join(introspect.describe_types(self.SCHEMA, ["Meeting"], full=True))
        self.assertIn("first: Int", full)
        self.assertIn("usersByX", full)


class BatchHelpersTest(unittest.TestCase):
    """Pilot fix 5: explode/project/composite ids make bulk parity possible without a harness."""
    ROWS = [{"inRecordId": 1, "parts": {"nodes": [{"inRecordId": 10, "user": {"genFullName": "A"}},
                                                  {"inRecordId": 11, "user": None}]}},
            {"inRecordId": 2, "parts": {"nodes": []}}]

    def test_explode_left_join_and_project(self):
        rows = gr.explode_rows(self.ROWS, "parts.nodes:p")
        self.assertEqual(len(rows), 3)
        self.assertIsNone(rows[2]["p"])
        proj = gr.project_rows(rows, ["inRecordId", "p.inRecordId", "p.user.genFullName"])
        self.assertEqual(proj, [{"inRecordId": 1, "p.inRecordId": 10, "p.user.genFullName": "A"},
                                {"inRecordId": 1, "p.inRecordId": 11, "p.user.genFullName": None},
                                {"inRecordId": 2, "p.inRecordId": None, "p.user.genFullName": None}])

    def test_sql_alias_rows_match_projected_rows(self):
        actual = gr.project_rows(gr.explode_rows(self.ROWS, "parts.nodes:p"),
                                 ["inRecordId", "p.inRecordId", "p.user.genFullName"])
        sql_rows = [{"inRecordId": 2, "p.inRecordId": None, "p.user.genFullName": None},
                    {"inRecordId": 1, "p.inRecordId": 11, "p.user.genFullName": None},
                    {"inRecordId": 1, "p.inRecordId": 10, "p.user.genFullName": "A"}]
        expected = gr.project_rows(sql_rows, ["inRecordId", "p.inRecordId", "p.user.genFullName"])
        cmp_ = gr.compare_results(expected, actual, "inRecordId,p.inRecordId")
        self.assertEqual(cmp_["mode"], "keyed")
        self.assertTrue(cmp_["pass"], cmp_["diffs"])
        expected[2]["p.user.genFullName"] = "B"
        self.assertFalse(gr.compare_results(expected, actual, "inRecordId,p.inRecordId")["pass"])

if __name__ == "__main__":
    unittest.main()
