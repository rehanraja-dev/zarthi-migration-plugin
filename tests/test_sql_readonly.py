import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "scripts"))
import zmstub  # noqa: E402

(sq,) = zmstub.load("sql_readonly")
KEY = "fake-app-key-0123456789abcdef"
CFG = {"envs": {"dev": {"db": {"host": "db.example.invalid", "port": 5432, "dbname": "app", "user": "ro"},
                        "app_key_source": {"service": "objectives", "property": "objectives.app.id"}}}}


def proc(code=0, out="", err=""):
    return mock.Mock(returncode=code, stdout=out, stderr=err)


def run(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = sq.main(argv)
    return code, out.getvalue(), err.getvalue()


class ValidateTest(unittest.TestCase):
    ACCEPT = [
        "SELECT count(*) FROM requests WHERE in_record_id IN (1, 2);",
        "WITH a AS (SELECT id FROM t) SELECT coalesce(x::numeric(10,2), 0) FROM a -- trailing comment",
        "select cast(a as varchar(10)), extract(year from b) from t where exists (select 1 from u)",
        "SELECT row_number() OVER (PARTITION BY a ORDER BY b), json_agg(t) FILTER (WHERE x) FROM t",
        "SELECT 'a;b -- not a comment' AS x, \"Weird Col\" FROM t /* c ; */",
        "SELECT pg_catalog.lower(name) FROM t",
    ]
    REJECT = {
        "SELECT 1; SELECT 2": "one statement",
        "DELETE FROM t": "must start",
        "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d": "DELETE",
        "SELECT * INTO x FROM t": "INTO",
        "SELECT pg_sleep(10)": "allowlist",
        "SELECT current_setting('app.CURRENT_APP_ID')": "allowlist",
        "SELECT public.f(1)": "schema-qualified",
        "SELECT :'appkey'": "psql variable",
        "SELECT 1 \\! ls": "backslash",
        "SELECT $$x$$": "dollar",
        "SELECT * FROM t FOR UPDATE": "UPDATE",
        "SELECT set_config('a', 'b', false)": "allowlist",
        "SELECT \"f\"(1)": "quoted",
        "SELECT 1 /* open": "unterminated",
        "SELECT 'open": "unterminated",
        "   ": "empty",
        "SET ROLE admin": "must start",
    }

    def test_accept(self):
        for q in self.ACCEPT:
            with self.subTest(q=q):
                clean = sq.validate_sql(q)
                self.assertNotIn("--", clean.replace("'a;b -- not a comment'", ""))
                self.assertFalse(clean.endswith(";"))

    def test_reject(self):
        for q, why in self.REJECT.items():
            with self.subTest(q=q):
                with self.assertRaises(sq.SqlRejected) as cm:
                    sq.validate_sql(q)
                self.assertIn(why.lower(), str(cm.exception).lower())


class RunQueryTest(unittest.TestCase):
    DB = CFG["envs"]["dev"]["db"]

    def test_key_only_in_stdin_and_rows_keep_nulls(self):
        out = 'ok\n[{"id":1,"name":null}, \n {"id":2,"name":""}]\n'
        with mock.patch.object(sq.shutil, "which", return_value="/usr/bin/psql"), \
                mock.patch.object(sq.subprocess, "run", return_value=proc(0, out)) as run_:
            rows, truncated = sq.run_query(self.DB, "SELECT id, name FROM t", KEY, max_rows=5)
        self.assertEqual(rows, [{"id": 1, "name": None}, {"id": 2, "name": ""}])
        self.assertFalse(truncated)
        argv = run_.call_args[0][0]
        self.assertNotIn(KEY, " ".join(argv))
        self.assertEqual(argv[:6], ["psql", "-X", "-q", "-A", "-t", "-w"])
        script = run_.call_args[1]["input"]
        self.assertEqual(script.count(KEY), 1)
        self.assertTrue(script.startswith("\\set appkey '%s'" % KEY))
        self.assertIn("BEGIN READ ONLY;", script)
        self.assertIn("SET LOCAL statement_timeout = 60000;", script)
        self.assertIn(":'appkey'", script)
        self.assertIn('LIMIT 6) "__zmig_row__";', script)
        self.assertTrue(script.rstrip().endswith("ROLLBACK;"))

    def test_row_alias_cannot_collide_with_user_columns(self):
        # Pilot bug: json_agg(t) over "(...) t" returned the column named t, not the row.
        script = sq.build_script("SELECT 1 AS t, 2 AS zq, 3 AS d", KEY, max_rows=5, timeout_s=60)
        self.assertIn('json_agg("__zmig_row__")', script)
        self.assertNotIn("json_agg(t)", script)
        self.assertNotIn(") zq ", script)

    def test_truncation(self):
        out = "ok\n" + json.dumps([{"i": i} for i in range(4)])
        with mock.patch.object(sq.shutil, "which", return_value="/usr/bin/psql"), \
                mock.patch.object(sq.subprocess, "run", return_value=proc(0, out)):
            rows, truncated = sq.run_query(self.DB, "SELECT i FROM t", KEY, max_rows=3)
        self.assertEqual(len(rows), 3)
        self.assertTrue(truncated)

    def test_connect_failure_and_scrub(self):
        err = 'psql: error: connection to server at "db" failed: timeout expired (key %s)' % KEY
        with mock.patch.object(sq.shutil, "which", return_value="/usr/bin/psql"), \
                mock.patch.object(sq.subprocess, "run", return_value=proc(2, "", err)):
            with self.assertRaises(sq.DbUnavailable) as cm:
                sq.run_query(self.DB, "SELECT 1", KEY)
        self.assertNotIn(KEY, str(cm.exception))
        self.assertIn("<redacted>", str(cm.exception))

    def test_query_error_is_findings(self):
        err = "psql:<stdin>:4: ERROR:  relation \"nope\" does not exist\nLINE 1: SELECT '%s'" % KEY
        with mock.patch.object(sq.shutil, "which", return_value="/usr/bin/psql"), \
                mock.patch.object(sq.subprocess, "run", return_value=proc(3, "", err)):
            with self.assertRaises(sq.QueryFailed) as cm:
                sq.run_query(self.DB, "SELECT 1 FROM nope", KEY)
        self.assertNotIn(KEY, str(cm.exception))

    def test_unsafe_key_refused(self):
        with self.assertRaises(sq.DbUnavailable):
            sq.build_script("SELECT 1", "bad'key", 10, 5)


class MainTest(unittest.TestCase):
    def stub(self, approvals=(("db_read", "dev"),)):
        return zmstub.use(zmstub.make_stub(cfg=CFG, approvals=approvals,
                                           secrets={("objectives", "objectives.app.id"): KEY}), sq)

    def test_rejected_statement_exit_1_without_approval_or_psql(self):
        s = self.stub(approvals=())
        with mock.patch.object(sq.subprocess, "run") as run_:
            code, _, err = run(["--env", "dev", "--query", "UPDATE t SET a = 1"])
        self.assertEqual(code, 1)
        self.assertIn("rejected", err)
        run_.assert_not_called()
        self.assertEqual(s.approval_calls, [])

    def test_approval_missing_77(self):
        s = self.stub(approvals=())
        with mock.patch.object(sq.subprocess, "run") as run_:
            code, _, _ = run(["--env", "dev", "--query", "SELECT 1"])
        self.assertEqual(code, 77)
        run_.assert_not_called()
        self.assertEqual(s.approval_calls, [("db_read", "dev", False)])

    def test_happy_json_and_event(self):
        s = self.stub()
        with mock.patch.object(sq.shutil, "which", return_value="/usr/bin/psql"), \
                mock.patch.object(sq.subprocess, "run", return_value=proc(0, 'ok\n[{"a":null}]\n')):
            code, out, _ = run(["--env", "dev", "--query", "SELECT a FROM t", "--json"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["rows"], [{"a": None}])
        self.assertEqual(s.events[-1]["tool"], "sql_readonly")
        self.assertNotIn(KEY, json.dumps(s.events))

    def test_connect_failure_exit_75(self):
        self.stub()
        with mock.patch.object(sq.shutil, "which", return_value="/usr/bin/psql"), \
                mock.patch.object(sq.subprocess, "run",
                                  return_value=proc(2, "", "could not connect to server: %s" % KEY)):
            code, out, err = run(["--env", "dev", "--query", "SELECT 1"])
        self.assertEqual(code, 75)
        self.assertNotIn(KEY, out + err)

    def test_psql_missing_exit_75(self):
        self.stub()
        with mock.patch.object(sq.shutil, "which", return_value=None):
            code, _, _ = run(["--env", "dev", "--query", "SELECT 1"])
        self.assertEqual(code, 75)

    def test_file_and_check_only(self):
        self.stub(approvals=())
        with tempfile.NamedTemporaryFile("w", suffix=".sql", delete=False) as fh:
            fh.write("-- comment\nSELECT count(*) FROM t;\n")
        try:
            code, out, _ = run(["--env", "dev", "--file", fh.name, "--check-only"])
        finally:
            os.unlink(fh.name)
        self.assertEqual(code, 0)
        self.assertIn("accepted", out)

    def test_help(self):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            sq.main(["--help"])
        self.assertEqual(cm.exception.code, 0)


if __name__ == "__main__":
    unittest.main()
