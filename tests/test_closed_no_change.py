"""v0.7.0 closed:no-change: a keep-function unit whose in-scope paths already call the database function
through PostGraphile closes as a distinct terminal state ("PostgreSQL-backed (approved exception)"),
never counted as Java-migrated. Success path and every refusal."""
import contextlib
import importlib
import io
import json
import os
import re
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard"))
from harness import GuardEnv, zmlib, PLUGIN, CONTROLLER, SVC_CLASS  # noqa: E402

sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
import ledger  # noqa: E402
import inventory  # noqa: E402

FN = "app_add_orders_step_1_complete_wo_actionable"
RATIONALE = ("Already invoked through PostGraphile; CRUD would risk atomicity, rollback, trigger order, RLS, "
             "usage calculation and error compatibility")
EXCEPTION = "Function stays PostgreSQL-backed for Task 291; must not be reported as Java-reimplemented"


def full_map(mechanism="postgraphile", status="function-backed", dead=False, extra_paths=(), map_status=None,
             missing=()):
    fb = status == "function-backed"
    p1 = {"id": "P1", "entry": {"kind": "rest-endpoint", "detail": "POST /orders/x/v0.0.1"},
          "mechanism": mechanism, "confidence": "exact", "possibly_dead": dead, "status": status,
          "function_backed": fb, "function_fields": ["appAddOrdersStep1CompleteWoActionable"] if fb else [],
          "services": {"db_access": "objectives", "callers": [], "api": "objectives"},
          "hops": [{"service": "objectives", "file": SVC_CLASS, "class": "RequestModuleGraphqlService",
                    "method": "meetingListing", "document": "single-doc" if fb else None},
                   {"service": "objectives", "file": CONTROLLER, "class": "RequestsModuleV1ApiController",
                    "method": "m", "route": "POST /orders/x/v0.0.1"}]}
    paths = [p1] + list(extra_paths)
    return {"start": {"function": FN}, "overall_entry": "rest-endpoint", "entry_kinds": ["rest-endpoint"],
            "status": map_status or status, "mechanisms": sorted({p["mechanism"] for p in paths}),
            "partially_migrated": False, "services": ["objectives"], "multi_service": False,
            "shared_documents": {}, "possibly_dead_paths": [p["id"] for p in paths if p["possibly_dead"]],
            "missing_evidence": list(missing), "paths": paths,
            "function_backed_paths": [p["id"] for p in paths if p["function_backed"]],
            "function_fields": ["appAddOrdersStep1CompleteWoActionable"], "logic_in_database": True,
            "start_allowed": "yes"}


