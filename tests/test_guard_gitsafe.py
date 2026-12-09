import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard"))
from harness import GuardEnv, zmlib, PLUGIN, DOCS, git_env  # noqa: E402

GS = os.path.join(PLUGIN, "scripts", "git_safe.sh")
RT = os.path.join(PLUGIN, "scripts", "run_tests.sh")


class GitSafe(GuardEnv):
    with_git = True

    def sh(self, script, *args, extra=None):
        env = git_env(self.home)
        env.update({k: os.environ[k] for k in ("CLAUDE_PLUGIN_DATA", "CLAUDE_PLUGIN_ROOT")})
        env.update(extra or {})
        return subprocess.run([script, *args], capture_output=True, text=True, env=env, timeout=60)

    def msg(self, text):
        p = os.path.join(self.tmp, "msg.txt")
        with open(p, "w") as f:
            f.write(text)
        return p

    def test_executable(self):
        self.assertTrue(os.access(GS, os.X_OK) and os.access(RT, os.X_OK))

    def test_branch_check(self):
        r = self.sh(GS, "branch-check")
        self.assertEqual(r.returncode, 1)
        self.git("checkout", "-q", "-b", "modernization/task-245/usage--rehan")
        r = self.sh(GS, "branch-check")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.git("checkout", "-q", "-b", "feature/x")
        self.assertEqual(self.sh(GS, "branch-check").returncode, 1)

    def test_commit_rules(self):
        self.manifest()
        self.git("checkout", "-q", "-b", "modernization/task-245/usage--rehan")
        doc = f"{DOCS}/single-doc.graphql"
        with open(self.p(doc), "a") as f:
            f.write("# change\n")
        with open(self.p("backend/services/objectives/pom.xml"), "a") as f:
            f.write("<!-- x -->\n")
        r = self.sh(GS, "commit", "--message-file", self.msg("Fix doc\n\nCo-Authored-By: someone\n"), "--", doc)
        self.assertEqual(r.returncode, 1)
        self.assertIn("attribution", r.stderr)
        r = self.sh(GS, "commit", "--message-file", self.msg("Fix doc\n"), "--", "backend/services/objectives/pom.xml")
        self.assertEqual(r.returncode, 1)
        self.assertIn("not in manifest allowlist", r.stderr)
        r = self.sh(GS, "commit", "--message-file", self.msg("Fix doc\n"), "--", "backend")
        self.assertEqual(r.returncode, 1)
        r = self.sh(GS, "commit", "--message-file", self.msg("Fix doc\n"), "--", doc)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("committed", r.stdout)
        self.assertEqual(self.git("log", "-1", "--format=%s").strip(), "Fix doc")
        self.assertIn("pom.xml", self.git("status", "--porcelain"))

    def test_push_needs_approval(self):
        self.manifest()
        self.git("checkout", "-q", "-b", "modernization/task-245/usage--rehan")
        r = self.sh(GS, "push")
        self.assertEqual(r.returncode, 77)

    def test_push_refuses_outdated_task_parent(self):
        self.manifest()
        parent = "modernization/task-245/usage"
        branch = parent + "--rehan"
        self.git("checkout", "-qb", parent)
        self.git("checkout", "-qb", branch)
        remote = os.path.join(self.tmp, "remote.git")
        self.git("init", "--bare", remote)
        self.git("remote", "add", "origin", remote)
        self.git("push", "origin", parent)
        self.assertEqual(self.sh(GS, "pr-base-check").returncode, 0)
        self.git("checkout", "-q", parent)
        self.git("commit", "--allow-empty", "-qm", "parent moved")
        self.git("push", "origin", parent)
        self.git("checkout", "-q", branch)
        self.grant("push")
        run = self.sh(GS, "push")
        self.assertEqual(run.returncode, 1, run.stderr)
        self.assertIn("current origin/", run.stderr)
        self.assertIsNotNone(zmlib.find_approval("push", cfg=self.cfg))

    def fake_mvn(self, body):
        p = os.path.join(self.tmp, "fake-mvn")
        with open(p, "w") as f:
            f.write("#!/bin/sh\n" + body)
        os.chmod(p, 0o755)
        return p

    def test_run_tests(self):
        ok = self.fake_mvn('echo "args: $*"; echo "url=$POSTGRAPHILE_API_URL"\n'
                           'echo "[INFO] Tests run: 3, Failures: 0, Errors: 0, Skipped: 0"; exit 0\n')
        r = self.sh(RT, "objectives", "-Dtest=FooTest", extra={"ZMIG_MVN": ok})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Tests run: 3", r.stdout)
        miss = self.fake_mvn('echo "[ERROR] Cannot access central in offline mode"; exit 1\n')
        r = self.sh(RT, "objectives", extra={"ZMIG_MVN": miss})
        self.assertEqual(r.returncode, 76)
        self.assertIn("--online", r.stdout)
        self.manifest()
        r = self.sh(RT, "objectives", "--online", extra={"ZMIG_MVN": ok})
        self.assertEqual(r.returncode, 77)
        self.assertEqual(self.sh(RT, "no-such-svc", extra={"ZMIG_MVN": ok}).returncode, 2)


if __name__ == "__main__":
    unittest.main()
