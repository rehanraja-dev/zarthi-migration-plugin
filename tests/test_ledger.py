import contextlib
import io
import json
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard"))
from harness import GuardEnv, zmlib, PLUGIN, CONTROLLER, DOCS  # noqa: E402

sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
import ledger  # noqa: E402

EP = "POST /module/objective/meeting-listing/v0.0.1"


class Ledger(GuardEnv):
    with_git = True

    def run_l(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = ledger.main(list(argv))
        return rc, out.getvalue() + err.getvalue()

    def init(self):
        rc, out = self.run_l("init", "objectives", EP, "--controller-file", CONTROLLER,
                             "--controller-method", "moduleObjectiveMeetingListingV001Post")
        self.assertEqual(rc, 0, out)
        self.slug = zmlib.slugify(EP)
        return zmlib.read_manifest("objectives", self.slug, self.cfg)

    def man(self):
        return zmlib.read_manifest("objectives", self.slug, self.cfg)

    def tmpfile(self, name, text):
        p = os.path.join(self.tmp, name)
        with open(p, "w") as f:
            f.write(text)
        return p

    def grant_pending(self, aid):
        return zmlib.grant_approval(aid, "user-prompt", cfg=self.cfg)

    def test_init_and_activate(self):
        m = self.init()
        self.assertEqual((m["phase"], m["style"], m["allow_paths"], m["controller_switch"]),
                         ("planned", "in-place", [], False))
        self.assertEqual(zmlib.active_endpoint(self.cfg), ("objectives", "post-module-objective-meeting-listing-v0-0-1"))
        rc, out = self.run_l("init", "objectives", EP, "--controller-file", "x", "--controller-method", "y")
        self.assertEqual(rc, 2)
        self.assertEqual(self.run_l("activate", "objectives", self.slug)[0], 0)
        self.assertEqual(self.run_l("activate", "objectives", "nope")[0], 2)

    def test_phase_rules(self):
        self.init()
        rc, out = self.run_l("set-phase", "traced")
        self.assertEqual(rc, 1)
        self.assertIn("behavior-sheet.md", out)
        self.assertEqual(self.run_l("set-phase", "mapped")[0], 1)  # skip
        sheet = self.tmpfile("behavior-sheet.md", "# Behaviour\n- returns 200\n")
        self.assertEqual(self.run_l("attach", "--kind", "behavior-sheet", "--file", sheet)[0], 0)
        self.assertEqual(self.run_l("set-phase", "traced")[0], 0)
        self.assertEqual(self.run_l("set-phase", "mapped")[0], 0)
        with mock.patch.object(ledger, "AUDIT_SCRIPT", os.path.join(self.tmp, "missing.py")):
            self.assertEqual(self.run_l("set-phase", "implemented")[0], 75)
        self.run_l("add-evidence", "--claim", "audit clean", "--level", "VERIFIED", "--source", "audit_diff --endpoint",
                   "--kind", "check")
        fake = self.tmpfile("failed_audit.py", "print('one violation'); raise SystemExit(1)\n")
        with mock.patch.object(ledger, "AUDIT_SCRIPT", fake):
            self.assertEqual(self.run_l("set-phase", "implemented")[0], 1)
        self.assertEqual(self.run_l("set-phase", "implemented")[0], 0)
        self.assertEqual(self.run_l("set-phase", "validated")[0], 1)
        self.run_l("add-evidence", "--claim", "replay", "--level", "ASSUMPTION", "--kind", "replay")
        self.assertEqual(self.run_l("set-phase", "validated")[0], 1)
        self.run_l("add-evidence", "--claim", "replay ok", "--level", "VERIFIED", "--kind", "replay")
        self.assertEqual(self.run_l("set-phase", "validated")[0], 1)  # no unit tests and no waiver
        self.run_l("add-evidence", "--claim", "unit tests pass", "--level", "VERIFIED", "--kind", "unit-tests")
        self.assertEqual(self.run_l("set-phase", "validated")[0], 0)
        self.assertEqual(self.run_l("set-phase", "pr")[0], 1)
        self.assertEqual(self.run_l("set-phase", "reviewed")[0], 1)
        self.run_l("add-evidence", "--claim", "review", "--level", "VERIFIED", "--kind", "review")
        self.assertEqual(self.run_l("set-phase", "reviewed")[0], 0)
        self.assertEqual(self.run_l("set-phase", "pr")[0], 0)
        self.assertEqual(self.run_l("set-phase", "done")[0], 0)
        self.assertEqual(self.run_l("set-phase", "rejected", "--reason", "x")[0], 1)  # done is terminal
        self.assertEqual([h["to"] for h in self.man()["history"]],
                         ["planned", "traced", "mapped", "implemented", "validated", "reviewed", "pr", "done"])

    def test_lead_waiver_has_distinct_phase_and_requires_current_scope(self):
        self.init()
        m = self.man()
        m.update(phase="traced", classification={"operation": "mutation"})
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        self.assertEqual(self.run_l("set-phase", "mapped")[0], 1)
        args = ("parity-waiver", "--lead", "team lead", "--source", "PR 3291 review",
                "--reason", "dev fixture access unavailable")
        self.assertEqual(self.run_l(*args)[0], 77)
        approval, = zmlib.list_approvals("pending", self.cfg)
        self.grant_pending(approval["id"])
        self.assertEqual(self.run_l(*args)[0], 0)
        self.assertEqual(self.run_l("set-phase", "mapped")[0], 0)
        self.assertEqual(self.run_l("set-phase", "implemented")[0], 0)
        self.assertEqual(self.run_l("set-phase", "validated:parity-waived")[0], 1)
        for kind in ("static", "unit-tests"):
            self.run_l("add-evidence", "--claim", kind, "--level", "VERIFIED", "--kind", kind)
        self.assertEqual(self.run_l("set-phase", "validated:endpoint-parity")[0], 1)
        self.assertEqual(self.run_l("set-phase", "validated:parity-waived")[0], 0)
        self.assertIn("validation parity-waived", self.run_l("status")[1])
        m = self.man()
        m["allow_paths"].append("different.java")
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        self.assertIsNone(zmlib.parity_waiver(self.man()))
        self.assertIn("no longer applies", self.run_l("set-phase", "reviewed")[1])

    def test_approval_plan_reuses_read_grant_and_names_pending_operations(self):
        self.init()
        read = self.run_l("request-approval", "db_read", "--env", "dev")
        self.assertEqual(read[0], 0)
        first, = zmlib.list_approvals("pending", self.cfg)
        second = zmlib.create_pending("scope", action_hash="scope-hash", summary="review scope", cfg=self.cfg)
        self.assertIn(f"approve {first['id']} {second['id']}", self.run_l("approval-plan", first["id"], second["id"])[1])
        self.grant_pending(first["id"])
        self.assertIn("already granted", self.run_l("request-approval", "db_read", "--env", "dev")[1])
        self.assertEqual(self.run_l("approval-plan", first["id"], second["id"])[0], 2)

    def _at_implemented_with_replay(self):
        self.init()
        m = self.man()
        m["phase"] = "implemented"
        m["evidence"] = [{"kind": "replay", "level": "VERIFIED", "claim": "replay ok", "source": "x"}]
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)

    def test_undecided_deviation_blocks_validated(self):
        # Pilot 1 reviewer F1
        self._at_implemented_with_replay()
        self.run_l("add-evidence", "--claim", "unit", "--level", "VERIFIED", "--kind", "unit-tests")
        self.run_l("add-deviation", "--summary", "tie order by id")
        rc, out = self.run_l("set-phase", "validated")
        self.assertEqual(rc, 1)
        self.assertIn("D1", out)
        m = self.man()
        m["deviations"][0]["status"] = "approved"
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        self.assertEqual(self.run_l("set-phase", "validated")[0], 0)

    def test_tests_waiver_must_be_approved(self):
        # Pilot 1 reviewer F5
        self._at_implemented_with_replay()
        self.run_l("add-deviation", "--summary", "tests waived: service has no test dependency")
        m = self.man()
        m["deviations"][0]["status"] = "rejected"
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        self.assertEqual(self.run_l("set-phase", "validated")[0], 1)
        m["deviations"][0]["status"] = "approved"
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        self.assertEqual(self.run_l("set-phase", "validated")[0], 0)

    def test_implemented_runs_audit_script(self):
        self.init()
        m = self.man()
        m["phase"] = "mapped"
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        fake = self.tmpfile("audit_ok.py", "import sys; sys.exit(0)\n")
        with mock.patch.object(ledger, "AUDIT_SCRIPT", fake):
            self.assertEqual(self.run_l("set-phase", "implemented")[0], 0)
        self.assertEqual(self.man()["evidence"][-1]["kind"], "audit")
        m = self.man()
        m["phase"] = "mapped"
        m["evidence"] = []
        m["history"].append({"ts": zmlib.iso(), "from": "implemented", "to": "mapped"})
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        bad = self.tmpfile("audit_bad.py", "print('violation x'); import sys; sys.exit(1)\n")
        with mock.patch.object(ledger, "AUDIT_SCRIPT", bad):
            rc, out = self.run_l("set-phase", "implemented")
        self.assertEqual(rc, 1)
        self.assertIn("violation x", out)

    def test_unit_only_and_side_states(self):
        self.init()
        m = self.man()
        m["phase"] = "implemented"
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        self.assertEqual(self.run_l("set-phase", "validated:unit-only")[0], 2)  # reason mandatory
        self.assertEqual(self.run_l("set-phase", "validated:unit-only", "--reason", "writes")[0], 1)  # no evidence
        self.run_l("add-evidence", "--claim", "tests", "--level", "VERIFIED", "--kind", "unit-tests")
        self.grant("net_read", env="dev", endpoint=f"objectives/{self.slug}")
        self.assertEqual(self.run_l("set-phase", "validated:unit-only", "--reason", "x")[0], 1)
        m = self.man()
        # v0.3.0: the classification replaces the never-set has_write_paths flag
        m["classification"] = {"operation": "mutation", "write_kind": "single-step"}
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        # v0.6.0: a REST write endpoint needs endpoint parity; unit-only stays for non-REST write units only
        self.assertEqual(self.run_l("set-phase", "validated:unit-only", "--reason", "write endpoint")[0], 1)
        m = self.man()
        m["unit"] = {"kind": "function", "id": "fn:app_x"}
        m["invocation"] = {"paths": [{"id": "P1", "entry": "scheduled-job"}]}
        m["deviations"] = [{"id": "D1", "status": "approved", "summary": "endpoint parity not applicable: scheduled job"}]
        zmlib.write_manifest("objectives", self.slug, m, self.cfg)
        self.assertEqual(self.run_l("set-phase", "validated:unit-only", "--reason", "write endpoint")[0], 1)  # no static
        self.run_l("add-evidence", "--claim", "check_mutation clean", "--level", "VERIFIED", "--kind", "static")
        self.assertEqual(self.run_l("set-phase", "validated:unit-only", "--reason", "write endpoint")[0], 0)
        self.assertEqual(self.run_l("set-phase", "blocked:db")[0], 2)
        self.assertEqual(self.run_l("set-phase", "blocked:db", "--reason", "vpn")[0], 0)
        self.assertEqual(self.run_l("set-phase", "pr")[0], 1)
        self.assertEqual(self.run_l("set-phase", "implemented")[0], 2)  # back needs reason
        self.run_l("add-evidence", "--claim", "review", "--level", "VERIFIED", "--kind", "review")
        self.assertEqual(self.run_l("set-phase", "reviewed")[0], 0)

    def test_scope_proposal_requires_grant(self):
        self.init()
        prop = {"allow_paths": [f"{DOCS}/new-doc.graphql"], "allow_globs": ["backend/services/objectives/src/test/**"],
                "service_classes": {"backend/services/objectives/src/main/java/S.java":
                                    {"allowed_methods": ["a"], "allow_new_methods": True}},
                "controller_switch": True}
        rc, out = self.run_l("propose-scope", "--json-file", self.tmpfile("p.json", json.dumps(prop)))
        self.assertEqual(rc, 0, out)
        aid = zmlib.list_approvals("pending", self.cfg)[0]["id"]
        self.assertIn(f"approve {aid}", out)
        self.assertEqual(self.run_l("apply-scope", aid)[0], 77)
        self.assertEqual(self.man()["allow_paths"], [])
        self.grant_pending(aid)
        self.assertEqual(self.run_l("apply-scope", aid)[0], 0)
        m = self.man()
        self.assertEqual((m["allow_paths"], m["controller_switch"]), (prop["allow_paths"], True))
        self.assertEqual(self.run_l("apply-scope", aid)[0], 77)  # single use

    def test_scope_proposal_rejects_bad_entries(self):
        self.init()
        for prop in ({"allow_paths": [".env"]}, {"allow_globs": ["../x/**"]}, {"phase": "done"},
                     {"allow_paths": ["/abs/x.java"]}):
            rc, _ = self.run_l("propose-scope", "--json-file", self.tmpfile("p.json", json.dumps(prop)))
            self.assertEqual(rc, 2, prop)

    def test_deviation_and_request_approval(self):
        self.init()
        self.assertEqual(self.run_l("add-deviation", "--summary", "tie order by id")[0], 0)
        self.assertEqual(self.man()["deviations"][0], {"id": "D1", "summary": "tie order by id", "status": "proposed"})
        rc, out = self.run_l("set-deviation", "D1", "approved")
        self.assertEqual(rc, 77)
        aid = zmlib.list_approvals("pending", self.cfg)[0]["id"]
        self.grant_pending(aid)
        self.assertEqual(self.run_l("set-deviation", "D1", "approved")[0], 0)
        self.assertEqual(self.man()["deviations"][0]["status"], "approved")
        rc, out = self.run_l("request-approval", "db_read", "--env", "dev", "--summary", "row counts")
        self.assertEqual(rc, 0)
        self.assertIn("approve ", out)
        self.assertEqual(self.run_l("request-approval", "bogus")[0], 2)
        self.assertEqual(self.run_l("request-approval", "scope")[0], 2)

    def test_evidence_file_side_effects_status(self):
        self.init()
        f = self.tmpfile("result.json", '{"rows": 3}')
        self.assertEqual(self.run_l("add-evidence", "--claim", "c", "--level", "VERIFIED", "--kind", "check",
                                    "--file", f)[0], 0)
        e = self.man()["evidence"][-1]
        self.assertEqual(len(e["sha256"]), 64)
        self.assertTrue((zmlib.endpoint_dir("objectives", self.slug, self.cfg) / "evidence" /
                         f"{e['sha256'][:8]}-result.json").exists())
        sheet = self.tmpfile("behavior-sheet.md", "# sheet\n")
        self.run_l("add-evidence", "--claim", "trace", "--level", "VERIFIED", "--kind", "trace", "--file", sheet)
        self.assertTrue((zmlib.endpoint_dir("objectives", self.slug, self.cfg) / "behavior-sheet.md").exists())
        rep = self.tmpfile("final.md", "# final\n")
        self.run_l("attach", "--kind", "final", "--file", rep)
        self.assertTrue((zmlib.endpoint_dir("objectives", self.slug, self.cfg) / "reports" / "final.md").exists())
        self.assertEqual(self.run_l("record-side-effect", "--env", "dev", "--what", "row created", "--ids", "1,2",
                                    "--cleanup", "delete rows")[0], 0)
        self.assertEqual(self.man()["side_effects"][0]["ids"], ["1", "2"])
        rc, out = self.run_l("status", "--json")
        self.assertEqual(json.loads(out)["endpoints"][0]["phase"], "planned")
        rc, out = self.run_l("resume")
        self.assertIn("next:", out)
        self.assertTrue(any(ev["event"] == "ledger_init" for ev in self.events()))


if __name__ == "__main__":
    unittest.main()
