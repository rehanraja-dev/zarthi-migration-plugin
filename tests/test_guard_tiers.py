import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard"))
from harness import GuardEnv, zmlib, SVC_CLASS, DOCS, APP_YAML  # noqa: E402


class TierClassification(GuardEnv):
    def test_tier1_deny(self):
        m = self.manifest()
        for path, rule in [(os.path.join(self.home, ".pgpass"), "secret_path"),
                           (self.p(".env.local"), "secret_path"),
                           (self.p("backend/x/client-secret.json"), "secret_path"),
                           (self.p("certs/server.pem"), "secret_path"),
                           (self.p("deploy/id_rsa"), "secret_path"),
                           (str(zmlib.ledger_root(self.cfg) / "approvals/granted/x.json"), "ledger_dir"),
                           (os.path.join(self.data, "config.json"), "ledger_dir"),
                           (os.path.join(zmlib.plugin_root(), "hooks", "guard_edit.py"), "plugin_root"),
                           (self.p(".claude/settings.local.json"), "claude_settings")]:
            self.assertEqual(zmlib.classify_path(path, m, self.cfg), ("deny", rule), path)

    def test_ask_classes(self):
        m = self.manifest()
        cases = {"backend/shared/objectives-frontend-common/src/main/java/com/zarthi/dto/api/RequestsModuleV1Api.java": "contract_edit",
                 "backend/shared/x/dto/model/Foo.java": "contract_edit",
                 "backend/shared/x/src/main/resources/objectives-apis.yml": "contract_edit",
                 "backend/services/objectives/src/main/java/x/GenericWebClientService.java": "shared_client_edit",
                 "backend/shared/postgraphile-client-common/src/A.java": "shared_client_edit",
                 "backend/shared/spring-services-core/src/B.java": "shared_client_edit",
                 "postgraphile-v5/schema.graphql": "infra_edit",
                 "backend/services/objectives/pom.xml": "infra_edit",
                 APP_YAML: "infra_edit",
                 "Jenkinsfile.backend": "infra_edit",
                 ".github/workflows/ci.yml": "infra_edit",
                 "backend/db/migration/V1__x.sql": "db_object_edit",
                 "db/functions/f.txt": "db_object_edit"}
        for rel, cls in cases.items():
            self.assertEqual(zmlib.classify_path(rel, m, self.cfg), ("ask", cls), rel)

    def test_manifest_tiers(self):
        m = self.manifest()
        self.assertEqual(zmlib.classify_path(f"{DOCS}/single-doc.graphql", m, self.cfg), ("allow", "allow_paths"))
        self.assertEqual(zmlib.classify_path(f"{DOCS}/new-doc.graphql", m, self.cfg), ("allow", "allow_paths"))
        self.assertEqual(zmlib.classify_path(f"{DOCS}/shared-doc.graphql", m, self.cfg), ("ask", "shared_document"))
        self.assertEqual(zmlib.classify_path("backend/services/objectives/src/test/java/FooTest.java", m, self.cfg),
                         ("allow", "allow_globs"))
        self.assertEqual(zmlib.classify_path(SVC_CLASS, m, self.cfg), ("method_check", "service_class"))
        self.assertEqual(zmlib.classify_path(m["controller"]["file"], m, self.cfg), ("controller_check", "controller"))
        self.assertEqual(zmlib.classify_path("backend/services/objectives/src/main/java/Other.java", m, self.cfg),
                         ("ask", "outside_manifest"))
        self.assertEqual(zmlib.classify_path("backend/services/objectives/src/main/java/Other.java", None, self.cfg),
                         ("ask", "no_active_endpoint"))
        m2 = dict(m, controller_switch=False)
        self.assertEqual(zmlib.classify_path(m["controller"]["file"], m2, self.cfg), ("ask", "outside_manifest"))
        self.assertEqual(zmlib.classify_path("/etc/hosts", m, self.cfg), ("outside", "outside_repo"))

    def test_doc_call_sites(self):
        self.assertEqual(zmlib.doc_call_sites(f"{DOCS}/shared-doc.graphql", self.cfg), 2)
        self.assertEqual(zmlib.doc_call_sites(f"{DOCS}/single-doc.graphql", self.cfg), 1)

    def test_symlink_resolved(self):
        m = self.manifest()
        link = self.p("backend/services/objectives/src/test/link.yaml")
        os.symlink(self.p(APP_YAML), link)
        self.assertEqual(zmlib.classify_path(link, m, self.cfg), ("ask", "infra_edit"))
        link2 = self.p("backend/services/objectives/src/test/sneaky.txt")
        os.symlink(os.path.join(self.data, "config.json"), link2)
        self.assertEqual(zmlib.classify_path(link2, m, self.cfg)[0], "deny")

    def test_glob_semantics(self):
        self.assertTrue(zmlib.glob_match(".env", "**/.env*"))
        self.assertTrue(zmlib.glob_match("a/b/.env.prod", "**/.env*"))
        self.assertTrue(zmlib.glob_match("postgraphile-v5/a/b", "postgraphile-v5/**"))
        self.assertFalse(zmlib.glob_match("x/postgraphile-v5/a", "postgraphile-v5/**"))
        self.assertTrue(zmlib.glob_match("backend/shared/a/b/dto/api/X.java", "backend/shared/**/dto/api/**"))
        self.assertFalse(zmlib.glob_match("backend/services/a/dto/api/X.java", "backend/shared/**/dto/api/**"))


