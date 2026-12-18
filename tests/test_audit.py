import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "scripts"))
import zmstub  # noqa: E402

audit_diff, inventory = zmstub.load("audit_diff", "inventory")
import zmlib as real_zmlib  # noqa: E402

SVC = "backend/services/demo/src/main/java/com/demo/service/DemoService.java"
CTRL = "backend/services/demo/src/main/java/com/demo/api/DemoV1ApiController.java"
DOC = "backend/services/demo/src/main/resources/graphql-documents/demo-new.graphql"

SERVICE_SRC = """package com.demo.service;

public class DemoService {
    public String list(Long id) {
        return "legacy" + id;
    }

    public String other(Long id) {
        return "other";
    }

    private String helper() {
        return "h";
    }
}
"""
CTRL_SRC = """package com.demo.api;

public class DemoV1ApiController implements DemoV1Api {
    @Override
    public ResponseEntity<String> listV001Post(Long id) {
        return ResponseEntity.ok(demoService.list(id));
    }
}
"""
MANIFEST = {
    "service": "demo", "endpoint": "POST /demo/list/v0.0.1",
    "controller": {"file": CTRL, "method": "listV001Post"},
    "allow_paths": [DOC],
    "service_classes": {SVC: {"allowed_methods": ["list"], "allow_new_methods": True}},
    "controller_switch": True,
}


