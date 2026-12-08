import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard"))
from harness import GuardEnv, zmlib, SVC_CLASS, CONTROLLER  # noqa: E402

ALLOWED = ["meetingListing", "fetchMeetingListingPage"]


class MethodDiff(GuardEnv):
    def setUp(self):
        super().setUp()
        self.src = self.read(SVC_CLASS)

    def diff(self, after, allow_new=True):
        return zmlib.method_diff(self.src, after, ALLOWED, allow_new)

    def test_parse_skips_strings_and_comments(self):
        methods, _, _ = zmlib.java_methods(self.src)
        self.assertEqual(sorted(methods), ["fetchMeetingListingPage(MeetingListingRequest,int)",
                                           "meetingListing(MeetingListingRequest)",
                                           "usageList(String,List<String>)"])

    def test_changed_allowed_method(self):
        after = self.src.replace("return fetchMeetingListingPage(request, 0);", "return fetchMeetingListingPage(request, 1);")
        self.assertEqual(self.diff(after)[0], "allow")

    def test_changed_other_method(self):
        after = self.src.replace("return new UsageResponse();", "return null;")
        d, why = self.diff(after)
        self.assertEqual(d, "ask")
        self.assertIn("usageList", why)

    def test_comment_only_change_other_method(self):
        after = self.src.replace("/* comment with { brace */", "/* reworded */")
        self.assertEqual(self.diff(after)[0], "allow")

    def test_new_method(self):
        after = self.src.rstrip()[:-1] + "\n    private int helper(String s) { return 1; }\n}\n"
        self.assertEqual(self.diff(after)[0], "allow")
        self.assertEqual(self.diff(after, allow_new=False)[0], "ask")

    def test_removed_public_method(self):
        start = self.src.index("    public UsageResponse usageList")
        end = self.src.index("    }\n", start) + 6
        d, why = self.diff(self.src[:start] + self.src[end:])
        self.assertEqual(d, "ask")
        self.assertIn("removed or renamed public method usageList", why)

    def test_renamed_public_method(self):
        d, why = self.diff(self.src.replace("usageList(", "usageListV2("))
        self.assertEqual(d, "ask")

    def test_field_change_asks(self):
        after = self.src.replace("private final PostgraphileClientService postgraphileClientService;",
                                 "private final PostgraphileClientService postgraphileClientService;\n    private int x = 1;")
        self.assertEqual(self.diff(after)[0], "ask")

    def test_import_change_allowed(self):
        after = self.src.replace("import java.util.List;", "import java.util.List;\nimport java.util.Map;")
        self.assertEqual(self.diff(after)[0], "allow")

    def test_unparseable_asks(self):
        self.assertEqual(self.diff(self.src + "\n/* unterminated")[0], "ask")
        self.assertEqual(self.diff(self.src.replace("return null; }", "return null;"))[0], "ask")

    def test_apply_edit_replace_all_and_errors(self):
        t = "a b a"
        self.assertEqual(zmlib.apply_edit(t, "Edit", {"old_string": "a", "new_string": "c", "replace_all": True}), "c b c")
        with self.assertRaises(zmlib.EditApplyError):
            zmlib.apply_edit(t, "Edit", {"old_string": "a", "new_string": "c"})
        with self.assertRaises(zmlib.EditApplyError):
            zmlib.apply_edit(t, "Edit", {"old_string": "z", "new_string": "c"})
        self.assertEqual(zmlib.apply_edit(t, "MultiEdit", {"edits": [{"old_string": "b", "new_string": "x"},
                                                                      {"old_string": "x a", "new_string": "y"}]}), "a y")

    def test_hook_end_to_end(self):
        self.manifest()
        ok = self.edit_payload(SVC_CLASS, old_string="return fetchMeetingListingPage(request, 0);",
                               new_string="return fetchMeetingListingPage(request, 2);")
        self.assertEqual(self.decision(self.run_hook("guard_edit.py", ok)), "allow")
        bad = self.edit_payload(SVC_CLASS, old_string="return new UsageResponse();", new_string="return null;")
        out = self.run_hook("guard_edit.py", bad)
        self.assertEqual(self.decision(out), "ask")
        missing = self.edit_payload(SVC_CLASS, old_string="does not exist", new_string="x")
        self.assertEqual(self.decision(self.run_hook("guard_edit.py", missing)), "ask")


class ControllerCheck(GuardEnv):
    def setUp(self):
        super().setUp()
        self.src = self.read(CONTROLLER)

    def test_switch_allowed(self):
        after = self.src.replace("requestModuleService.meetingListing(body)", "requestModuleGraphqlService.meetingListing(body)")
        self.assertEqual(zmlib.controller_diff(self.src, after)[0], "allow")

    def test_forbidden_tokens(self):
        for added in ["if (body == null) return null;", "throw new IllegalStateException();",
                      "return ResponseEntity.status(500).build();", "try { x(); } catch (Exception e) {}"]:
            after = self.src.replace("        return ResponseEntity.ok(", f"        {added}\n        return ResponseEntity.ok(")
            d, why = zmlib.controller_diff(self.src, after)
            self.assertEqual(d, "ask", added)
            self.assertIn("controller rule", why)

    def test_signature_change(self):
        after = self.src.replace("(MeetingListingRequest body)", "(MeetingListingRequest body, String x)")
        self.assertIn("signature", zmlib.controller_diff(self.src, after)[1])
        after = self.src.replace("    @Override\n", "")
        self.assertEqual(zmlib.controller_diff(self.src, after)[0], "ask")

    def test_too_many_lines(self):
        after = self.src.replace("import org.springframework.http.ResponseEntity;",
                                 "import org.springframework.http.ResponseEntity;\n" + "\n".join(f"import a.B{i};" for i in range(6)))
        self.assertIn("changed lines", zmlib.controller_diff(self.src, after)[1])

    def test_hook(self):
        self.manifest()
        ok = self.edit_payload(CONTROLLER, old_string="requestModuleService.meetingListing(body)",
                               new_string="requestModuleGraphqlService.meetingListing(body)")
        self.assertEqual(self.decision(self.run_hook("guard_edit.py", ok)), "allow")
        self.manifest(controller_switch=False)
        self.assertEqual(self.decision(self.run_hook("guard_edit.py", ok)), "ask")


if __name__ == "__main__":
    unittest.main()
