"""v0.5.0 ledger behaviour for function-backed units: start, strategy gate (both decisions, never
automatic), invocation/path-scope gates kept, migrated endpoint units not downgraded."""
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

FN = "app_add_orders_step_1_complete_wo_actionable"


def path(pid, status, mechanism, fields=(), dead=False):
    return {"id": pid, "entry": {"kind": "rest-endpoint", "detail": "POST /orders/add-orders/step-1/complete/v0.0.1"},
            "mechanism": mechanism, "confidence": "exact", "possibly_dead": dead, "status": status,
            "function_backed": status == "function-backed", "function_fields": list(fields),
            "services": {"db_access": "orders", "callers": [], "api": "orders"},
            "hops": [{"class": "OrderModuleV1ApiService", "method": "addOrdersStep1Complete"},
                     {"class": "OrderModuleV1ApiController", "method": "addOrdersStep1CompleteV001Post",
                      "route": "POST /orders/add-orders/step-1/complete/v0.0.1"}]}


def invocation(status, paths):
    return {"start": {"function": FN}, "overall_entry": "rest-endpoint", "entry_kinds": ["rest-endpoint"],
            "status": status, "mechanisms": sorted({p["mechanism"] for p in paths}), "partially_migrated": False,
            "services": ["orders"], "multi_service": False, "shared_documents": {}, "possibly_dead_paths": [],
            "missing_evidence": [], "paths": paths,
            "function_backed_paths": [p["id"] for p in paths if p["function_backed"]],
            "function_fields": sorted({f for p in paths for f in p["function_fields"]}),
            "logic_in_database": status != "migrated",
            "start_allowed": {"migrated": "no"}.get(status, "yes")}


FB_MAP = invocation("function-backed", [path("P1", "function-backed", "postgraphile",
                                            ["appAddOrdersStep1CompleteWoActionable"])])
LEGACY_MAP = invocation("legacy", [path("P1", "legacy", "database-service")])
MIGRATED_MAP = invocation("migrated", [path("P1", "migrated", "postgraphile")])


