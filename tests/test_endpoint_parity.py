"""v0.6.0 endpoint parity for write units: legacy HTTP baseline -> migrated response -> comparison.
No real network or database: a stub HTTP server on 127.0.0.1 (thread) plays the endpoint, and
sql_readonly.run_query / introspect.env_headers are patched to serve snapshot rows."""
import contextlib
import http.server
import io
import json
import os
import re
import sys
import threading
import time
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard"))
from harness import GuardEnv, zmlib, PLUGIN, CONTROLLER, SVC_CLASS  # noqa: E402

sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
import ledger  # noqa: E402
import endpoint_parity as ep  # noqa: E402

EP = "POST /orders/add-orders/step-1/complete/v0.0.1"
BASE, HEAD = "aaaaaaa1111111", "bbbbbbb2222222"
REQUEST = {"method": "POST", "path": "/orders/add-orders/step-1/complete/v0.0.1",
           "headers": {"user-uuid-id": "{{config.dev_user_uuid}}", "Authorization": "Bearer secret-token"},
           "body": {"requestId": "{{fixture.requestId}}", "data": {"note": "x"}}}
SNAP = ("select 'requests' as zmig_table, id as zmig_id, status from requests where id = {{fixture.requestId}} "
        "union all select 'actionables' as zmig_table, id as zmig_id, status, request_id, created_at "
        "from actionables where request_id = {{fixture.requestId}}")
RULES = {"response": [{"path": "$.result.actionableId", "kind": "generated-id"},
                      {"path": "$.timestamp", "kind": "timestamp"}],
         "db": [{"table": "actionables", "column": "request_id", "kind": "fixture-id"},
                {"table": "actionables", "column": "created_at", "kind": "timestamp"}]}


def pre(rid):
    return [{"zmig_table": "requests", "zmig_id": rid, "status": "NEW"}]


def post(rid, aid, ts, extra=None):
    rows = [{"zmig_table": "requests", "zmig_id": rid, "status": "STEP1"},
            {"zmig_table": "actionables", "zmig_id": aid, "status": "OPEN", "request_id": rid, "created_at": ts}]
    return rows + (extra or [])


def body(aid, ts="2026-12-08T10:00:00Z", **over):
    b = {"message": "Actionable successfully completed", "result": {"actionableId": aid}, "timestamp": ts}
    b.update(over)
    return b


class Stub(http.server.BaseHTTPRequestHandler):
    responses, calls, delay = [], [], 0

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        Stub.calls.append({"path": self.path, "headers": dict(self.headers), "body": self.rfile.read(n)})
        if Stub.delay:
            time.sleep(Stub.delay)
        status, payload = Stub.responses.pop(0) if Stub.responses else (500, {"error": "no stub response"})
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


