import contextlib
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent / "fixtures" / "scripts"))
import zmstub  # noqa: E402

(inventory,) = zmstub.load("inventory")
FIX = zmstub.FIXTURES / "inventory"


def build_repo(tmp):
    repo = Path(tmp) / "app"
    repo.mkdir()
    zmstub.copy_tree(FIX / "base", repo)
    zmstub.git(repo, "init", "-q")
    zmstub.git(repo, "add", "-A")
    zmstub.git(repo, "commit", "-q", "-m", "base")
    zmstub.git(repo, "update-ref", "refs/remotes/origin/production-baseline", "HEAD")
    zmstub.git(repo, "update-ref", "refs/remotes/origin/development", "HEAD")
    zmstub.copy_tree(FIX / "task", repo)
    zmstub.git(repo, "add", "-A")
    zmstub.git(repo, "commit", "-q", "-m", "task work")
    zmstub.git(repo, "update-ref", "refs/remotes/origin/modernization/task-1/demo--dev", "HEAD")
    zmstub.git(repo, "update-ref", "refs/remotes/origin/feature/other", "HEAD")
    return repo


def config(repo):
    return {
        "app_repo": str(repo), "base_ref": "origin/production-baseline",
        "scan_refs": ["origin/development", "origin/missing-ref"],
        "task_branch_globs": ["origin/modernization/task-*"],
        "in_scope_services": ["demo", "inplace", "excluded-svc"],
        "excluded_services": ["excluded-svc"],
        "services": {"demo": {"style": "parallel", "legacy_beans": ["demoService"]},
                     "inplace": {"style": "in-place"}},
    }