class FunctionBackedLedger(GuardEnv):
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

    def man(self):
        svc, slug = zmlib.active_endpoint(self.cfg)
        return zmlib.read_manifest(svc, slug, self.cfg)

    def unit(self, inv_map, *init_args):
        rc, out = self.run_l("init", "orders", *(init_args or ("--function", FN, "--signature", "bigint, jsonb, jsonb")))
        self.assertEqual(rc, 0, out)
        self.run_l("attach", "--kind", "behavior-sheet", "--file", self.tmpfile("sheet.md", "# sheet\n- B1\n"))
        rc, out = self.run_l("set-invocation", "--file", self.tmpfile("map.json", json.dumps(inv_map)))
        self.assertEqual(rc, 0, out)
        return out

    def decide(self, choice, rationale):
        rc, out = self.run_l("decide-strategy", choice, "--rationale", rationale)
        self.assertEqual(rc, 77, out)                       # the user's decision: scope approval first
        aid = re.search(r"approval scope (\w+)", out).group(1)
        zmlib.grant_approval(aid, "user-prompt", cfg=self.cfg)
        rc, out = self.run_l("decide-strategy", choice, "--rationale", rationale)
        self.assertEqual(rc, 0, out)
        return out

    # ------------------------------------------------------------------ start + no automatic strategy
    def test_function_backed_unit_starts_and_strategy_stays_undecided(self):
        out = self.unit(FB_MAP)
        self.assertIn("status function-backed", out)
        m = self.man()
        self.assertEqual(m["strategy"]["decision"], "undecided")     # never chosen automatically
        self.assertEqual(m["invocation"]["status"], "function-backed")
        self.assertEqual(m["invocation"]["function_backed_paths"], ["P1"])
        self.assertTrue(m["invocation"]["paths"][0]["function_backed"])
        self.assertTrue(ledger.uses_db_function(m))
        self.assertEqual(self.run_l("set-phase", "traced")[0], 0)
        rc, out = self.run_l("set-phase", "mapped")
        self.assertEqual(rc, 1)
        self.assertIn("decide-strategy", out)
        rc, out = self.run_l("status")
        self.assertIn("invocation rest-endpoint/function-backed", out)
        self.assertIn("function-backed P1", out)
        self.assertIn("strategy undecided", out)

    def test_strategy_keep_function(self):
        self.unit(FB_MAP)
        self.run_l("set-phase", "traced")
        out = self.decide("keep-function", "parity: one transaction, SECURITY DEFINER, other callers")
        self.assertIn("keep-function leaves them as they are", out)
        self.assertEqual(self.man()["strategy"]["decision"], "keep-function")
        rc, out = self.run_l("set-phase", "mapped")                  # path-scope gate still applies
        self.assertEqual(rc, 1)
        self.assertIn("set-path-scope", out)
        self.assertEqual(self.run_l("set-path-scope", "--in", "P1")[0], 0)
        self.assertEqual(self.run_l("set-phase", "mapped")[0], 0)

    def test_strategy_reimplement_java(self):
        self.unit(FB_MAP)
        self.run_l("set-phase", "traced")
        out = self.decide("reimplement-java", "KT doc: orchestration belongs in Spring; CRUD documents")
        self.assertIn("reimplement-java replaces those calls", out)
        self.assertEqual(self.man()["strategy"]["decision"], "reimplement-java")
        self.run_l("set-path-scope", "--in", "P1")
        self.assertEqual(self.run_l("set-phase", "mapped")[0], 0)
        # changing the decision is again a user decision (new scope approval)
        rc, out = self.run_l("decide-strategy", "keep-function", "--rationale", "lead asked to keep parity")
        self.assertEqual(rc, 77, out)
        self.assertEqual(self.man()["strategy"]["decision"], "reimplement-java")

    def test_legacy_function_unit_still_needs_strategy(self):
        self.unit(LEGACY_MAP)
        self.run_l("set-phase", "traced")
        rc, out = self.run_l("set-phase", "mapped")
        self.assertEqual(rc, 1)
        self.assertIn("decide-strategy", out)

    def test_function_unit_refuses_a_migrated_map(self):
        self.run_l("init", "orders", "--function", FN)
        rc, out = self.run_l("set-invocation", "--file", self.tmpfile("m.json", json.dumps(MIGRATED_MAP)))
        self.assertEqual(rc, 2, out)
        self.assertIn("function-backed, not migrated", out)
        self.assertNotIn("invocation", self.man())

    def test_dead_function_backed_path_needs_hold_not_invention(self):
        dead = invocation("unknown", [path("P1", "function-backed", "postgraphile", ["appX"], dead=True)])
        self.unit(dead)
        self.run_l("set-phase", "traced")
        self.decide("keep-function", "kept: function has three other callers")
        rc, out = self.run_l("set-phase", "mapped")
        self.assertEqual(rc, 1)
        self.assertIn("hold:decision", out)

    # ------------------------------------------------------------------ endpoint units: no wrong downgrade
    def test_endpoint_unit_with_function_backed_path_requires_strategy(self):
        self.unit(FB_MAP, "POST /orders/add-orders/step-1/complete/v0.0.1")
        self.assertTrue(ledger.uses_db_function(self.man()))

    def test_correctly_migrated_endpoint_is_not_downgraded(self):
        self.unit(MIGRATED_MAP, "POST /orders/add-orders/step-1/complete/v0.0.1")
        m = self.man()
        self.assertEqual(m["invocation"]["status"], "migrated")
        self.assertFalse(ledger.uses_db_function(m))               # no strategy decision demanded
        self.assertEqual(ledger.function_backed_paths(m), [])
        # manifests from before v0.5.0 (no per-path status) keep their previous reading
        old = {"endpoint": "GET /x", "invocation": {"status": "migrated",
                                                     "paths": [{"id": "P1", "mechanism": "postgraphile"}]}}
        self.assertFalse(ledger.uses_db_function(old))


if __name__ == "__main__":
    import unittest
    unittest.main()
