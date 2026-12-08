"""v0.4.0 function-centric units: start inputs, invocation map, path scope, strategy decision."""
import contextlib
import io
import json
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard"))
from harness import GuardEnv, zmlib, PLUGIN  # noqa: E402

sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
import ledger  # noqa: E402

MAP = {"start": {"function": "app_close_step"}, "overall_entry": "multiple-entry-points",
       "entry_kinds": ["event-consumer", "rest-endpoint"], "status": "partial",
       "mechanisms": ["database-service", "postgraphile"], "partially_migrated": True,
       "services": ["database", "objectives", "requests"], "multi_service": True, "shared_documents": {},
       "possibly_dead_paths": [], "missing_evidence": [],
       "paths": [{"id": "P1", "entry": {"kind": "event-consumer", "detail": "@KafkaListener"},
                  "mechanism": "database-service", "confidence": "heuristic", "possibly_dead": False,
                  "services": {"db_access": "database", "callers": ["objectives"], "api": None},
                  "hops": [{"class": "StepRepository", "method": "closeStep"},
                           {"class": "StepEventConsumer", "method": "onStep"}]},
                 {"id": "P2", "entry": {"kind": "rest-endpoint", "detail": "POST /request/step/close/v0.0.1"},
                  "mechanism": "postgraphile", "confidence": "exact", "possibly_dead": False,
                  "services": {"db_access": "requests", "callers": [], "api": "requests"},
                  "hops": [{"class": "RequestStepGraphqlService", "method": "closeStep"},
                           {"class": "RequestStepV1ApiController", "method": "requestStepCloseV001Post",
                            "route": "POST /request/step/close/v0.0.1"}]}]}


