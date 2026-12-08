"""v0.3.0 ledger behaviour for mutation endpoints: classification, validation levels, live-test prerequisites."""
import contextlib
import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard"))
from harness import GuardEnv, zmlib, PLUGIN, CONTROLLER  # noqa: E402

sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
import ledger  # noqa: E402

EP = "POST /module/objective/close-actionable/v0.0.1"


class LedgerMutation(GuardEnv):
    def run_l(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = ledger.main(list(argv))
        return rc, out.getvalue()

    def setUp(self):
        super().setUp()
        rc, out = self.run_l("init", "objectives", EP, "--controller-file", CONTROLLER, "--controller-method", "m")
        self.assertEqual(rc, 0, out)
        self.slug = zmlib.slugify(EP)

    def man(self):
        return zmlib.read_manifest("objectives", self.slug, self.cfg)

    def put(self, **kw):
        m = self.man()
        m.update(kw)
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)

    def ev(self, kind, level="VERIFIED"):
        self.run_l("add-evidence", "--claim", kind, "--level", level, "--kind", kind)

    def tmpfile(self, name, text):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write(text)
        return p

    # ------------------------------------------------------------------ classification
    def test_classify_validation(self):
        self.assertEqual(self.run_l("classify", "--operation", "query", "--write-kind", "single-step")[0], 2)
        self.assertEqual(self.run_l("classify", "--operation", "mutation")[0], 2)  # write kind required
        rc, out = self.run_l("classify", "--operation", "mutation", "--write-kind", "multi-step",
                             "--mechanism", "function-mutation", "--triggers", "yes",
                             "--schema-mapping", "existing", "--db-functions", "app_fn_close_actionable")
        self.assertEqual(rc, 0, out)
        c = self.man()["classification"]
        self.assertEqual((c["operation"], c["write_kind"], c["db_functions"]),
                         ("mutation", "multi-step", ["app_fn_close_actionable"]))
        self.assertEqual(ledger.validation_level(self.man()), "not-validated")

    def test_reclassify_after_mapped_needs_scope_approval(self):
        self.run_l("classify", "--operation", "mutation", "--write-kind", "single-step", "--mechanism", "crud-mutation")
        self.put(phase="mapped")
        rc, out = self.run_l("classify", "--operation", "query")
        self.assertEqual(rc, 77, out)  # cannot relabel a mutation as a query to reach the query gates
        self.assertEqual(self.man()["classification"]["operation"], "mutation")

    def test_unclassified_defaults_to_query(self):
        self.assertEqual(ledger.operation(self.man()), "query")

    # ------------------------------------------------------------------ gates
    def _mutation_at_implemented(self, op="mutation", rest=False):
        """v0.6.0: unit-only / dev-mutation remain only for write units without a REST path in scope
        (with the user's approved 'endpoint parity not applicable' deviation); REST write units need
        validated:endpoint-parity (test_endpoint_parity.py)."""
        self.run_l("classify", "--operation", op, "--write-kind", "single-step", "--mechanism", "crud-mutation")
        self.put(phase="implemented")
        if not rest:
            self.put(unit={"kind": "function", "id": "fn:app_close"},
                     invocation={"paths": [{"id": "P1", "entry": "event-consumer"}]},
                     deviations=[{"id": "D1", "status": "approved",
                                  "summary": "endpoint parity not applicable: event consumer, no REST entry"}])

    def test_rest_write_endpoint_refuses_unit_only_and_dev_mutation(self):
        self._mutation_at_implemented(rest=True)
        for k in ("static", "unit-tests", "dev-mutation"):
            self.ev(k)
        for target in (["validated:unit-only", "--reason", "write path"], ["validated:dev-mutation"]):
            rc, out = self.run_l("set-phase", *target)
            self.assertEqual(rc, 1, out)
            self.assertIn("endpoint parity is required", out)

    def test_validated_refused_for_mutation(self):
        self._mutation_at_implemented()
        self.ev("replay")
        self.ev("unit-tests")
        rc, out = self.run_l("set-phase", "validated")
        self.assertEqual(rc, 1)
        self.assertIn("proves nothing about writes", out)

    def test_unit_only_requires_static_and_unit_tests(self):
        self._mutation_at_implemented()
        self.ev("unit-tests")
        rc, out = self.run_l("set-phase", "validated:unit-only", "--reason", "write path")
        self.assertEqual(rc, 1)
        self.assertIn("static", out)
        self.ev("static")
        self.assertEqual(self.run_l("set-phase", "validated:unit-only", "--reason", "write path")[0], 0)
        self.assertEqual(ledger.validation_level(self.man()), "unit-only")

    def test_unit_tests_cannot_be_waived_for_writes(self):
        self._mutation_at_implemented()
        self.ev("static")
        self.run_l("add-deviation", "--summary", "tests waived: no test setup")
        m = self.man()
        m["deviations"][0]["status"] = "approved"
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        self.assertEqual(self.run_l("set-phase", "validated:unit-only", "--reason", "x")[0], 1)

    def test_dev_mutation_requires_dev_mutation_evidence(self):
        self._mutation_at_implemented()
        self.ev("static")
        self.ev("unit-tests")
        rc, out = self.run_l("set-phase", "validated:dev-mutation")
        self.assertEqual(rc, 1)
        self.assertIn("dev-mutation", out)
        self.ev("dev-mutation")
        self.assertEqual(self.run_l("set-phase", "validated:dev-mutation")[0], 0)
        self.assertEqual(ledger.validation_level(self.man()), "dev-mutation")

    def test_dev_mutation_refused_for_query(self):
        self.put(phase="implemented")
        self.assertEqual(self.run_l("set-phase", "validated:dev-mutation")[0], 1)

    def test_mixed_needs_replay_for_read_part(self):
        self._mutation_at_implemented("mixed")
        self.ev("static")
        self.ev("unit-tests")
        rc, out = self.run_l("set-phase", "validated:unit-only", "--reason", "write")
        self.assertEqual(rc, 1)
        self.assertIn("replay", out)
        self.ev("replay")
        self.assertEqual(self.run_l("set-phase", "validated:unit-only", "--reason", "write")[0], 0)

    def test_new_side_states(self):
        for st in ("blocked:approval-required", "blocked:cleanup-not-defined", "failed"):
            self.assertEqual(self.run_l("set-phase", st, "--reason", "x")[0], 0, st)

    def test_status_shows_operation_and_level(self):
        self._mutation_at_implemented()
        self.ev("static")
        rc, out = self.run_l("status")
        self.assertIn("mutation", out)
        self.assertIn("validation static", out)

    # ------------------------------------------------------------------ live-test prerequisites
    def test_fixtures_cleanup_and_expected_effects(self):
        self.assertEqual(self.run_l("register-fixture", "--table", "actionables", "--id", "901",
                                    "--marker", "ZMIG-TEST-1")[0], 0)
        self.assertEqual(self.run_l("register-fixture", "--table", "actionables", "--id", "901",
                                    "--marker", "x")[0], 2)  # duplicate
        self.assertEqual(self.run_l("set-cleanup", "--file", self.tmpfile("empty.sql", " "), "--reversible", "yes")[0], 2)
        rc, out = self.run_l("set-cleanup", "--file", self.tmpfile("c.sql", "update actionables set x=1"),
                             "--reversible", "no")
        self.assertEqual(rc, 0)
        self.assertIn("not reversible", out)
        self.assertEqual(self.run_l("add-expected-effect", "--table", "actionables", "--id", "901",
                                    "--change", "update")[0], 2)  # column required
        self.assertEqual(self.run_l("add-expected-effect", "--table", "actionables", "--id", "901",
                                    "--change", "update", "--column", "actionable_status", "--to", "Closed")[0], 0)
        mt = self.man()["mutation_test"]
        self.assertEqual(mt["fixtures"][0]["marker"], "ZMIG-TEST-1")
        self.assertFalse(mt["cleanup"]["reversible"])
        self.assertEqual(mt["expected_effects"][0]["to"], "Closed")

    def test_scope_proposal_accepts_mutation_fields(self):
        good = self.tmpfile("s.json", '{"mutation_fields": ["updateActionable"], "allow_paths": []}')
        rc, out = self.run_l("propose-scope", "--json-file", good)
        self.assertEqual(rc, 0, out)
        self.assertIn("mutation field updateActionable", out)
        bad = self.tmpfile("b.json", '{"mutation_fields": ["not a field"]}')
        self.assertEqual(self.run_l("propose-scope", "--json-file", bad)[0], 2)