class ClosedNoChange(GuardEnv):
    with_git = True

    # ------------------------------------------------------------------ helpers
    def run_l(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = ledger.main(list(argv))
        return rc, out.getvalue()

    def write(self, name, obj):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write(obj if isinstance(obj, str) else json.dumps(obj))
        return p

    def man(self):
        s, slug = zmlib.active_endpoint(self.cfg)
        return zmlib.read_manifest(s, slug, self.cfg)

    def put(self, **kw):
        s, slug = zmlib.active_endpoint(self.cfg)
        m = zmlib.read_manifest(s, slug, self.cfg)
        m.update(kw)
        zmlib.write_manifest(s, slug, m, self.cfg)

    def approved(self, *argv):
        rc, out = self.run_l(*argv)
        self.assertEqual(rc, 77, out)
        zmlib.grant_approval(re.search(r"approval scope (\w+)", out).group(1), "user-prompt", cfg=self.cfg)
        rc, out = self.run_l(*argv)
        self.assertEqual(rc, 0, out)
        return out

    def unit(self, inv=None, strategy="keep-function", scope="P1", exception=True, no_change=True):
        self.assertEqual(self.run_l("init", "objectives", "--function", FN, "--signature", "bigint, jsonb, jsonb")[0], 0)
        self.run_l("classify", "--operation", "mutation", "--write-kind", "single-step", "--mechanism",
                   "function-mutation", "--db-functions", FN)
        self.assertEqual(self.run_l("set-invocation", "--file", self.write("map.json", inv or full_map()))[0], 0)
        if strategy:
            self.approved("decide-strategy", strategy, "--rationale", RATIONALE)
        if scope:
            self.assertEqual(self.run_l("set-path-scope", "--in", scope)[0], 0)
        if exception and strategy == "keep-function":
            self.approved("record-exception", "--summary", EXCEPTION)
        if no_change and strategy == "keep-function" and scope:
            rc, out = self.run_l("record-no-change", "--claim", "P1 already calls the function field",
                                 "--source", "OrderModuleV1ApiService.java:2556")
            self.assertEqual(rc, 0, out)

    def close(self):
        return self.run_l("set-phase", "closed:no-change")

    def refused(self, *needles):
        rc, out = self.close()
        self.assertEqual(rc, 1, out)
        for n in needles:
            self.assertIn(n, out)
        self.assertNotEqual(self.man()["phase"], "closed:no-change")
        return out

    # ------------------------------------------------------------------ success
    def test_successful_closure_and_reporting(self):
        self.unit()
        m = self.man()
        self.assertEqual(zmlib.parity_status(m), "exempt-no-change")      # no baseline/parity needed
        self.assertIsNone(zmlib.implementation_blocker(m))
        rc, out = self.close()
        self.assertEqual(rc, 0, out)
        m = self.man()
        self.assertEqual(m["phase"], "closed:no-change")
        c = m["closure"]
        self.assertEqual(c["status_label"], "PostgreSQL-backed (approved exception)")
        self.assertFalse(c["java_reimplemented"])
        self.assertEqual(c["endpoint_parity"], "exempt-no-change")
        self.assertEqual(c["strategy"]["rationale"], RATIONALE)
        self.assertEqual(c["invocation"]["paths_in_scope"], ["P1"])
        self.assertTrue(c["invocation"]["evidence"].startswith("evidence/"))
        hist = [h["to"] for h in m["history"]]
        for skipped in ("mapped", "implemented", "validated", "reviewed", "pr", "done"):
            self.assertNotIn(skipped, hist)                                # no simulated progression
        rc, report = self.run_l("closure-report")
        self.assertEqual(rc, 0, report)
        self.assertIn("PostgreSQL-backed (approved exception)", report)
        self.assertIn("No Java reimplementation occurred", report)
        self.assertIn(RATIONALE, report)
        self.assertIn("appAddOrdersStep1CompleteWoActionable", report)
        self.assertIn("exempt-no-change", report)
        rc, st = self.run_l("status", "--all")
        self.assertIn("closed:no-change — PostgreSQL-backed (approved exception), no Java reimplementation", st)
        self.assertIn("java-migrated 0 · PostgreSQL-backed (approved exception) 1 (not Java-migrated)", st)
        # terminal and distinct from done / rejected / superseded
        for target in ("done", "superseded", "rejected", "mapped"):
            rc, out = self.run_l("set-phase", target, "--reason", "x")
            self.assertEqual(rc, 1, target)
            self.assertIn("terminal", out)

    def test_outcomes_are_distinct(self):
        self.assertEqual([ledger.outcome_of({"phase": p}) for p in ("done", "closed:no-change", "rejected",
                                                                    "superseded", "pr")],
                         ["java-migrated", "postgresql-backed-exception", "rejected", "superseded", "open"])

    def test_inventory_never_counts_closure_as_java_migrated(self):
        self.unit()
        self.close()
        p = mock.patch.object(inventory, "zmlib", importlib.import_module("zmlib"))
        p.start()
        self.addCleanup(p.stop)
        self.assertEqual(inventory.ledger_function_phases(self.cfg), {FN: "closed:no-change"})
        rows = [{"function": FN, "status": "function-backed", "closure": inventory.CLOSED_LABEL},
                {"function": "app_b", "status": "function-backed", "closure": None},
                {"function": "app_c", "status": "not-referenced", "closure": None, "ledger_phase": "done"},
                {"function": "app_d", "status": "legacy", "closure": None}]
        self.assertEqual(inventory.function_totals(rows),
                         {"java_migrated": 1, "postgresql_backed_exception": 1, "function_backed_open": 1,
                          "legacy_or_partial": 1, "needs_check": 0})

    # ------------------------------------------------------------------ refusals
    def test_refused_for_legacy_in_scope_path(self):
        self.unit(inv=full_map(mechanism="database-service", status="legacy"), no_change=False)
        self.refused("still uses legacy database access (database-service)", "exempt-no-change")
        rc, out = self.run_l("record-no-change", "--claim", "x", "--source", "y")
        self.assertEqual(rc, 1)
        self.assertIn("not a no-change unit", out)

    def test_refused_for_unresolved_or_incomplete_invocation(self):
        self.unit(inv=full_map(map_status="unknown", missing=["no Java reference for one caller"]), no_change=False)
        self.refused("status is unknown (incomplete)", "missing evidence")
        dead = full_map(dead=True)
        self.put(invocation=dict(self.man()["invocation"], paths=[dict(self.man()["invocation"]["paths"][0],
                                                                        possibly_dead=True)]))
        self.refused("possibly dead")
        self.assertTrue(dead["paths"][0]["possibly_dead"])

    def test_refused_for_unknown_entry_point(self):
        self.unit(no_change=False)
        inv = self.man()["invocation"]
        inv["paths"][0]["entry"] = "unknown"
        self.put(invocation=inv)
        self.refused("no resolved entry point")

    def test_refused_without_invocation_map(self):
        self.unit()
        self.put(invocation=None)
        self.refused("no invocation map")

    def test_refused_without_path_scope(self):
        self.unit(scope=None)
        self.refused("no explicit path scope", "no recorded no-change evidence")

    def test_refused_without_strategy_approval(self):
        self.unit(strategy=None, exception=False)
        self.put(strategy={"decision": "keep-function", "rationale": RATIONALE, "approval": None})
        self.refused("no user-granted scope approval")
        self.put(strategy={"decision": "keep-function", "rationale": RATIONALE, "approval": "deadbeef"})
        self.refused("no user-granted scope approval")

    def test_refused_for_undecided_strategy(self):
        self.unit(strategy=None)
        self.refused("strategy keep-function is not decided")

    def test_refused_for_reimplement_java(self):
        self.unit(strategy="reimplement-java")
        self.refused("strategy is reimplement-java", "no approved architecture exception")
        self.assertEqual(self.run_l("record-exception", "--summary", EXCEPTION)[0], 2)

    def test_refused_without_approved_exception(self):
        self.unit(exception=False)
        self.refused("no approved architecture exception")
        self.put(architecture_exception={"summary": EXCEPTION, "approval": "nope"})
        self.refused("no approved architecture exception")

    def test_refused_without_no_change_evidence(self):
        self.unit(no_change=False)
        self.refused("no recorded no-change evidence")

    def test_no_change_refused_when_path_files_changed(self):
        self.unit(no_change=False)
        with open(self.p(SVC_CLASS), "a", encoding="utf-8") as f:
            f.write("\n// changed\n")
        rc, out = self.run_l("record-no-change", "--claim", "x", "--source", "y")
        self.assertEqual(rc, 1, out)
        self.assertIn("changed since the unit base", out)

    def test_refused_when_scope_grants_changes(self):
        self.unit()
        self.put(allow_globs=["backend/services/objectives/src/test/**"])
        self.refused("grants app-code changes")

    def test_refused_after_implementation(self):
        self.unit()
        m = self.man()
        m["evidence"].append({"kind": "audit", "level": "VERIFIED", "claim": "audit_diff.py --endpoint exit 0"})
        self.put(evidence=m["evidence"])
        self.refused("already implemented")

    def test_refused_for_query_unit_without_function(self):
        self.assertEqual(self.run_l("init", "objectives", "POST /x/v0.0.1", "--controller-file", CONTROLLER,
                                    "--controller-method", "m")[0], 0)
        self.refused("only units that use a database function", "strategy keep-function is not decided")