class LedgerUnits(GuardEnv):
    def run_l(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = ledger.main(list(argv))
        return rc, out.getvalue()

    def tmpfile(self, name, text):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write(text)
        return p

    def man(self, slug):
        return zmlib.read_manifest("objectives", slug, self.cfg)

    def put(self, slug, **kw):
        m = self.man(slug)
        m.update(kw)
        zmlib.write_manifest("objectives", slug, m, self.cfg)

    # ------------------------------------------------------------------ start inputs
    def test_every_start_input_creates_a_unit(self):
        cases = [(["--function", "app_close_step", "--signature", "bigint"], "function", "fn:app_close_step(bigint)"),
                 (["--gql-field", "appCloseStep"], "gql-field", "gql:appCloseStep"),
                 (["--document", "requests-close-step"], "document", "doc:requests-close-step"),
                 (["--method", "objectives:StepWorkflowService#finishSteps"], "service-method",
                  "method:objectives:StepWorkflowService#finishSteps")]
        for args, kind, uid in cases:
            rc, out = self.run_l("init", "objectives", *args)
            self.assertEqual(rc, 0, out)
            svc, slug = zmlib.active_endpoint(self.cfg)
            m = self.man(slug)
            self.assertEqual((m["unit"]["kind"], m["unit"]["id"]), (kind, uid))
            self.assertIsNone(m["endpoint"])           # REST endpoint is optional metadata
            self.assertIsNone(m["controller"])
        self.assertEqual(self.man(zmlib.slugify("fn app_close_step"))["strategy"]["decision"], "undecided")

    def test_exactly_one_start_input(self):
        self.assertEqual(self.run_l("init", "objectives")[0], 2)
        self.assertEqual(self.run_l("init", "objectives", "--function", "a", "--document", "b")[0], 2)

    def test_csv_row(self):
        csv = self.tmpfile("tasks.csv", "function,signature,service,assignee,task\n"
                                        "app_a,bigint,objectives,rehan,TASK-291\napp_b,,requests,,\n")
        rc, out = self.run_l("init", "objectives", "--csv", csv, "--row", "1")
        self.assertEqual(rc, 0, out)
        m = self.man(zmlib.slugify("fn app_a"))
        self.assertEqual(m["function"], {"name": "app_a", "signature": "bigint"})
        self.assertEqual(m["task"], {"assignee": "rehan", "task": "TASK-291", "service": "objectives"})
        self.assertEqual(self.run_l("init", "objectives", "--csv", csv, "--row", "9")[0], 2)
        bad = self.tmpfile("bad.csv", "name\nx\n")
        self.assertEqual(self.run_l("init", "objectives", "--csv", bad, "--row", "1")[0], 2)

    # ------------------------------------------------------------------ function unit workflow
    def _function_unit(self):
        self.run_l("init", "objectives", "--function", "app_close_step")
        self.slug = zmlib.slugify("fn app_close_step")
        sheet = self.tmpfile("behavior-sheet.md", "# sheet\n- B1 validates\n")
        self.run_l("attach", "--kind", "behavior-sheet", "--file", sheet)

    def test_traced_needs_invocation_map_not_an_endpoint(self):
        self._function_unit()
        rc, out = self.run_l("set-phase", "traced")
        self.assertEqual(rc, 1)
        self.assertIn("invocation map", out)
        rc, out = self.run_l("set-invocation", "--file", self.tmpfile("map.json", json.dumps(MAP)))
        self.assertEqual(rc, 0, out)
        m = self.man(self.slug)
        self.assertEqual(m["rest_endpoints"], ["POST /request/step/close/v0.0.1"])
        self.assertEqual(m["invocation"]["paths"][0]["entry"], "event-consumer")
        self.assertTrue(any(e["kind"] == "trace" and "invocation map" in e["claim"] for e in m["evidence"]))
        self.assertEqual(self.run_l("set-phase", "traced")[0], 0)

    def test_mapped_needs_strategy_decision_and_path_scope(self):
        self._function_unit()
        self.run_l("set-invocation", "--file", self.tmpfile("map.json", json.dumps(MAP)))
        self.run_l("set-phase", "traced")
        rc, out = self.run_l("set-phase", "mapped")
        self.assertEqual(rc, 1)
        self.assertIn("decide-strategy", out)
        # strategy is the user's decision: first call creates the scope request
        rc, out = self.run_l("decide-strategy", "reimplement-java", "--rationale",
                             "KT doc: orchestration belongs in Spring; three step writes")
        self.assertEqual(rc, 77, out)
        aid = re.search(r"approval scope (\w+)", out).group(1)
        zmlib.grant_approval(aid, "user-prompt", cfg=self.cfg)
        rc, out = self.run_l("decide-strategy", "reimplement-java", "--rationale",
                             "KT doc: orchestration belongs in Spring; three step writes")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.man(self.slug)["strategy"]["decision"], "reimplement-java")
        rc, out = self.run_l("set-phase", "mapped")
        self.assertEqual(rc, 1)
        self.assertIn("set-path-scope", out)
        self.assertEqual(self.run_l("set-path-scope", "--in", "P9")[0], 2)
        rc, out = self.run_l("set-path-scope", "--in", "P1")
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.man(self.slug)["paths_remaining_legacy"], ["P2"])
        self.assertEqual(self.run_l("set-phase", "mapped")[0], 0)
        self.assertEqual(self.run_l("decide-strategy", "keep-function", "--rationale", "short")[0], 2)

    def test_unknown_invocation_holds_instead_of_inventing_a_path(self):
        self._function_unit()
        unknown = dict(MAP, overall_entry="unknown", status="unknown", paths=[], missing_evidence=["no Java reference"])
        self.run_l("set-invocation", "--file", self.tmpfile("u.json", json.dumps(unknown)))
        m = self.man(self.slug)
        self.assertEqual(m["rest_endpoints"], [])
        self.assertTrue(any(e["level"] == "ASSUMPTION" and "no Java reference" in e["claim"] for e in m["evidence"]))
        self.run_l("set-phase", "traced")
        self.put(self.slug, strategy={"decision": "keep-function"})
        rc, out = self.run_l("set-phase", "mapped")
        self.assertEqual(rc, 1)
        self.assertIn("hold:decision", out)

    def test_status_shows_unit_strategy_and_invocation(self):
        self._function_unit()
        self.run_l("set-invocation", "--file", self.tmpfile("map.json", json.dumps(MAP)))
        rc, out = self.run_l("status")
        self.assertIn("fn:app_close_step", out)
        self.assertIn("strategy undecided", out)
        self.assertIn("invocation multiple-entry-points/partial", out)

    def test_pre_v040_manifest_reads_as_endpoint_unit(self):
        self.assertEqual(ledger.unit_of({"endpoint": "GET /x"}), {"kind": "endpoint", "id": "GET /x"})
        self.assertFalse(ledger.uses_db_function({"endpoint": "GET /x"}))