class EndpointParity(GuardEnv):
    # ------------------------------------------------------------------ fixtures
    def setUp(self):
        super().setUp()
        Stub.responses, Stub.calls, Stub.delay = [], [], 0
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Stub)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.port = self.server.server_address[1]
        self.set_cfg(envs={"dev": {"graphql_url": "https://api.dev.example/graphql", "db": {"host": "h"},
                                   "app_key_source": {"service": "orders", "property": "orders.app.id"}}},
                     dev_user_uuid="user-1",
                     endpoint_parity={"enabled": True, "targets": {"local": "http://127.0.0.1:%d" % self.port},
                                      "allowed_hosts": ["127.0.0.1"]})
        self.assertEqual(self.run_l("init", "orders", EP, "--controller-file", CONTROLLER,
                                    "--controller-method", "m")[0], 0)
        self.slug = zmlib.slugify(EP)
        self.run_l("classify", "--operation", "mutation", "--write-kind", "single-step",
                   "--mechanism", "function-mutation")
        self.put(base_sha=BASE)
        self.db = {"201": [pre(201)]}            # fixture id -> list of row sets returned in order
        p1 = mock.patch.object(ep.introspect, "env_headers", return_value=({}, None))
        p2 = mock.patch.object(ep.sql_readonly, "run_query", side_effect=self.fake_query)
        p3 = mock.patch.object(ep, "git_head", return_value=HEAD)
        p4 = mock.patch.object(ledger, "git", return_value=HEAD)
        p5 = mock.patch.object(zmlib, "parity_worktree", return_value="")
        for p in (p1, p2, p3, p4, p5):
            p.start()
            self.addCleanup(p.stop)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def fake_query(self, db, sql, key, max_rows=1000):
        rid = re.search(r"where id = (\d+)", sql).group(1)
        return self.db[rid].pop(0), False

    def set_cfg(self, **kw):
        self.cfg_obj.update(kw)
        with open(os.path.join(self.data, "config.json"), "w") as f:
            json.dump(self.cfg_obj, f)
        self.cfg = zmlib.load_config()

    def run_l(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = ledger.main(list(argv))
        return rc, out.getvalue()

    def run_ep(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = ep.main(list(argv) + ["--json"])
        text = out.getvalue()
        try:
            return rc, json.loads(text[text.index("{"):])
        except ValueError:
            return rc, {"raw": text}

    def man(self):
        return zmlib.read_manifest("orders", self.slug, self.cfg)

    def put(self, **kw):
        m = self.man()
        m.update(kw)
        zmlib.write_manifest("orders", self.slug, m, self.cfg)

    def write(self, name, obj):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write(obj if isinstance(obj, str) else json.dumps(obj))
        return p

    def declare(self, request=None, rules=None, effects=("actionables:insert", "requests:update:status"),
                expect="200 success"):
        args = ["parity-scenario", "--id", "B9", "--expect", expect,
                "--request", self.write("req.json", request or REQUEST), "--source", "S:2589"]
        for e in effects:
            args += ["--effect", e]
        self.assertEqual(self.run_l(*args)[0], 0)
        self.assertEqual(self.run_l("parity-fixture-set", "--name", "B9-A", "--scenario", "B9", "--role", "baseline",
                                    "--fixture", "requestId=101", "--marker", "ZMIG-A")[0], 0)
        self.assertEqual(self.run_l("parity-fixture-set", "--name", "B9-B", "--scenario", "B9", "--role", "migrated",
                                    "--fixture", "requestId=201", "--marker", "ZMIG-B")[0], 0)
        self.assertEqual(self.run_l("parity-snapshot", "--file", self.write("snap.sql", SNAP))[0], 0)
        self.assertEqual(self.run_l("parity-write-tables", "--tables", "requests,actionables",
                                    "--source", "db_objects function + triggers")[0], 0)
        self.assertEqual(self.run_l("parity-normalization", "--file", self.write("rules.json", rules or RULES))[0], 0)
        self.assertEqual(self.run_l("set-cleanup", "--file", self.write("cleanup.sql", "delete from actionables ..."),
                                    "--reversible", "yes")[0], 0)

    def args(self, role="baseline", fset="B9-A", ref=BASE):
        return ["--scenario", "B9", "--role", role, "--fixture-set", fset, "--target", "local", "--code-ref", ref]

    def grant_db(self):
        self.grant("db_read", env="dev")

    def plan_grant_capture(self, role="baseline", fset="B9-A", ref=BASE, timeout=None):
        rc, plan = self.run_ep("plan", *self.args(role, fset, ref))
        self.assertEqual(rc, 0, plan)
        zmlib.grant_approval(plan["approval_id"], "terminal", cfg=self.cfg)
        extra = ["--timeout-s", str(timeout)] if timeout else []
        return self.run_ep("capture", *self.args(role, fset, ref), *extra)

    def baseline_ok(self):
        self.db["101"] = [pre(101), post(101, 5001, "2026-12-08T10:00:00Z")]
        Stub.responses.append((200, body(5001)))
        rc, out = self.plan_grant_capture()
        self.assertEqual(rc, 0, out)
        return out

    def migrated(self, resp_body, rows=None, status=200):
        self.db["201"] = [pre(201), rows or post(201, 7001, "2026-12-08T11:11:11Z")]
        Stub.responses.append((status, resp_body))
        return self.plan_grant_capture("migrated", "B9-B", HEAD)

    # ------------------------------------------------------------------ target and safety
    def test_disabled_by_default_and_target_allowlist(self):
        self.declare()
        self.set_cfg(endpoint_parity={})
        self.assertEqual(self.run_ep("plan", *self.args())[0], 78)
        self.set_cfg(endpoint_parity={"enabled": True, "targets": {"stage": "http://127.0.0.1:1",
                                                                   "local": "http://10.0.0.9:80"},
                                      "allowed_hosts": ["127.0.0.1"]})
        rc, out = self.run_ep("plan", *self.args()[:-4], "--target", "stage", "--code-ref", BASE)
        self.assertEqual(rc, 78)
        self.assertIn("staging/production", out["reason"])
        rc, out = self.run_ep("plan", *self.args())
        self.assertEqual(rc, 78)
        self.assertIn("allowed_hosts", out["reason"])

    def test_code_ref_must_match_role(self):
        self.declare()
        self.assertIn("legacy code", self.run_ep("plan", *self.args(ref=HEAD))[1]["reason"])
        self.grant_db()
        self.baseline_ok()
        self.assertIn("HEAD", self.run_ep("plan", *self.args("migrated", "B9-B", "ccccccc3333"))[1]["reason"])

    def test_plan_hash_is_deterministic_and_bound_to_inputs(self):
        self.declare()
        h1 = self.run_ep("plan", *self.args())[1]["action_hash"]
        self.assertEqual(h1, self.run_ep("plan", *self.args())[1]["action_hash"])
        self.run_l("parity-fixture-set", "--name", "B9-A", "--scenario", "B9", "--role", "baseline",
                   "--fixture", "requestId=102", "--marker", "ZMIG-A2")
        self.assertNotEqual(h1, self.run_ep("plan", *self.args())[1]["action_hash"])
        rc, plan = self.run_ep("plan", *self.args())
        self.assertEqual(plan["request"]["headers"]["Authorization"], "<redacted>")

    def test_approval_is_invalid_after_target_port_changes(self):
        self.declare()
        rc, plan = self.run_ep("plan", *self.args())
        self.assertEqual(rc, 0, plan)
        zmlib.grant_approval(plan["approval_id"], "terminal", cfg=self.cfg)
        config = self.cfg_obj["endpoint_parity"]
        config["targets"]["local"] = "http://127.0.0.1:1"
        self.set_cfg(endpoint_parity=config)
        rc, result = self.run_ep("capture", *self.args())
        self.assertEqual(rc, 77, result)
        self.assertEqual(Stub.calls, [])

    def test_failed_post_snapshot_never_unlocks_implementation(self):
        self.declare(effects=())
        self.grant_db()
        self.db["101"] = [pre(101), pre(101)]
        Stub.responses.append((200, body(5001)))
        with mock.patch.object(ep.sql_readonly, "run_query", side_effect=[(pre(101), False), (pre(201), False), (pre(101), True)]):
            rc, result = self.plan_grant_capture()
        self.assertEqual(rc, 1, result)
        self.assertEqual(len(Stub.calls), 1)
        self.assertEqual(zmlib.baseline_missing(self.man()), ["B9"])

    def test_new_head_requires_a_new_comparison(self):
        self.declare()
        self.grant_db()
        self.baseline_ok()
        self.put(phase="implemented")
        for kind in ("static", "unit-tests"):
            self.run_l("add-evidence", "--claim", kind, "--level", "VERIFIED", "--kind", kind)
        self.assertEqual(self.migrated(body(7001, "2026-12-08T11:11:11Z"))[0], 0)
        self.assertEqual(self.run_ep("compare", "--scenario", "B9")[0], 0)
        with mock.patch.object(ledger, "git", return_value="9999999999"):
            rc, result = self.run_l("set-phase", "validated:endpoint-parity")
        self.assertEqual(rc, 1, result)
        self.assertIn("passing endpoint comparison for scenario(s) B9", result)

    def test_migrated_approval_is_bound_to_in_scope_worktree(self):
        self.declare()
        self.grant_db()
        self.baseline_ok()
        args = self.args("migrated", "B9-B", BASE)
        with mock.patch.object(ep, "git_head", return_value=BASE):
            with mock.patch.object(zmlib, "parity_worktree", return_value="first-content"):
                rc, plan = self.run_ep("plan", *args)
            self.assertEqual(rc, 0, plan)
            zmlib.grant_approval(plan["approval_id"], "terminal", cfg=self.cfg)
            with mock.patch.object(zmlib, "parity_worktree", return_value="changed-content"):
                rc, result = self.run_ep("capture", *args)
        self.assertEqual(rc, 77, result)
        self.assertEqual(len(Stub.calls), 1)

    def test_preflight_checks_both_fixtures_before_first_write(self):
        self.declare()
        self.grant_db()
        self.db["101"] = [pre(101)]
        self.db["201"] = [[{"zmig_table": "requests", "zmig_id": 201, "status": "CLOSED"}]]
        rc, result = self.run_ep("preflight", *self.args())
        self.assertEqual(rc, 78, result)
        self.assertEqual(Stub.calls, [])
        self.assertIn("not equivalent", result["reason"])
        self.assertFalse(self.man()["endpoint_parity"]["fixture_sets"]["B9-A"]["consumed"])

    def test_same_fixture_requires_a_confirmed_restore_owner_before_approval(self):
        self.declare()
        self.assertEqual(self.run_l("parity-fixture-set", "--name", "B9-B", "--scenario", "B9", "--role", "migrated",
                                   "--fixture", "requestId=101", "--marker", "reused")[0], 0)
        self.assertEqual(self.run_ep("plan", *self.args())[0], 78)
        self.assertEqual(self.run_l("parity-recovery", "--scenario", "B9", "--owner", "Dev DBA",
                                   "--source", "TASK-291#fixture-restore")[0], 0)
        rc, plan = self.run_ep("plan", *self.args())
        self.assertEqual(rc, 0, plan)
        self.assertEqual(plan["recovery"]["mode"], "restore")
        self.assertEqual(plan["recovery"]["restore"]["owner"], "Dev DBA")
        self.assertEqual(Stub.calls, [])

    def test_nested_access_list_normalizes_only_selected_paths(self):
        cmp_ = ep.Comparer({"db": [{"table": "users", "column": "acl", "path": "$.Select[*]", "kind": "fixture-id"}]},
                           {"100": "200"})
        ep.compare_changes(cmp_, [{"table": "users", "id": "4", "change": "update", "column": "acl",
                                   "from": {"Select": [100, 44], "Update": [100]}, "to": {"Select": [44], "Update": [100]}}],
                           [{"table": "users", "id": "4", "change": "update", "column": "acl",
                             "from": {"Select": [200, 44], "Update": [100]}, "to": {"Select": [44], "Update": [200]}}])
        self.assertEqual(len(cmp_.diffs), 1)
        self.assertIn("Update", cmp_.diffs[0]["where"])
        self.assertTrue(any(row["baseline"] == 100 and row["migrated"] == 200 for row in cmp_.applied))

    def test_recovery_check_uses_read_approval_and_valid_catalog_query(self):
        self.declare()
        self.assertEqual(self.run_ep("recovery-check")[0], 77)
        self.grant_db()
        def grants(db, query, key, max_rows):
            ep.sql_readonly.validate_sql(query)
            self.assertIsNone(key)
            return [{"relation": "public.actionables", "can_delete": False, "rls_active": True}], False
        with mock.patch.object(ep.sql_readonly, "run_query", side_effect=grants):
            rc, result = self.run_ep("recovery-check")
        self.assertEqual(rc, 0, result)
        self.assertFalse(result["configured_login"][0]["can_delete"])
        self.assertEqual(Stub.calls, [])

    def test_capture_without_approval_makes_no_call(self):
        self.declare()
        self.grant_db()
        rc, out = self.run_ep("capture", *self.args())
        self.assertEqual(rc, 77, out)
        self.assertEqual(Stub.calls, [])
        self.assertFalse(self.man()["endpoint_parity"]["fixture_sets"]["B9-A"]["consumed"])

    # ------------------------------------------------------------------ full flow
    def test_baseline_then_migrated_then_compare_pass(self):
        self.declare()
        self.grant_db()
        rc, out = self.run_l("set-phase", "traced")
        out = self.baseline_ok()
        self.assertEqual(out["status"], 200)
        self.assertEqual(len(Stub.calls), 1)
        self.assertEqual(json.loads(Stub.calls[0]["body"]), {"requestId": 101, "data": {"note": "x"}})
        rc, out = self.migrated(body(7001, "2026-12-08T11:11:11Z"))
        self.assertEqual(rc, 0, out)
        rc, rep = self.run_ep("compare", "--scenario", "B9")
        self.assertEqual(rc, 0, rep)
        self.assertTrue(rep["pass"])
        kinds = sorted((a["kind"], str(a["baseline"]), str(a["migrated"])) for a in rep["normalizations_applied"])
        self.assertIn(("generated-id", "5001", "7001"), kinds)
        self.assertIn(("fixture-id", "101", "201"), kinds)
        m = self.man()
        self.assertTrue(any(e["kind"] == "endpoint-baseline" for e in m["evidence"]))
        self.assertTrue(any(e["kind"] == "endpoint-parity" for e in m["evidence"]))
        self.assertEqual(zmlib.parity_missing(m), [])
        evdir = os.path.join(str(zmlib.endpoint_dir("orders", self.slug, self.cfg)), "evidence")
        with open(os.path.join(evdir, m["endpoint_parity"]["captures"][0]["file"].split("/", 1)[1])) as fh:
            cap_text = fh.read()
        self.assertNotIn("secret-token", cap_text)                     # redacted in evidence
        self.assertTrue(os.path.exists(os.path.join(evdir, rep["report_md"].split("/", 1)[1])))
        self.assertTrue(m["side_effects"])                               # recorded, cleanup not executed

    def test_fixture_set_never_replayed_and_approval_single_use(self):
        self.declare()
        self.grant_db()
        self.baseline_ok()
        rc, out = self.run_ep("plan", *self.args())
        self.assertEqual(rc, 78)
        self.assertIn("already used", out["reason"])
        self.assertEqual(len(Stub.calls), 1)

    def test_timeout_is_indeterminate_and_consumes_the_set(self):
        self.declare()
        self.grant_db()
        self.db["101"] = [pre(101), pre(101)]
        Stub.delay = 2
        Stub.responses.append((200, body(5001)))
        rc, out = self.plan_grant_capture(timeout=1)
        self.assertEqual(rc, 1, out)
        self.assertEqual(out["outcome"], "indeterminate")
        self.assertEqual(len(Stub.calls), 1)                            # never retried
        self.assertTrue(self.man()["endpoint_parity"]["fixture_sets"]["B9-A"]["consumed"])
        self.assertEqual(zmlib.baseline_missing(self.man()), ["B9"])

    def test_migrated_refused_when_fixture_state_not_equivalent(self):
        self.declare()
        self.grant_db()
        self.baseline_ok()
        self.db["201"] = [[{"zmig_table": "requests", "zmig_id": 201, "status": "CLOSED"}]]
        Stub.responses.append((200, body(7001)))
        rc, out = self.plan_grant_capture("migrated", "B9-B", HEAD)
        self.assertEqual(rc, 78, out)
        self.assertIn("not equivalent", out["reason"])
        self.assertEqual(len(Stub.calls), 1)                            # only the baseline call
        self.assertFalse(self.man()["endpoint_parity"]["fixture_sets"]["B9-B"]["consumed"])

    def test_compare_fails_on_response_and_side_effect_differences(self):
        self.declare()
        self.grant_db()
        self.baseline_ok()
        trig = [{"zmig_table": "actionables", "zmig_id": 7002, "status": "OPEN", "request_id": 201,
                 "created_at": "2026-12-08T11:11:11Z"}]
        rc, out = self.migrated(body(7001, extra_field=1, message=""), rows=post(201, 7001, "2026-12-08T11:11:11Z", trig))
        rc, rep = self.run_ep("compare", "--scenario", "B9")
        self.assertEqual(rc, 1)
        whys = {d["why"] for d in rep["differences"]}
        self.assertIn("field only in migrated", whys)
        self.assertIn("value differs", whys)
        self.assertIn("insert count differs", whys)
        self.assertEqual(zmlib.parity_missing(self.man()), ["B9"])          # a failed comparison never validates
        self.assertFalse(any(e["kind"] == "endpoint-parity" for e in self.man()["evidence"]))

    def test_error_responses_compare_and_status_must_match(self):
        self.declare(effects=(), expect="417 rejected")
        self.grant_db()
        self.db["101"] = [pre(101), pre(101)]
        err = {"path": "/orders/x", "status": 417, "error": "Expectation Failed",
               "message": "Step1 mutation returned empty result", "code": "EMPTY_MUTATION_RESPONSE"}
        Stub.responses.append((417, err))
        self.assertEqual(self.plan_grant_capture()[0], 0)
        self.db["201"] = [pre(201), pre(201)]
        Stub.responses.append((400, dict(err, status=400)))
        self.plan_grant_capture("migrated", "B9-B", HEAD)
        rc, rep = self.run_ep("compare", "--scenario", "B9")
        self.assertEqual(rc, 1)
        self.assertIn("HTTP status differs", {d["why"] for d in rep["differences"]})
        self.assertIn("unexpected HTTP status", {d["why"] for d in rep["differences"]})

    def test_wrong_http_status_does_not_count_as_baseline(self):
        self.declare(effects=(), expect="200 success")
        self.grant_db()
        self.db["101"] = [pre(101), pre(101)]
        Stub.responses.append((500, {"message": "server error"}))
        rc, result = self.plan_grant_capture()
        self.assertEqual(rc, 1, result)
        self.assertEqual(zmlib.baseline_missing(self.man()), ["B9"])
        self.assertEqual(self.run_ep("plan", *self.args("migrated", "B9-B", HEAD))[0], 78)

    def test_error_scenario_without_expected_effects_requires_rollback(self):
        self.declare(effects=(), expect="417 rejected")
        self.grant_db()
        self.db["101"] = [pre(101), post(101, 5001, "2026-12-08T10:00:00Z")]
        Stub.responses.append((417, {"message": "rejected"}))
        rc, result = self.plan_grant_capture()
        self.assertEqual(rc, 1, result)
        self.assertTrue(result["effects"]["unexpected"])
        self.assertEqual(zmlib.baseline_missing(self.man()), ["B9"])

    def test_reset_rejects_changed_database_under_the_same_environment_name(self):
        self.declare()
        self.grant_db()
        self.baseline_ok()
        envs = self.cfg_obj["envs"]
        envs["dev"]["db"]["host"] = "different"
        self.set_cfg(envs=envs)
        rc, result = self.run_ep("verify-reset", "--fixture-set", "B9-A")
        self.assertEqual(rc, 78, result)
        self.assertTrue(self.man()["endpoint_parity"]["fixture_sets"]["B9-A"]["consumed"])

    # ------------------------------------------------------------------ comparison engine
    def test_strict_comparison_rules(self):
        c = ep.Comparer({}, {})
        c.compare({"a": None, "b": "", "c": [], "d": 1, "e": [1, 2], "f": {}},
                  {"a": "", "b": None, "c": {}, "d": "1", "e": [2, 1], "g": 0})
        whys = [(d["where"], d["why"]) for d in c.diffs]
        self.assertIn(("$.a", "type differs (NoneType vs str)"), whys)
        self.assertIn(("$.b", "type differs (str vs NoneType)"), whys)
        self.assertIn(("$.c", "type differs (list vs dict)"), whys)
        self.assertIn(("$.d", "type differs (int vs str)"), whys)            # no number/string coercion
        self.assertIn(("$.e[0]", "value differs"), whys)                     # list order matters
        self.assertIn(("$.f", "field missing in migrated"), whys)
        self.assertIn(("$.g", "field only in migrated"), whys)
        c = ep.Comparer({}, {})
        c.compare({"x": 1, "y": True, "z": None}, {"x": 1.0, "y": True, "z": None})
        self.assertEqual(c.diffs, [])

    def test_snapshot_diffs_distinguish_missing_null_and_nested_boolean(self):
        old = [{"zmig_table": "t", "zmig_id": 1, "data": {"enabled": True}}]
        new = [{"zmig_table": "t", "zmig_id": 1, "data": {"enabled": 1}, "value": "<missing>"}]
        changes = ep.diff_rows(old, new)
        self.assertEqual({change["column"] for change in changes}, {"data", "value"})
        added = next(change for change in changes if change["column"] == "value")
        self.assertNotIn("from", added)
        self.assertEqual(added["to"], "<missing>")
        changed_null = dict(added, **{"from": None})
        cmp_ = ep.Comparer({}, {})
        ep.compare_changes(cmp_, [added], [changed_null])
        self.assertEqual(len(cmp_.diffs), 1)
        self.assertEqual(cmp_.diffs[0]["migrated"], None)

    def test_normalization_must_be_consistent_and_explicit(self):
        c = ep.Comparer({"response": [{"path": "$.items[*].id", "kind": "generated-id"}]}, {})
        c.compare({"items": [{"id": 1}, {"id": 1}]}, {"items": [{"id": 9}, {"id": 8}]})
        self.assertEqual(len(c.diffs), 1)                                  # 1 cannot map to both 9 and 8
        self.assertEqual(len(c.applied), 1)
        rc, out = self.run_l("parity-normalization", "--file", self.write("bad.json", {"response": [
            {"path": "$.x", "kind": "ignore"}]}))
        self.assertEqual(rc, 2)
        self.assertIn("deviation", out)

    def test_rules_locked_after_baseline(self):
        self.declare()
        self.grant_db()
        self.baseline_ok()
        rc, out = self.run_l("parity-normalization", "--file", self.write("r2.json", {"response": []}))
        self.assertEqual(rc, 77, out)
        self.assertIn("baseline already exists", out)

    def test_snapshot_must_cover_written_tables(self):
        self.declare()
        self.run_l("parity-write-tables", "--tables", "requests,actionables,actionable_steps", "--source", "x")
        rc, out = self.run_ep("plan", *self.args())
        self.assertEqual(rc, 78)
        self.assertIn("actionable_steps", out["reason"])

    def test_verify_reset(self):
        self.declare()
        self.grant_db()
        self.baseline_ok()
        self.db["101"] = [[{"zmig_table": "requests", "zmig_id": 101, "status": "STEP1"}]]
        rc, out = self.run_ep("verify-reset", "--fixture-set", "B9-A")
        self.assertEqual(rc, 1)
        self.assertTrue(self.man()["endpoint_parity"]["fixture_sets"]["B9-A"]["consumed"])
        self.db["101"] = [pre(101)]
        rc, out = self.run_ep("verify-reset", "--fixture-set", "B9-A")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.man()["endpoint_parity"]["fixture_sets"]["B9-A"]["consumed"])

    # ------------------------------------------------------------------ ledger gates and guards
    def test_mapped_and_app_edits_blocked_until_baseline(self):
        self.declare()
        self.put(phase="traced")
        rc, out = self.run_l("set-phase", "mapped")
        self.assertEqual(rc, 1)
        self.assertIn("baseline missing for scenario(s) B9", out)
        self.put(allow_globs=["backend/services/objectives/src/test/**"],
                 service_classes={SVC_CLASS: {"allowed_methods": ["x"], "allow_new_methods": True}})
        res = self.run_hook("guard_edit.py", self.edit_payload("backend/services/objectives/src/test/T.java",
                                                               tool="Write", content="class T {}"))
        self.assertEqual(self.decision(res), "deny")
        self.assertIn("baseline", res["hookSpecificOutput"]["permissionDecisionReason"])
        self.grant_db()
        self.baseline_ok()
        self.assertEqual(self.run_l("set-phase", "mapped")[0], 0)
        res = self.run_hook("guard_edit.py", self.edit_payload("backend/services/objectives/src/test/T.java",
                                                               tool="Write", content="class T {}"))
        self.assertEqual(self.decision(res), "allow")

    def test_validated_endpoint_parity_gate(self):
        self.declare()
        self.grant_db()
        self.baseline_ok()
        self.put(phase="implemented")
        for k in ("static", "unit-tests"):
            self.run_l("add-evidence", "--claim", k, "--level", "VERIFIED", "--kind", k)
        rc, out = self.run_l("set-phase", "validated:endpoint-parity")
        self.assertEqual(rc, 1)
        self.assertIn("passing endpoint comparison for scenario(s) B9", out)
        self.migrated(body(7001, "2026-12-08T11:11:11Z"))
        self.run_ep("compare", "--scenario", "B9")
        self.assertEqual(self.run_l("set-phase", "validated:endpoint-parity")[0], 0)

    def test_parity_status_variants(self):
        m = {"classification": {"operation": "query"}}
        self.assertEqual(zmlib.parity_status(m), "not-required")
        fn = {"classification": {"operation": "mutation"}, "unit": {"kind": "function"},
              "invocation": {"paths": [{"id": "P1", "entry": "rest-endpoint", "function_backed": True}]}}
        self.assertEqual(zmlib.parity_status(fn), "required")
        self.assertEqual(zmlib.parity_status(dict(fn, strategy={"decision": "keep-function"})), "exempt-no-change")
        self.assertEqual(zmlib.parity_status(dict(fn, strategy={"decision": "reimplement-java"})), "required")
        job = {"classification": {"operation": "mutation"}, "unit": {"kind": "function"},
               "invocation": {"paths": [{"id": "P1", "entry": "scheduled-job"}]}}
        self.assertEqual(zmlib.parity_status(job), "not-applicable-unapproved")
        self.assertIn("not applicable", zmlib.implementation_blocker(job))
        job["deviations"] = [{"status": "approved", "summary": "Endpoint parity not applicable: scheduled job"}]
        self.assertEqual(zmlib.parity_status(job), "not-applicable-approved")
        self.assertIsNone(zmlib.implementation_blocker(job))

    def test_guard_bash_rules(self):
        S = os.path.join(PLUGIN, "scripts")
        base = f"python3 -I {S}/endpoint_parity.py"
        self.assertEqual(self.bash(f"{base} plan --scenario B9 --role baseline --fixture-set A --target local "
                                   f"--code-ref {BASE}").decision, "allow")
        self.assertEqual(self.bash(f"{base} compare --scenario B9").decision, "allow")
        cap = f"{base} capture --scenario B9 --role baseline --fixture-set A --target local --code-ref {BASE}"
        v = self.bash(cap)
        self.assertEqual(v.decision, "deny")
        self.assertIn("plan", v.reason)
        self.grant("endpoint_write", env="local", session="s1")
        self.assertEqual(self.bash(cap).decision, "allow")
        import guardlib
        inp = {"session_id": "s1", "cwd": self.repo, "tool_name": "Bash", "tool_input": {"command": cap},
               "agent_type": "parity-runner"}
        v = guardlib.classify_bash(cap, inp, self.cfg)
        self.assertEqual(v.decision, "deny")
        self.assertIn("subagent", v.reason)
        self.assertEqual(self.bash(f"{base} verify-reset --fixture-set A").decision, "deny")  # needs db_read


if __name__ == "__main__":
    import unittest
    unittest.main()
