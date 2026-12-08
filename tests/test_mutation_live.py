"""Level 3 live mutation validation (gql_mutation_test.py) - every refusal path, plus a faked execution.
No test reaches a network or database: sql_readonly.run_query, introspect.post_graphql and
introspect.env_headers are patched."""
import contextlib
import io
import json
import os
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard"))
from harness import GuardEnv, zmlib, PLUGIN, CONTROLLER  # noqa: E402

sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
import ledger  # noqa: E402
import gql_mutation_test as gmt  # noqa: E402
import gql_replay as gr  # noqa: E402

EP = "POST /module/objective/close-actionable/v0.0.1"
DOC = """mutation CloseActionable($input: UpdateActionableInput!) {
  updateActionable(input: $input) { actionable { inRecordId actionableStatus } }
}"""
VARS = {"input": {"inRecordId": "901", "actionablePatch": {"actionableStatus": "Closed"}}}
SNAP = "select in_record_id, actionable_status from actionables where in_record_id = 901"
LIVE = {"enabled": True, "allowed_envs": ["dev"], "allowed_hosts": ["api.dev.example"]}
ENVS = {"dev": {"graphql_url": "https://api.dev.example/graphql", "db": {"host": "h", "dbname": "d", "user": "u"},
                "app_key_source": {"service": "objectives", "property": "objectives.app.id"}},
        "stage": {"graphql_url": "https://api.stage.example/graphql", "db": {}},
        "dev2": {"graphql_url": "https://api.other.example/graphql", "db": {}}}
BEFORE = [{"in_record_id": 901, "actionable_status": "Open"}]
AFTER_OK = [{"in_record_id": 901, "actionable_status": "Closed"}]