class GuardEditHook(GuardEnv):
    def test_decisions_and_events(self):
        self.manifest()
        out = self.run_hook("guard_edit.py", self.edit_payload(f"{DOCS}/single-doc.graphql", old_string="id }",
                                                                new_string="id name }"))
        self.assertEqual(self.decision(out), "allow")
        out = self.run_hook("guard_edit.py", self.edit_payload(".env", tool="Write", content="X=1"))
        self.assertEqual(self.decision(out), "deny")
        out = self.run_hook("guard_edit.py", self.edit_payload("backend/services/objectives/pom.xml", tool="Write",
                                                                content="<project/>"))
        self.assertEqual(self.decision(out), "ask")
        self.assertIn("infra_edit", out["hookSpecificOutput"]["permissionDecisionReason"])
        self.assertLessEqual(len(out["hookSpecificOutput"]["permissionDecisionReason"].split()), 61)
        out = self.run_hook("guard_edit.py", self.edit_payload("src/Other.java", tool="Write", content="x"))
        self.assertEqual(self.decision(out), "ask")
        ev = self.events()
        self.assertEqual([e["decision"] for e in ev], ["allow", "deny", "ask", "ask"])
        self.assertTrue(all(set(e) == set(zmlib.EVENT_FIELDS) for e in ev))
        self.assertTrue(all(e["actor"] == "hook" for e in ev))

    def test_ledger_write_denied_even_with_relative_path(self):
        self.manifest()
        ledger_file = os.path.relpath(str(zmlib.ledger_root(self.cfg) / "active.json"), self.repo)
        out = self.run_hook("guard_edit.py", self.edit_payload(ledger_file, tool="Write", content="{}"))
        self.assertEqual(self.decision(out), "deny")

    def test_inactive_outside_repo(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        out = self.run_hook("guard_edit.py", self.edit_payload(os.path.join(other, "a.txt"), tool="Write",
                                                                content="x", cwd=other))
        self.assertIsNone(out)
        self.assertEqual(self.events(), [])

    def test_no_config_is_silent(self):
        os.remove(os.path.join(self.data, "config.json"))
        out = self.run_hook("guard_edit.py", self.edit_payload(".env", tool="Write", content="x"))
        self.assertIsNone(out)

    def test_drafts_dir_allowed(self):
        self.manifest()
        d = os.path.join(self.data, "drafts", "objectives", "x", "behavior-sheet.md")
        out = self.run_hook("guard_edit.py", self.edit_payload(d, tool="Write", content="# sheet"))
        self.assertEqual(self.decision(out), "allow")
        out = self.run_hook("guard_edit.py", self.edit_payload(os.path.join(self.data, "drafts"), tool="Write",
                                                                content="x"))
        self.assertEqual(self.decision(out), "deny")

    def test_contract_edit_approval_single_use(self):
        self.manifest()
        rel = "backend/shared/objectives-frontend-common/src/main/java/com/zarthi/dto/api/RequestsModuleV1Api.java"
        payload = self.edit_payload(rel, old_string="{}", new_string="{ }")
        out = self.run_hook("guard_edit.py", payload)
        self.assertEqual(self.decision(out), "ask")
        h = zmlib.edit_action_hash(self.p(rel), "Edit", payload["tool_input"])
        self.assertIn(h, out["hookSpecificOutput"]["permissionDecisionReason"])
        self.grant("contract_edit", action_hash=h, endpoint=f"objectives/{self.slug}")
        self.assertEqual(self.decision(self.run_hook("guard_edit.py", payload)), "allow")
        self.assertEqual(self.decision(self.run_hook("guard_edit.py", payload)), "ask")
        other = self.edit_payload(rel, old_string="{}", new_string="{  }")
        self.grant("contract_edit", action_hash=h, endpoint=f"objectives/{self.slug}")
        self.assertEqual(self.decision(self.run_hook("guard_edit.py", other)), "ask")

    def test_crash_fails_open_with_ask(self):
        import io
        import contextlib
        import guardlib
        buf = io.StringIO()

        def boom(inp):
            raise RuntimeError("x")
        with contextlib.redirect_stdout(buf):
            guardlib.run_hook(boom, "ask", stream=io.StringIO("{}"))
        self.assertEqual(json.loads(buf.getvalue())["hookSpecificOutput"]["permissionDecision"], "ask")


if __name__ == "__main__":
    unittest.main()
