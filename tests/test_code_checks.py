import contextlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "scripts"))
import zmstub  # noqa: E402

audit_diff, code_checks = zmstub.load("audit_diff", "code_checks")
import zmlib as real_zmlib  # noqa: E402

JAVA = "backend/services/demo/src/main/java/com/demo/"
DOCS = "backend/services/demo/src/main/resources/graphql-documents/"
SVC = JAVA + "service/DemoService.java"
SERVICE = 'package com.demo.service;\n\npublic class DemoService {\n%s\n}\n'


def rules(findings):
    return [(f["rule"], f["line"]) for f in findings]


class Unused(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def write(self, rel, text):
        p = Path(self.tmp) / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        return rel

    def unused(self, *new, manifest=None):
        return [(f["rule"], f["path"], f["level"]) for f in code_checks.unused_files(self.tmp, {p: None for p in new}, manifest)]

    def dto(self, name, body=""):
        return self.write(JAVA + "dto/graphql/x/%s.java" % name,
                          "package com.demo.dto.graphql.x;\npublic class %s { %s }\n" % (name, body))

    def test_document_used_unused_and_dead_constant(self):
        a, b, c = (self.write(DOCS + n + ".graphql", "query Q { a }\n") for n in ("used", "never", "dead-const"))
        self.write(SVC, SERVICE % ('  private static final String DOC = "used";\n'
                                   '  private static final String DEAD = "dead-const";\n'
                                   '  // run("never")\n  void m() { run(DOC); }'))
        self.assertEqual(self.unused(a, b, c), [("unused-document", c, "error"), ("unused-document", b, "error")])

    def test_dto_chain_with_no_live_caller_is_unused(self):
        new = [self.dto("OldResponse", "OldPayload p;"), self.dto("OldPayload"),
               self.dto("LiveResponse", "LivePayload p;"), self.dto("LivePayload")]
        self.write(SVC, SERVICE % "  LiveResponse m() { return null; } // OldResponse")
        self.assertEqual(sorted(p.rsplit("/", 1)[1] for _, p, _ in self.unused(*new)),
                         ["OldPayload.java", "OldResponse.java"])

    def test_dto_mutual_references_and_import_only_are_unused(self):
        new = [self.dto("A", "B b;"), self.dto("B", "A a;")]
        self.write(SVC, "import com.demo.dto.graphql.x.A;\n" + SERVICE % '  String s = "A";')
        self.assertEqual(len(self.unused(*new)), 2)

    def test_use_only_in_tests_is_unused(self):
        new = self.dto("OnlyTested")
        self.write("backend/services/demo/src/test/java/T.java", "class T { OnlyTested t; }")
        self.assertEqual(len(self.unused(new)), 1)

    def test_files_unused_before_the_change_are_not_reported(self):
        self.dto("Existing", "NewPart p;")
        self.write(DOCS + "stale.graphql", "query Q { a }")
        self.assertEqual(self.unused(self.dto("NewPart")), [("unused-dto", JAVA + "dto/graphql/x/NewPart.java", "error")])

    def test_old_files_orphaned_by_the_change(self):
        resp, payload, shared = self.dto("OldResponse", "OldPayload p;"), self.dto("OldPayload"), self.dto("Shared")
        doc = self.write(DOCS + "old-call.graphql", "mutation M { a }")
        self.write(JAVA + "service/Other.java", "class Other { Shared s; }")
        self.write(SVC, SERVICE % "  void m() { }")
        before = SERVICE % '  void m() { OldResponse r = run("old-call"); Shared s; }'
        found = code_checks.unused_files(self.tmp, {SVC: before})
        self.assertEqual([f["path"] for f in found], [resp.replace("OldResponse", "OldPayload"), resp, doc])
        self.assertIn("removed its last live caller", found[0]["message"])
        for p in (resp, payload, doc):
            os.remove(os.path.join(self.tmp, p))
        self.assertEqual(code_checks.unused_files(self.tmp, {SVC: before, resp: "class OldResponse { OldPayload p; }",
                                                             payload: "class OldPayload {}", doc: "mutation M { a }"}), [])
        self.assertTrue(os.path.exists(os.path.join(self.tmp, shared)))

    def test_other_java_and_test_documents_are_ignored(self):
        self.assertEqual(self.unused(self.write(JAVA + "service/Helper.java", "class Helper {}"),
                                     self.write("backend/services/demo/src/test/resources/x.graphql", "query Q { a }")), [])

    def test_approved_deviation_keeps_exact_path_only(self):
        a, b = self.dto("Kept"), self.dto("KeptToo")
        dev = {"status": "approved", "summary": "unused file approved: %s. Needed by the next PR" % a}
        self.assertEqual([p for _, p, _ in self.unused(a, b, manifest={"deviations": [dev]})], [b])
        self.assertEqual(len(self.unused(a, manifest={"deviations": [dict(dev, status="proposed")]})), 1)


class Warnings(unittest.TestCase):
    def java(self, body, added=None):
        text = SERVICE % body
        return code_checks.java_findings(SVC, text, set(range(1, 99)) if added is None else added)

    def test_get_without_presence_check(self):
        self.assertEqual(rules(self.java("  public void m(Req r) {\n    use(r.getDescription().get());\n  }")),
                         [("unguarded-get", 5)])
        self.assertEqual(rules(self.java("  public X m() { return l.stream().filter(x -> x.a()).findFirst().get(); }")),
                         [("unguarded-get", 4)])

    def test_guarded_get_passes_in_same_method_only(self):
        guarded = "  public void m(Req r) {\n    if (r.getDescription()\n        .isPresent()) use(r.getDescription().get());\n  }"
        self.assertEqual(self.java(guarded), [])
        self.assertEqual(self.java("  public void m(Optional<X> o) { if (o.isEmpty()) return; use(o.get()); }"), [])
        self.assertEqual(rules(self.java(guarded + "\n  public void n(Req r) {\n    use(r.getDescription().get());\n  }")),
                         [("unguarded-get", 9)])
        self.assertEqual(len(self.java("  public void m() { if (other.x.isPresent()) use(x.get()); }")), 1)

    def test_non_optional_get_is_ignored(self):
        self.assertEqual(self.java("  private final Supplier<X> s = null;\n  private AtomicLong n;\n"
                                   "  public void m(Map<String, X> map) { s.get(); n.get(); map.get(k); }\n"
                                   '  public String t() { return "o.get()"; } // o.get()'), [])

    def test_business_exception_without_code(self):
        found = self.java('  public void m() {\n    throw new BusinessException(\n        "a, b" + f(1, 2));\n  }')
        self.assertEqual(rules(found), [("no-error-code", 5)])
        self.assertEqual(self.java('  public void m() { throw new BusinessException("a", CODE, HttpStatus.BAD_REQUEST); }'), [])

    def test_universal_view_in_java_and_documents(self):
        self.assertEqual(rules(self.java("  public void m() { r.getAllUsersUniversals(); }")), [("universal-view", 4)])
        doc = "# allUsersUniversals\nquery Q {\n  allUsersUniversals { nodes { id } }\n  allUsers { nodes { id } }\n}\n"
        self.assertEqual(rules(code_checks.document_findings(DOCS + "q.graphql", doc, {1, 2, 3, 4, 5})),
                         [("universal-view", 3)])

    def test_only_added_lines_count(self):
        body = '  public void m(Req r) {\n    use(r.getA().get());\n    throw new BusinessException("x");\n  }'
        self.assertEqual(self.java(body, added={1, 2}), [])
        self.assertEqual(rules(self.java(body, added={6})), [("no-error-code", 6)])

    def test_added_lines_from_diff(self):
        self.assertEqual(code_checks.added_lines("@@ -1 +1,2 @@\n+a\n+b\n@@ -9,2 +10,0 @@\n-x\n@@ -20 +19 @@ m()\n+c\n"),
                         {1, 2, 19})


@unittest.skipUnless(shutil.which("git"), "git required")
class AuditIntegration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = Path(self.tmp)
        self.put(SVC, SERVICE % '  public void m(Req r) {\n    use(r.getOld().get());\n  }')
        for args in (("init", "-q"), ("add", "-A"), ("commit", "-q", "-m", "base")):
            zmstub.git(self.repo, *args)
        self.doc = DOCS + "demo-new.graphql"
        self.manifest = {"allow_paths": [self.doc], "base_sha": zmstub.git(self.repo, "rev-parse", "HEAD").strip(),
                         "service_classes": {SVC: {"allowed_methods": ["m"]}}}
        self.stub = zmstub.use(zmstub.make_stub(cfg={"app_repo": str(self.repo)}, active=("demo", "x"),
                                                manifest=self.manifest), audit_diff)
        for name in ("local_test_pom_path", "local_test_source"):
            setattr(self.stub, name, getattr(real_zmlib, name))

    def put(self, rel, text):
        (self.repo / rel).parent.mkdir(parents=True, exist_ok=True)
        (self.repo / rel).write_text(text)

    def run_main(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            return audit_diff.main(list(argv)), out.getvalue()

    def test_unused_document_fails_until_wired_in(self):
        self.put(self.doc, "query DemoNew { a }\n")
        code, out = self.run_main()
        self.assertEqual(code, 1)
        self.assertIn("VIOLATION " + self.doc + ":1 (unused-document)", out)
        self.assertIn("1 changed, 1 violation(s), 0 warning(s)", out)
        self.put(SVC, SERVICE % '  public void m(Req r) {\n    use(r.getOld().get());\n    run("demo-new");\n  }')
        self.assertEqual(self.run_main()[0], 0)

    def test_warnings_are_listed_but_do_not_fail_and_old_lines_are_ignored(self):
        self.put(SVC, SERVICE % '  public void m(Req r) {\n    use(r.getOld().get());\n    use(r.getNew().get());\n  }')
        code, out = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("warning   %s:6 (unguarded-get) r.getNew().get()" % SVC, out)
        self.assertIn("1 warning(s)", out)
        self.assertIn("warnings=1", self.stub.events[-1]["detail"])
        self.assertEqual(json.loads(self.run_main("--json")[1])["warnings"], 1)

    def test_committed_and_deleted_files(self):
        self.put(self.doc, "query DemoNew { a }\n")
        zmstub.git(self.repo, "add", "-A")
        zmstub.git(self.repo, "commit", "-q", "-m", "doc")
        self.assertEqual(self.run_main()[0], 1)
        os.remove(self.repo / self.doc)
        self.assertEqual(json.loads(self.run_main("--json")[1])["code_findings"], [])


class ExampleConfig(unittest.TestCase):
    def test_in_scope_services_are_configured(self):
        cfg = json.loads((zmstub.SCRIPTS.parent / "config.example.json").read_text())
        self.assertEqual(set(cfg["in_scope_services"]), set(cfg["services"]))
        for svc in ("orders", "cds"):
            self.assertEqual(cfg["services"][svc], {"style": "in-place", "app_id_property": svc + ".app.id",
                                                    "dto_graphql_dir": "dto/graphql"})


if __name__ == "__main__":
    unittest.main()