class LiveMutation(GuardEnv):
    def run_l(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = ledger.main(list(argv))
        return rc, out.getvalue()

    def write(self, name, text):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write(text)
        return p

    def set_cfg(self, **kw):
        self.cfg_obj.update(kw)
        with open(os.path.join(self.data, "config.json"), "w") as f:
            json.dump(self.cfg_obj, f)
        self.cfg = zmlib.load_config()

    def setUp(self):
        super().setUp()
        self.set_cfg(envs=ENVS)
        self.assertEqual(self.run_l("init", "objectives", EP, "--controller-file", CONTROLLER,
                                    "--controller-method", "m")[0], 0)
        self.slug = zmlib.slugify(EP)
        self.run_l("classify", "--operation", "mutation", "--write-kind", "single-step", "--mechanism", "crud-mutation")
        m = zmlib.read_manifest("objectives", self.slug, self.cfg)
        m["mutation_fields"] = ["updateActionable"]
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        self.doc = self.write("close-actionable.graphql", DOC)
        self.vars = self.write("vars.json", json.dumps(VARS))
        self.snap = self.write("snap.sql", SNAP)

    def prerequisites(self, cleanup=True, reversible="yes"):
        self.run_l("register-fixture", "--table", "actionables", "--id", "901", "--marker", "ZMIG-TEST-1")
        if cleanup:
            self.run_l("set-cleanup", "--file", self.write("cleanup.sql",
                       "update actionables set actionable_status='Open' where in_record_id=901"),
                       "--reversible", reversible)
        self.run_l("add-expected-effect", "--table", "actionables", "--id", "901", "--change", "update",
                   "--column", "actionable_status", "--to", "Closed")

    def gmt(self, *extra, env="dev", doc=None, vars_=None):
        out = io.StringIO()
        argv = ["--env", env, "--doc", doc or self.doc, "--vars", "@" + (vars_ or self.vars),
                "--snapshot-sql", "@" + self.snap, "--json", *extra]
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = gmt.main(argv)
        text = out.getvalue()
        try:
            return rc, json.loads(text[text.index("{"):])
        except ValueError:
            return rc, {"raw": text}

    def plan_and_grant(self):
        rc, plan = self.gmt("--plan")
        self.assertEqual(rc, 0, plan)
        zmlib.grant_approval(plan["approval_id"], "terminal", cfg=self.cfg)
        self.grant("db_read", env="dev", endpoint=f"objectives/{self.slug}")
        return plan

    # ------------------------------------------------------------------ refusals
    def test_disabled_by_default(self):
        self.prerequisites()
        rc, out = self.gmt("--plan")
        self.assertEqual(rc, 78)
        self.assertIn("disabled", out["reason"])

    def test_rejects_non_development_target(self):
        self.prerequisites()
        self.set_cfg(live_mutation_validation=dict(LIVE, allowed_envs=["dev", "stage", "dev2"]))
        rc, out = self.gmt("--plan", env="stage")
        self.assertEqual(rc, 78)
        self.assertIn("staging/production", out["reason"])
        rc, out = self.gmt("--plan", env="dev2")  # allowed env name but host not allowlisted
        self.assertEqual(rc, 78)
        self.assertIn("allowed_hosts", out["reason"])
        self.set_cfg(live_mutation_validation=LIVE)
        rc, out = self.gmt("--plan", env="dev2")
        self.assertEqual(rc, 78)
        self.assertIn("allowed_envs", out["reason"])

    def test_rejects_undefined_cleanup(self):
        self.set_cfg(live_mutation_validation=LIVE)
        self.prerequisites(cleanup=False)
        rc, out = self.gmt("--plan")
        self.assertEqual(rc, 78)
        self.assertEqual(out["suggested_state"], "blocked:cleanup-not-defined")

    def test_rejects_irreversible_cleanup(self):
        self.set_cfg(live_mutation_validation=LIVE)
        self.prerequisites(reversible="no")
        rc, out = self.gmt("--plan")
        self.assertEqual((rc, out["suggested_state"]), (78, "blocked:cleanup-not-defined"))

    def test_rejects_missing_approval(self):
        self.set_cfg(live_mutation_validation=LIVE)
        self.prerequisites()
        rc, out = self.gmt("--execute")
        self.assertEqual(rc, 77)
        self.assertEqual(out["suggested_state"], "blocked:approval-required")

    def test_rejects_field_outside_scope_denylist_and_queries(self):
        self.set_cfg(live_mutation_validation=LIVE)
        self.prerequisites()
        other = self.write("o.graphql", "mutation X($input: AppFnCloseActionableInput!) "
                                        "{ appFnCloseActionable(input: $input) { boolean } }")
        rc, out = self.gmt("--plan", doc=other)
        self.assertEqual(rc, 78)
        self.assertIn("mutation_fields", out["reason"])
        m = zmlib.read_manifest("objectives", self.slug, self.cfg)
        m["mutation_fields"] = ["zmZarthiV2CleanupRequestsToData"]
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        clean = self.write("c.graphql", "mutation C { zmZarthiV2CleanupRequestsToData(input: {}) { clientMutationId } }")
        rc, out = self.gmt("--plan", doc=clean)
        self.assertIn("denylist", out["reason"])
        query = self.write("q.graphql", "query Q { a }")
        rc, out = self.gmt("--plan", doc=query)
        self.assertIn("exactly one mutation", out["reason"])

    def test_rejects_ids_that_are_not_fixtures(self):
        self.set_cfg(live_mutation_validation=LIVE)
        self.prerequisites()
        bad = self.write("bad.json", json.dumps({"input": {"inRecordId": "555", "actionablePatch": {}}}))
        rc, out = self.gmt("--plan", vars_=bad)
        self.assertEqual(rc, 78)
        self.assertIn("555", out["reason"])

    def test_rejects_query_classified_endpoint(self):
        self.set_cfg(live_mutation_validation=LIVE)
        m = zmlib.read_manifest("objectives", self.slug, self.cfg)
        m.pop("classification")
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        rc, out = self.gmt("--plan")
        self.assertIn("not classified as mutation", out["reason"])

    # ------------------------------------------------------------------ approved execution (faked I/O)
    def _fake_io(self, after):
        calls = {"n": 0}

        def run_query(db, sql, key, max_rows=1000, **kw):
            calls["n"] += 1
            return (BEFORE if calls["n"] == 1 else after), False
        return [mock.patch.object(gmt.sql_readonly, "run_query", side_effect=run_query),
                mock.patch.object(gmt.introspect, "post_graphql",
                                  return_value={"data": {"updateActionable": {"actionable": {"inRecordId": "901"}}}}),
                mock.patch.object(gmt.introspect, "env_headers", return_value=({}, "fake-key"))]

    def test_plan_approve_execute_pass_then_single_use(self):
        self.set_cfg(live_mutation_validation=LIVE)
        self.prerequisites()
        plan = self.plan_and_grant()
        self.assertEqual(plan["root_fields"], ["updateActionable"])
        patches = self._fake_io(AFTER_OK)
        with patches[0], patches[1] as post, patches[2]:
            rc, out = self.gmt("--execute")
            self.assertEqual(rc, 0, out)
            self.assertEqual(out["verdict"], "PASS")
            self.assertIn("NOT executed", out["cleanup"])
            self.assertEqual(post.call_count, 1)
            rc2, out2 = self.gmt("--execute")  # approval was single use
            self.assertEqual(rc2, 77)
        man = zmlib.read_manifest("objectives", self.slug, self.cfg)
        self.assertTrue(any(e["kind"] == "dev-mutation" and e["level"] == "VERIFIED" for e in man["evidence"]))
        self.assertTrue(any("live mutation" in s["what"] for s in man["side_effects"]))
        self.assertEqual(ledger.validation_level(man), "not-validated")  # static + unit still required

    def test_unexpected_effect_fails(self):
        self.set_cfg(live_mutation_validation=LIVE)
        self.prerequisites()
        self.plan_and_grant()
        after = [{"in_record_id": 901, "actionable_status": "Closed", "owner": "someone-else"}]
        patches = self._fake_io(after)
        with patches[0], patches[1], patches[2]:
            rc, out = self.gmt("--execute")
        self.assertEqual(rc, 1)
        self.assertEqual(out["verdict"], "FAIL")
        self.assertTrue(out["comparison"]["unexpected_changes"])
        man = zmlib.read_manifest("objectives", self.slug, self.cfg)
        self.assertFalse(any(e["kind"] == "dev-mutation" for e in man["evidence"]))

    def test_changed_variables_invalidate_approval(self):
        self.set_cfg(live_mutation_validation=LIVE)
        self.prerequisites()
        self.plan_and_grant()
        changed = self.write("v2.json", json.dumps({"input": {"inRecordId": "901",
                                                              "actionablePatch": {"actionableStatus": "Done"}}}))
        rc, out = self.gmt("--execute", vars_=changed)
        self.assertEqual(rc, 77)

    def test_multi_step_plan_lists_every_root_field(self):
        self.set_cfg(live_mutation_validation=LIVE)
        self.prerequisites()
        m = zmlib.read_manifest("objectives", self.slug, self.cfg)
        m["mutation_fields"] = ["updateActionable", "appFnCloseActionable"]
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        two = self.write("two.graphql", "mutation Two($a: UpdateActionableInput!, $b: AppFnCloseActionableInput!) {"
                                        " updateActionable(input: $a) { clientMutationId }"
                                        " appFnCloseActionable(input: $b) { boolean } }")
        v = self.write("v.json", json.dumps({"a": {"inRecordId": "901"}, "b": {"pActionableId": "901"}}))
        rc, plan = self.gmt("--plan", doc=two, vars_=v)
        self.assertEqual(rc, 0, plan)
        self.assertEqual(plan["root_fields"], ["updateActionable", "appFnCloseActionable"])

    # ------------------------------------------------------------------ query replay unchanged
    def test_gql_replay_still_refuses_mutations(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = gr.main(["--env", "dev", "--doc", self.doc])
        self.assertEqual(rc, 1)
        self.assertIn("refused", out.getvalue())


class GuardMutationScripts(GuardEnv):
    S = os.path.join(PLUGIN, "scripts")

    def test_plan_allowed_execute_needs_write_test_and_never_subagents(self):
        plan = self.bash(f"python3 -I {self.S}/gql_mutation_test.py --env dev --doc d --snapshot-sql @s --plan")
        self.assertEqual(plan.decision, "allow")
        ex = self.bash(f"python3 -I {self.S}/gql_mutation_test.py --env dev --doc d --snapshot-sql @s --execute")
        self.assertEqual(ex.decision, "deny")
        self.assertIn("--plan", ex.reason)
        self.grant("write_test", env="dev", session="s1")
        ok = self.bash(f"python3 -I {self.S}/gql_mutation_test.py --env dev --doc d --snapshot-sql @s --execute")
        self.assertEqual(ok.decision, "allow")
        v = guard_bash_as_subagent(self, f"python3 -I {self.S}/gql_mutation_test.py --env dev --doc d "
                                         f"--snapshot-sql @s --execute")
        self.assertEqual(v.decision, "deny")
        self.assertIn("subagent", v.reason)

    def test_check_mutation_local_and_db_objects_gated(self):
        self.assertEqual(self.bash(f"python3 -I {self.S}/check_mutation.py x.graphql").decision, "allow")
        self.assertEqual(self.bash(f"python3 -I {self.S}/db_objects.py --env dev triggers actionables").decision, "deny")


def guard_bash_as_subagent(env, command):
    import guardlib
    inp = {"session_id": "s1", "cwd": env.repo, "tool_name": "Bash", "tool_input": {"command": command},
           "agent_type": "zarthi-migration:parity-runner", "agent_id": "a1"}
    return guardlib.classify_bash(command, inp, env.cfg)
