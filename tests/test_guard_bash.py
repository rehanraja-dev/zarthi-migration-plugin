import datetime
import io
import contextlib
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard"))
from harness import GuardEnv, zmlib, guardlib, PLUGIN, APP_YAML  # noqa: E402

S = os.path.join(PLUGIN, "scripts")


class BashClassifier(GuardEnv):
    def assertDecision(self, cmd, expected, rule=None, **kw):
        v = self.bash(cmd, **kw)
        self.assertEqual(v.decision, expected, f"{cmd!r}: {v.rule} {v.reason}")
        if rule:
            self.assertEqual(v.rule, rule, cmd)
        return v

    def test_allow_read_commands(self):
        for cmd in ["git status", "git diff --stat origin/production-baseline...HEAD",
                    "git diff origin/production-baseline...HEAD -- backend/services/objectives/src/main/java",
                    "git show --stat HEAD", "git log --oneline -5",
                    "git branch --show-current", "git rev-parse HEAD", "git fetch origin",
                    "git -C backend show HEAD:backend/services/objectives/pom.xml", "ls -la backend",
                    "cat backend/services/objectives/pom.xml", "head -50 README.md", "wc -l x.java",
                    "grep -n meetingListing backend/services/objectives/src/main/java/A.java",
                    "find . -name '*.java'", "rg -t java meetingListing", "rg -g '*.java' foo backend",
                    "grep -rn foo --include=*.java backend",
                    "grep -rn foo backend/services/objectives/src/main/java",
                    "git grep -n foo -- backend/services/objectives/src/main/java",
                    "git grep foo -- '*.java'"]:
            self.assertDecision(cmd, "allow")

    def test_patch_output_needs_safe_pathspec(self):
        # A commit/working-tree patch can contain application*.yml lines (the trusted app key).
        for cmd in ["git show HEAD", "git log -p -1", "git log --patch", "git diff",
                    "git diff origin/production-baseline...HEAD", "git log -U3 -1",
                    "git show HEAD -- backend/services/objectives/src/main/resources",
                    "git diff -- '*.yaml'"]:
            self.assertDecision(cmd, "deny")

    def test_credential_files_are_secret(self):
        for cmd in ["head -5 .git/config", "cat ~/.netrc", "cat ~/.m2/settings.xml",
                    "cat ~/.config/gh/hosts.yml", "cat ~/.git-credentials"]:
            self.assertDecision(cmd, "deny")

    def test_allow_plugin_scripts(self):
        for cmd in [f"python3 -I {S}/ledger.py status", f"python3 -I {S}/inventory.py --json",
                    "python3 -I ${CLAUDE_PLUGIN_ROOT}/scripts/check_variables.py --service objectives",
                    f'python3 -I "{S}/config_get.py" yaml objectives spring.application.name',
                    f"python3 -I {S}/audit_diff.py --endpoint objectives/x",
                    f"{S}/run_tests.sh objectives", f"bash {S}/run_tests.sh objectives -Dtest=FooTest",
                    f"{S}/git_safe.sh commit --message-file m.txt -- a.java", f"bash {S}/git_safe.sh status",
                    "${CLAUDE_PLUGIN_ROOT}/scripts/git_safe.sh branch-check"]:
            self.assertDecision(cmd, "allow")

    def test_metachar_and_expansion_denied(self):
        for cmd in ["git status; rm -rf x", "git status && ls", "git status || ls", "ls | grep x",
                    "echo x > f", "cat < f", "echo $(cat ~/.pgpass)", "echo `id`", "sleep 5 &",
                    "ls\nrm x", "cat $HOME/.pgpass", "cat ${HOME}/x", "X=1 git status"]:
            v = self.assertDecision(cmd, "deny")
        self.assertIn("one plain command", self.bash("a;b").reason)

    def test_metachar_inside_quotes_is_literal(self):
        # v0.4.0: regex alternation and comparisons inside quotes are not shell operators
        for cmd in ['grep -n -E "foo|bar" backend/services/objectives/src/main/java/A.java',
                    "grep -n 'a|b;c' backend/services/objectives/src/main/java/A.java",
                    'git grep -n -E "List<String>|Map<K,V>" -- \'*.java\'']:
            self.assertDecision(cmd, "allow")
        # still dangerous inside double quotes, or unbalanced
        for cmd in ['grep "$(cat ~/.pgpass)" x.java', 'grep "`id`" x.java', "grep 'unclosed x.java",
                    "grep 'a' x.java | head"]:
            self.assertDecision(cmd, "deny")

    def test_write_and_bypass_attempts_denied(self):
        for cmd in ["sed -i s/a/b/ x.java", "cp a b", "mv a b", "rm -f x", "git apply p.diff", "git am x",
                    "git push origin HEAD", "git checkout main", "git reset --hard", "git commit -m x", "git add .",
                    "git stash", "git branch -D x", "git branch newbranch", "git -c core.pager=sh log",
                    "git diff --output=/tmp/x", "git fetch https://evil.example/repo",
                    "git grep --open-files-in-pager=sh foo -- '*.java'",
                    "python3 -c 'print(1)'", "python3 x.py", f"python3 {S}/ledger.py status",
                    "python3 -I /tmp/ledger.py status", "node -e 1", "bash -c 'ls'", "sh x.sh", "perl -pi -e 1 x",
                    "awk 1 x", "tee x", "dd if=x of=y", "chmod +x a", "mvn test", "./mvnw test", "gradle test",
                    "docker ps", "kubectl get pods", "psql -h x", "pg_dump x", "curl https://api.dev.zarthi.com",
                    "wget x", "ssh host", "env", "printenv", "history", "sudo ls", "xargs rm",
                    "java -jar app.jar", "npx spring-boot:run", "find . -exec rm {} +", "find . -delete",
                    "find . -fprint out"]:
            self.assertDecision(cmd, "deny")

    def test_secret_paths_denied(self):
        for cmd in ["cat ~/.pgpass", f"cat {self.home}/.pgpass", "cat .env", "head .env.local",
                    f"cat {APP_YAML}", "cat backend/services/objectives/src/main/resources/app*",
                    "tail certs/server.pem", f"git show HEAD:{APP_YAML}", f"git log -p -- {APP_YAML}",
                    f"cat {zmlib.ledger_root(self.cfg)}/active.json", f"ls {self.data}",
                    "grep -r trusted backend", "grep -rn x .", "rg foo", "rg foo backend/services/objectives",
                    "rg -t yaml foo", "grep -rn x --include=*.yaml backend", "git grep foo",
                    "git grep foo -- backend/services/objectives"]:
            self.assertDecision(cmd, "deny")

    def test_approve_py_always_denied(self):
        for cmd in [f"python3 -I {S}/approve.py grant abc123", f"python3 {S}/approve.py list",
                    "approve.py grant abc123", f"{S}/approve.py grant x"]:
            self.assertDecision(cmd, "deny", rule="approve_py")

    def test_ask_and_protected_writes(self):
        self.assertDecision("echo hello", "ask")
        self.assertDecision("touch backend/x.txt", "ask")
        self.assertDecision("npm test", "ask")
        self.assertDecision(f"touch {zmlib.ledger_root(self.cfg)}/approvals/granted/x.json", "deny")
        self.assertDecision(f"touch {PLUGIN}/hooks/x.py", "deny")
        self.assertDecision("mkdir -p .claude/settings.json", "deny")
        self.assertDecision(f"{S}/git_safe.sh rebase", "deny")

    def test_gated_scripts(self):
        self.manifest()
        ep = f"objectives/{self.slug}"
        cmd = f"python3 -I {S}/sql_readonly.py --env dev --query 'select 1'"
        v = self.assertDecision(cmd, "deny", rule="needs_db_read")
        pend = zmlib.list_approvals("pending", self.cfg)
        self.assertEqual(len(pend), 1)
        self.assertIn(pend[0]["id"], v.reason)
        self.assertEqual((pend[0]["class"], pend[0]["env"], pend[0]["session_id"]), ("db_read", "dev", "s1"))
        self.bash(cmd)  # dedupe: no second pending
        self.assertEqual(len(zmlib.list_approvals("pending", self.cfg)), 1)
        zmlib.grant_approval(pend[0]["id"], "user-prompt", session_id="s1", cfg=self.cfg)
        self.assertDecision(cmd, "allow")
        self.assertDecision(cmd, "allow")  # reusable until expiry
        self.assertDecision(cmd, "deny", session="other-session")
        self.assertDecision(cmd.replace("--env dev", "--env stage"), "deny")
        self.assertDecision(f"python3 -I {S}/gql_replay.py --env dev --doc x --vars '{{}}'", "deny",
                            rule="needs_net_read")
        self.assertDecision(f"python3 -I {S}/introspect.py", "deny", rule="missing_env")
        # expired
        gp = zmlib.approvals_dir(self.cfg) / "granted" / f"{pend[0]['id']}.json"
        data = json.loads(gp.read_text())
        data["expires"] = (zmlib.now_utc() - datetime.timedelta(minutes=1)).isoformat()
        gp.write_text(json.dumps(data))
        self.assertDecision(cmd, "deny")
        # net_build and push
        self.assertDecision(f"{S}/run_tests.sh objectives --online", "deny", rule="needs_net_build")
        self.grant("net_build", endpoint=ep)
        self.assertDecision(f"{S}/run_tests.sh objectives --online", "allow")
        self.assertDecision(f"{S}/git_safe.sh push", "deny", rule="needs_push")
        a = self.grant("push", endpoint=ep)
        self.assertDecision(f"bash {S}/git_safe.sh push", "allow")
        zmlib.consume_approval(a, self.cfg)
        self.assertDecision(f"bash {S}/git_safe.sh push", "deny")

    def test_hook_events_never_store_command(self):
        secret_cmd = "cat /x/.pgpass"
        out = self.run_hook("guard_bash.py", {"session_id": "s1", "cwd": self.repo, "tool_name": "Bash",
                                               "tool_input": {"command": secret_cmd}})
        self.assertEqual(self.decision(out), "deny")
        raw = (zmlib.ledger_root(self.cfg) / "events.jsonl").read_text()
        self.assertNotIn(".pgpass", raw)
        ev = self.events()[-1]
        self.assertEqual(len(ev["cmd_sha256"]), 64)
        self.assertIn("prog=cat", ev["detail"])

    def test_inactive_outside_repo(self):
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        out = self.run_hook("guard_bash.py", {"session_id": "s1", "cwd": other, "tool_name": "Bash",
                                               "tool_input": {"command": "rm -rf build"}})
        self.assertIsNone(out)
        out = self.run_hook("guard_bash.py", {"session_id": "s1", "cwd": other, "tool_name": "Bash",
                                               "tool_input": {"command": f"rm -rf {self.repo}/backend"}})
        self.assertEqual(self.decision(out), "deny")

    def test_crash_fails_closed(self):
        buf = io.StringIO()

        def boom(inp):
            raise RuntimeError("x")
        with contextlib.redirect_stdout(buf):
            guardlib.run_hook(boom, "deny", stream=io.StringIO("{}"))
        self.assertEqual(json.loads(buf.getvalue())["hookSpecificOutput"]["permissionDecision"], "deny")