@unittest.skipUnless(shutil.which("git"), "git required")
class AuditTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.repo = Path(self.tmp) / "app"
        for rel, src in ((SVC, SERVICE_SRC), (CTRL, CTRL_SRC), ("README.md", "x\n")):
            p = self.repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(src)
        zmstub.git(self.repo, "init", "-q")
        zmstub.git(self.repo, "add", "-A")
        zmstub.git(self.repo, "commit", "-q", "-m", "base")
        zmstub.git(self.repo, "update-ref", "refs/remotes/origin/production-baseline", "HEAD")
        self.manifest = json.loads(json.dumps(MANIFEST))
        self.manifest["base_sha"] = zmstub.git(self.repo, "rev-parse", "HEAD").strip()
        self.stub = zmstub.use(zmstub.make_stub(cfg={"app_repo": str(self.repo), "base_ref": "origin/production-baseline"},
                                                active=("demo", "post-demo-list-v0-0-1"),
                                                manifest=self.manifest), audit_diff)
        for name in ("local_test_pom_path", "local_test_pom_change", "local_test_source", "is_secret_path"):
            setattr(self.stub, name, getattr(real_zmlib, name))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def edit(self, rel, old, new):
        p = self.repo / rel
        p.write_text(p.read_text().replace(old, new))

    def run_main(self, argv=()):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = audit_diff.main(list(argv))
        return code, out.getvalue()

    def test_clean_tree(self):
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("0 changed, 0 violation", out)

    def test_allowed_changes_pass(self):
        self.edit(SVC, 'return "legacy" + id;', 'return graphql(id, "demo-new");')
        self.edit(SVC, "    private String helper()", "    private String graphql(Long id) {\n        return \"g\";\n    }\n\n    private String helper()")
        self.edit(CTRL, "demoService.list(id)", "demoGraphqlService.list(id)")
        (self.repo / DOC).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / DOC).write_text("query DemoNew { a }\n")
        code, out = self.run_main(["--json"])
        self.assertEqual(code, 0, out)
        rep = json.loads(out)
        self.assertEqual(rep["changed"], 3)
        self.assertEqual(self.stub.events[-1]["decision"], "allow")

    def test_violations(self):
        self.edit(SVC, 'return "other";', 'return "changed";')
        self.edit(CTRL, "return ResponseEntity.ok(demoService.list(id));",
                  "if (id == null) { throw new IllegalStateException(); }\n        return ResponseEntity.ok(demoGraphqlService.list(id));")
        self.edit("README.md", "x", "y")
        code, out = self.run_main(["--json"])
        self.assertEqual(code, 1)
        rep = {p["path"]: p for p in json.loads(out)["paths"]}
        self.assertIn("changed method not in allowed_methods: other(Long)", rep[SVC]["problems"])
        probs = rep[CTRL]["problems"]
        self.assertIn("added line contains 'if ('", probs)
        self.assertIn("added line contains 'throw new'", probs)
        self.assertEqual(rep["README.md"]["rule"], "outside endpoint manifest")
        self.assertEqual(self.stub.events[-1]["decision"], "deny")

    def test_local_only_pom_and_tests_do_not_mask_staged_or_other_pom_changes(self):
        pom = self.repo / "backend/services/demo/pom.xml"
        pom.write_text("<project><dependencies/></project>")
        zmstub.git(self.repo, "add", str(pom))
        zmstub.git(self.repo, "commit", "-qm", "pom baseline")
        self.manifest["base_sha"] = zmstub.git(self.repo, "rev-parse", "HEAD").strip()
        self.manifest.update(local_test_pom=True, local_test_sources=True)
        dependency = ("<dependency><groupId>org.springframework.boot</groupId>"
                      "<artifactId>spring-boot-starter-test</artifactId><scope>test</scope></dependency>")
        pom.write_text("<project><dependencies>" + dependency + "</dependencies></project>")
        tests = self.repo / "backend/services/demo/src/test/Test.java"
        tests.parent.mkdir(parents=True)
        tests.write_text("class Test {}")
        self.assertEqual(self.run_main()[0], 0)
        zmstub.git(self.repo, "add", str(tests))
        self.assertEqual(self.run_main()[0], 1)
        zmstub.git(self.repo, "reset", "HEAD", "--", str(tests))
        pom.write_text(pom.read_text().replace("test</scope>", "compile</scope>"))
        self.assertEqual(self.run_main()[0], 1)

    def test_committed_changes_and_removed_public_method(self):
        self.edit(SVC, '    public String other(Long id) {\n        return "other";\n    }\n', "")
        zmstub.git(self.repo, "commit", "-q", "-am", "remove other")
        code, out = self.run_main(["--json"])
        self.assertEqual(code, 1)
        p = json.loads(out)["paths"][0]
        self.assertEqual(p["state"], "committed")
        self.assertIn("public method removed or renamed: other(Long)", p["problems"])

    def test_explicit_endpoint_and_missing_base(self):
        code, _ = self.run_main(["--endpoint", "demo/post-demo-list-v0-0-1", "--base", "origin/nope"])
        self.assertEqual(code, 75)
        self.assertEqual(self.run_main(["--endpoint", "noslash"])[0], 2)

    def test_help(self):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            audit_diff.main(["--help"])
        self.assertEqual(cm.exception.code, 0)


class UnitChecksTest(unittest.TestCase):
    def test_method_check_new_method_policy(self):
        after = SERVICE_SRC.replace("    private String helper()", "    public String extra() { return \"e\"; }\n    private String helper()")
        self.assertEqual(audit_diff.method_check(SERVICE_SRC, after, {"allowed_methods": [], "allow_new_methods": True}), [])
        self.assertEqual(audit_diff.method_check(SERVICE_SRC, after, {"allowed_methods": []}),
                         ["new method not allowed: extra()"])

    def test_whitespace_only_change_is_not_a_change(self):
        after = SERVICE_SRC.replace('return "other";', 'return   "other" ;')
        self.assertEqual(audit_diff.method_check(SERVICE_SRC, after, {}), [])

    def test_controller_line_budget(self):
        after = CTRL_SRC.replace("return ResponseEntity.ok(demoService.list(id));",
                                 "\n".join(["int a%d = 0;" % i for i in range(6)]))
        self.assertIn("7 changed lines (max 5)", audit_diff.controller_check(CTRL_SRC, after))


if __name__ == "__main__":
    unittest.main()