def run_main(argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
        code = inventory.main(argv)
    return code, out.getvalue()


@unittest.skipUnless(shutil.which("git"), "git required")
class InventoryRepoTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.repo = build_repo(cls.tmp)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.stub = zmstub.use(zmstub.make_stub(cfg=config(self.repo)), inventory)

    def rows(self, **kw):
        inv = inventory.build_inventory(config(self.repo), include_prs=False, **kw)
        return inv, {(r["service"], r["route"]): r for r in inv["rows"]}

    def test_base_classification_from_routing(self):
        inv, rows = self.rows(ref="origin/production-baseline")
        self.assertEqual(inv["services"], ["demo", "inplace"])
        # route from constant in the imported interface, not the same-named database interface
        self.assertIn(("demo", "POST /demo/list/v0.0.1"), rows)
        self.assertNotIn(("demo", "POST /database/demo/list/v0.0.1"), rows)
        ov = rows[("demo", "GET /demo/{id}/overview/v0.0.1")]
        self.assertEqual(ov["status"], "migrated")
        self.assertEqual(ov["method"], "overviewV001Get")
        ex = rows[("demo", "GET /demo/{id}/export/v0.0.1")]
        self.assertEqual(ex["status"], "proxied-elsewhere")
        self.assertIn("excel", ex["where"])
        mixed = rows[("demo", "POST /demo/mixed/v0.0.1")]
        self.assertEqual(mixed["status"], "legacy")
        self.assertIn("via demoService", mixed["where"])
        b = rows[("inplace", "GET /inplace/b/v0.0.1")]
        self.assertEqual(b["status"], "migrated")
        self.assertNotIn(("demo", "getRequest"), [(r["service"], r["method"]) for r in inv["rows"]])

    def test_in_progress_from_task_branch(self):
        inv, rows = self.rows()
        lst = rows[("demo", "POST /demo/list/v0.0.1")]
        self.assertEqual(lst["status"], "in-progress")
        self.assertIn("origin/modernization/task-1/demo--dev", lst["where"])
        a = rows[("inplace", "POST /inplace/a/v0.0.1")]
        self.assertEqual(a["status"], "in-progress")  # in-place rewrite detected via service body
        self.assertIn("ref missing, skipped: origin/missing-ref", inv["warnings"])
        self.assertNotIn("origin/feature/other", inv["refs_scanned"])
        self.assertEqual(inv["counts"]["demo"], {"in-progress": 1, "migrated": 1,
                                                 "proxied-elsewhere": 1, "legacy": 1})

    def test_legacy_without_task_refs(self):
        cfg = config(self.repo)
        cfg["task_branch_globs"] = []
        inv = inventory.build_inventory(cfg, include_prs=False)
        rows = {(r["service"], r["route"]): r for r in inv["rows"]}
        self.assertEqual(rows[("demo", "POST /demo/list/v0.0.1")]["status"], "legacy")
        self.assertEqual(rows[("inplace", "POST /inplace/a/v0.0.1")]["status"], "legacy")

    def test_main_json_and_text(self):
        with mock.patch.object(inventory, "open_pr_refs", return_value=[]):
            code, out = run_main(["--json"])
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual(len(data["rows"]), 6)
            code, out = run_main(["--service", "demo"])
        self.assertEqual(code, 0)
        self.assertIn("in-progress", out)
        self.assertNotIn("| migrated |", out)  # migrated rows hidden without --verbose
        self.assertLessEqual(len(out.splitlines()), 152)
        self.assertEqual(self.stub.events[-1]["tool"], "inventory")

    def test_missing_ref_exit_75(self):
        code, _ = run_main(["--ref", "origin/nope", "--no-prs"])
        self.assertEqual(code, 75)

    def test_pr_heads_labelled(self):
        git = inventory.Git(str(self.repo))
        fake = mock.Mock(returncode=0, stdout=json.dumps([
            {"headRefName": "modernization/task-1/demo--dev", "number": 7, "author": {"login": "dev"}},
            {"headRefName": "gone/branch", "number": 8, "author": {"login": "x"}}]))
        real_run = inventory.subprocess.run
        gh_calls = []

        def fake_run(argv, *a, **kw):
            if argv[0] == "gh":
                gh_calls.append(argv)
                return fake
            return real_run(argv, *a, **kw)

        with mock.patch.object(inventory.shutil, "which", return_value="/usr/bin/gh"), \
                mock.patch.object(inventory.subprocess, "run", side_effect=fake_run):
            refs = inventory.open_pr_refs(str(self.repo), git)
        self.assertEqual(refs, [("origin/modernization/task-1/demo--dev", "PR#7/dev")])
        self.assertEqual(gh_calls[0][:4], ["gh", "pr", "list", "--state"])

    def test_gh_failure_warns(self):
        bad = mock.Mock(returncode=1, stdout="", stderr="GraphQL: Could not resolve to a Repository\nmore")
        warnings = []
        with mock.patch.object(inventory.shutil, "which", return_value="/usr/bin/gh"), \
                mock.patch.object(inventory.subprocess, "run", return_value=bad):
            self.assertEqual(inventory.open_pr_refs(str(self.repo), None, warnings), [])
        self.assertEqual(warnings, ["open-PR scan skipped: gh: GraphQL: Could not resolve to a Repository"])

    def test_gh_missing_is_silent(self):
        with mock.patch.object(inventory.shutil, "which", return_value=None):
            self.assertEqual(inventory.open_pr_refs(str(self.repo), inventory.Git(str(self.repo))), [])


class JavaParsingTest(unittest.TestCase):
    def test_parse_api_interface_constants_and_literals(self):
        text = (FIX / "base/backend/shared/demo-frontend-common/src/main/java/com/demo/front/dto/api/DemoV1Api.java").read_text()
        routes = inventory.parse_api_interface(text)
        self.assertEqual(routes["listV001Post"], "POST /demo/list/v0.0.1")
        self.assertEqual(routes["overviewV001Get"], "GET /demo/{id}/overview/v0.0.1")
        self.assertEqual(len(routes), 4)

    def test_extract_methods_skips_comments_and_strings(self):
        src = '''class X {
            // public void fake() { }
            @Override
            public String a(@Valid Map<String, List<Long>> m, final int b) throws IOException {
                String s = "}{";
                return s;
            }
            private void b() { if (x) { y(); } }
        }'''
        ms = inventory.extract_methods(src)
        self.assertEqual([m["name"] for m in ms], ["a", "b"])
        self.assertEqual(ms[0]["key"], "a(Map<String,List<Long>>,int)")
        self.assertIn("@Override", ms[0]["annotations"])

    def test_mask_keeps_length(self):
        src = 'a = "x{";/* { */ b // {\n c'
        self.assertEqual(len(inventory.mask_java(src)), len(src))
        self.assertNotIn("{", inventory.mask_java(src))

    def test_help(self):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(SystemExit) as cm:
            inventory.main(["--help"])
        self.assertEqual(cm.exception.code, 0)


if __name__ == "__main__":
    unittest.main()


class ReplayModeTest(unittest.TestCase):
    """Pilot fix 9: --allow-in-progress turns in-progress rows into pickable legacy replays."""

    def test_allow_replays(self):
        inv = {"rows": [
            {"service": "objectives", "status": "in-progress", "where": "origin/development"},
            {"service": "objectives", "status": "legacy", "where": "requestModuleService.x"},
            {"service": "objectives", "status": "migrated", "where": "g.y"}],
            "counts": {}}
        out = inventory.allow_replays(inv)
        self.assertTrue(out["replay_mode"])
        self.assertEqual(out["rows"][0]["status"], "legacy")
        self.assertTrue(out["rows"][0]["replay"])
        self.assertIn("replay; migrated on: origin/development", out["rows"][0]["where"])
        self.assertNotIn("replay", out["rows"][1])
        self.assertEqual(out["counts"], {"objectives": {"legacy": 2, "migrated": 1}})


if __name__ == "__main__":
    unittest.main()
