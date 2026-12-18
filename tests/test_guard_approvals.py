import datetime
import json
import os
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "guard"))
from harness import GuardEnv, zmlib, PLUGIN, SVC_CLASS  # noqa: E402

sys.path.insert(0, os.path.join(PLUGIN, "hooks"))
import approve_prompt  # noqa: E402


class PromptRegex(unittest.TestCase):
    def test_matches(self):
        for p in ["approve abc123", "  /approve ABC123 ", "/zarthi-migration:approve abcdef012345", "deny 0a1b2c",
                  "DENY 0a1b2c\n"]:
            self.assertIsNotNone(approve_prompt.PROMPT_RE.match(p), p)

    def test_non_matches(self):
        for p in ["please approve abc123", "approve abc12", "approve abc123 now", "approve xyz123",
                  "approve abc1234567890", "approve: abc123", "I approve abc123", "approve\nabc123 rm"]:
            self.assertIsNone(approve_prompt.PROMPT_RE.match(p), p)


class Approvals(GuardEnv):
    def prompt(self, text, session="s9", cwd=None):
        return self.run_hook("approve_prompt.py", {"session_id": session, "cwd": cwd or self.repo,
                                                    "hook_event_name": "UserPromptSubmit", "prompt": text})

    def test_grant_via_prompt(self):
        self.manifest()
        pend = zmlib.create_pending("db_read", env="dev", cfg=self.cfg)
        out = self.prompt(f"approve {pend['id']}")
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertIn(f"approval {pend['id']} (db_read) granted until", ctx)
        g = json.loads((zmlib.approvals_dir(self.cfg) / "granted" / f"{pend['id']}.json").read_text())
        self.assertEqual(g["granted_by"], "user-prompt")
        self.assertIsNone(g["uses_left"])
        self.assertEqual(g["session_id"], "s9")  # bound to the granting session
        exp = zmlib.parse_iso(g["expires"]) - zmlib.parse_iso(g["granted"])
        self.assertEqual(exp, datetime.timedelta(minutes=60))
        self.assertFalse((zmlib.approvals_dir(self.cfg) / "pending" / f"{pend['id']}.json").exists())
        self.assertEqual(self.events()[-1]["actor"], "user")

    def test_multiple_explicit_commands_with_inline_code(self):
        self.manifest()
        db = zmlib.create_pending("db_read", env="dev", cfg=self.cfg)
        net = zmlib.create_pending("net_read", env="dev", cfg=self.cfg)
        out = self.prompt(f"`approve {db['id']}`\n\n`deny {net['id']}`")
        self.assertIn(f"approval {db['id']}", out["hookSpecificOutput"]["additionalContext"])
        self.assertIn(f"approval {net['id']}", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(zmlib.require_approval("db_read", env="dev", session_id="s9", cfg=self.cfg)["id"], db["id"])
        self.assertEqual([entry["id"] for entry in zmlib.list_approvals("denied", self.cfg)], [net["id"]])

    def test_mixed_prose_or_conflicting_commands_make_no_changes(self):
        self.manifest()
        pend = zmlib.create_pending("db_read", env="dev", cfg=self.cfg)
        for message in (f"approve {pend['id']}\nCan you continue?", f"approve {pend['id']}\ndeny {pend['id']}",
                        f"```\napprove {pend['id']}\n```"):
            self.assertIsNone(self.prompt(message))
        self.assertEqual(zmlib.list_approvals("granted", self.cfg), [])
        self.assertEqual([entry["id"] for entry in zmlib.list_approvals("pending", self.cfg)], [pend["id"]])

    def test_plan_approval_accepts_several_ids_on_one_line(self):
        self.manifest()
        first = zmlib.create_pending("db_read", env="dev", cfg=self.cfg)
        second = zmlib.create_pending("endpoint_write", env="local", action_hash="abc", cfg=self.cfg)
        self.prompt(f"Approval {first['id']}, {second['id']}")
        self.assertTrue(zmlib.find_approval("db_read", env="dev", cfg=self.cfg))
        self.assertTrue(zmlib.find_approval("endpoint_write", env="local", action_hash="abc", cfg=self.cfg))
        self.assertFalse(zmlib.find_approval("endpoint_write", env="local", action_hash="def", cfg=self.cfg))

    def test_single_use_class_and_consumption(self):
        self.manifest()
        pend = zmlib.create_pending("push", cfg=self.cfg)
        self.prompt(f"approve {pend['id']}")
        a = zmlib.require_approval("push", consume=True, cfg=self.cfg)
        self.assertEqual(a["uses_left"], 0)
        with self.assertRaises(zmlib.ApprovalMissing):
            zmlib.require_approval("push", consume=True, cfg=self.cfg)
        self.assertTrue((zmlib.approvals_dir(self.cfg) / "used" / f"{pend['id']}.json").exists())

    def test_expiry_and_matching(self):
        self.manifest()
        a = self.grant("net_read", env="dev", endpoint=f"objectives/{self.slug}")
        self.assertEqual(zmlib.require_approval("net_read", env="dev", cfg=self.cfg)["id"], a["id"])
        for kw in ({"env": "stage"}, {"env": None}, {"env": "dev", "endpoint": "objectives/other"}):
            with self.assertRaises(zmlib.ApprovalMissing):
                zmlib.require_approval("net_read", cfg=self.cfg, **kw)
        gp = zmlib.approvals_dir(self.cfg) / "granted" / f"{a['id']}.json"
        d = json.loads(gp.read_text())
        d["expires"] = (zmlib.now_utc() - datetime.timedelta(seconds=1)).isoformat()
        gp.write_text(json.dumps(d))
        with self.assertRaises(zmlib.ApprovalMissing):
            zmlib.require_approval("net_read", env="dev", cfg=self.cfg)

    def test_deny_and_unknown(self):
        self.manifest()
        pend = zmlib.create_pending("net_read", env="dev", cfg=self.cfg)
        out = self.prompt(f"deny {pend['id']}")
        self.assertIn("denied", out["hookSpecificOutput"]["additionalContext"])
        self.assertTrue((zmlib.approvals_dir(self.cfg) / "denied" / f"{pend['id']}.json").exists())
        out = self.prompt(f"approve {pend['id']}")
        self.assertIn("no pending approval", out["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(zmlib.list_approvals("granted", self.cfg), [])
        self.assertIsNone(self.prompt("please approve everything"))
        other = os.path.join(self.tmp, "other")
        os.makedirs(other)
        self.assertIsNone(self.prompt("approve abcdef12", cwd=other))

    def test_approve_py_refuses_non_tty(self):
        pend = zmlib.create_pending("push", endpoint="none", cfg=self.cfg)
        r = subprocess.run([sys.executable, "-I", os.path.join(PLUGIN, "scripts", "approve.py"), "grant", pend["id"]],
                           input="", capture_output=True, text=True, env=dict(os.environ))
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("interactive terminal", r.stderr)
        self.assertEqual(zmlib.list_approvals("granted", self.cfg), [])
        r = subprocess.run([sys.executable, "-I", os.path.join(PLUGIN, "scripts", "approve.py"), "list"],
                           capture_output=True, text=True, env=dict(os.environ))
        self.assertIn(pend["id"], r.stdout)

    def test_approve_py_functions(self):
        sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
        import approve
        pend = zmlib.create_pending("scope", endpoint="none", cfg=self.cfg)
        g = approve.grant(pend["id"], self.cfg)
        self.assertEqual((g["granted_by"], g["uses_left"]), ("terminal", 1))
        approve.revoke(pend["id"], self.cfg)
        self.assertEqual(zmlib.list_approvals("granted", self.cfg), [])


class SessionAndStop(GuardEnv):
    with_git = True

    def test_session_start_line(self):
        self.manifest(phase="traced")
        zmlib.create_pending("db_read", env="dev", cfg=self.cfg)
        out = self.run_hook("session_start.py", {"session_id": "s1", "cwd": self.repo,
                                                  "permission_mode": "bypassPermissions"})
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(ctx), 300)
        for part in ("zarthi-app on main", "phase traced", "1 pending", "WARNING mode bypassPermissions"):
            self.assertIn(part, ctx)
        self.assertEqual((zmlib.home_state_dir() / "data-dir.txt").read_text().strip(), self.data)
        out = self.run_hook("session_start.py", {"session_id": "s1", "cwd": self.repo, "permission_mode": "default"})
        self.assertNotIn("WARNING", out["hookSpecificOutput"]["additionalContext"])

    def test_session_start_missing_config_warns_once(self):
        os.remove(os.path.join(self.data, "config.json"))
        out = self.run_hook("session_start.py", {"session_id": "s1", "cwd": self.repo})
        self.assertIn("no config", out["hookSpecificOutput"]["additionalContext"])
        self.assertIsNone(self.run_hook("session_start.py", {"session_id": "s1", "cwd": self.repo}))

    def test_stop_audit(self):
        self.manifest(phase="mapped")
        with open(self.p("backend/services/objectives/src/main/java/Rogue.java"), "w") as f:
            f.write("class Rogue {}\n")
        self.assertIsNone(self.run_hook("stop_audit.py", {"session_id": "s1", "cwd": self.repo}))
        self.manifest(phase="implemented")
        out = self.run_hook("stop_audit.py", {"session_id": "s1", "cwd": self.repo, "stop_hook_active": False})
        self.assertIn("Rogue.java (outside_manifest)", out["systemMessage"])
        self.assertNotIn("decision", out)
        for phase in ("validated", "validated:unit-only", "validated:dev-mutation", "validated:endpoint-parity",
                      "validated:parity-waived", "reviewed", "pr", "done"):
            self.manifest(phase=phase)
            out = self.run_hook("stop_audit.py", {"session_id": "s1", "cwd": self.repo})
            self.assertIn("Rogue.java", (out or {}).get("systemMessage", ""), phase)
        self.manifest(phase="implemented")
        src = self.read(SVC_CLASS)
        with open(self.p(SVC_CLASS), "w") as f:
            f.write(src.replace("return new UsageResponse();", "return null;"))
        out = self.run_hook("stop_audit.py", {"session_id": "s1", "cwd": self.repo})
        self.assertIn("usageList", out["systemMessage"])
        os.remove(self.p("backend/services/objectives/src/main/java/Rogue.java"))
        with open(self.p(SVC_CLASS), "w") as f:
            f.write(src.replace("request, 0)", "request, 1)"))
        self.assertIsNone(self.run_hook("stop_audit.py", {"session_id": "s1", "cwd": self.repo}))
        self.assertEqual(self.events()[-1]["event"], "stop_audit")


class HooksJson(unittest.TestCase):
    def test_hooks_json(self):
        with open(os.path.join(PLUGIN, "hooks", "hooks.json")) as f:
            h = json.load(f)["hooks"]
        m = {e["matcher"]: e["hooks"][0] for e in h["PreToolUse"]}
        self.assertIn("guard_edit.py", m["Edit|Write|MultiEdit|NotebookEdit"]["command"])
        self.assertIn("guard_bash.py", m["Bash"]["command"])
        self.assertIn("guard_read.py", m["Read|Grep|Glob"]["command"])
        for ev in ("SessionStart", "Stop", "UserPromptSubmit"):
            self.assertIn(ev, h)
        for groups in h.values():
            for g in groups:
                for hk in g["hooks"]:
                    self.assertLessEqual(hk["timeout"], 10)
                    self.assertTrue(hk["command"].startswith('python3 -I "${CLAUDE_PLUGIN_ROOT}/hooks/'))


if __name__ == "__main__":
    unittest.main()