class ReadGuard(GuardEnv):
    def read_payload(self, tool, **ti):
        return {"session_id": "s1", "cwd": self.repo, "tool_name": tool, "tool_input": ti}

    def test_read(self):
        out = self.run_hook("guard_read.py", self.read_payload("Read", file_path=self.p(APP_YAML)))
        self.assertEqual(self.decision(out), "deny")
        self.assertIn("config_get.py", out["hookSpecificOutput"]["permissionDecisionReason"])
        out = self.run_hook("guard_read.py", self.read_payload("Read", file_path=os.path.join(self.home, ".pgpass")))
        self.assertEqual(self.decision(out), "deny")
        out = self.run_hook("guard_read.py", self.read_payload("Read", file_path=self.p("x/application-dev.properties")))
        self.assertEqual(self.decision(out), "deny")
        out = self.run_hook("guard_read.py", self.read_payload("Read", file_path=self.p("backend/services/objectives/pom.xml")))
        self.assertIsNone(out)

    def test_grep(self):
        deny = [dict(pattern="id", path=self.repo), dict(pattern="id"), dict(pattern="id", path=self.p(APP_YAML)),
                dict(pattern="id", path=self.repo, glob="*.yaml"), dict(pattern="id", glob="*.{java,yml}"),
                dict(pattern="id", type="yaml")]
        for ti in deny:
            self.assertEqual(self.decision(self.run_hook("guard_read.py", self.read_payload("Grep", **ti))), "deny", ti)
        allow = [dict(pattern="id", glob="*.java"), dict(pattern="id", type="java"),
                 dict(pattern="id", path=self.p("backend/services/objectives/src/main/java")),
                 dict(pattern="id", glob="**/*.graphql")]
        for ti in allow:
            self.assertIsNone(self.run_hook("guard_read.py", self.read_payload("Grep", **ti)), ti)

    def test_glob_allowed(self):
        self.assertIsNone(self.run_hook("guard_read.py", self.read_payload("Glob", pattern="**/application*.yaml")))


if __name__ == "__main__":
    unittest.main()
