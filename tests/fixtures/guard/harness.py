"""Shared test harness for guard/ledger/config tests. Every test runs against temp dirs set via env
(HOME, CLAUDE_PLUGIN_DATA, CLAUDE_PLUGIN_ROOT), so the real ~/.claude is never touched."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
PLUGIN = os.path.join(ROOT, "plugins", "zarthi-migration")
SCRIPTS = os.path.join(PLUGIN, "scripts")
HOOKS = os.path.join(PLUGIN, "hooks")
FIX_REPO = os.path.join(os.path.dirname(os.path.abspath(__file__)), "repo")
for p in (SCRIPTS, os.path.join(HOOKS, "lib")):
    if p not in sys.path:
        sys.path.insert(0, p)

import zmlib  # noqa: E402
import guardlib  # noqa: E402

SVC_CLASS = "backend/services/objectives/src/main/java/com/zarthi/objectives/service/RequestModuleGraphqlService.java"
CONTROLLER = "backend/services/objectives/src/main/java/com/zarthi/objectives/api/RequestsModuleV1ApiController.java"
DOCS = "backend/services/objectives/src/main/resources/graphql-documents"
APP_YAML = "backend/services/objectives/src/main/resources/application.yaml"


def git_env(home):
    env = dict(os.environ)
    env.update({"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t",
                "GIT_AUTHOR_EMAIL": "t@example.invalid", "GIT_COMMITTER_NAME": "t",
                "GIT_COMMITTER_EMAIL": "t@example.invalid", "HOME": home})
    return env


class GuardEnv(unittest.TestCase):
    with_git = False

    def setUp(self):
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="zmig-test-"))
        self.home = os.path.join(self.tmp, "home")
        self.data = os.path.join(self.tmp, "data")
        self.repo = os.path.join(self.tmp, "zarthi-app")
        os.makedirs(self.home)
        os.makedirs(self.data)
        shutil.copytree(FIX_REPO, self.repo)
        self.cfg_obj = {"app_repo": self.repo, "approval_ttl_minutes": 60,
                        "branch_pattern": r"^modernization/task-[0-9]+/.+--[a-z0-9-]+$",
                        "base_ref": "main"}
        with open(os.path.join(self.data, "config.json"), "w") as f:
            json.dump(self.cfg_obj, f)
        env = {"HOME": self.home, "CLAUDE_PLUGIN_DATA": self.data, "CLAUDE_PLUGIN_ROOT": PLUGIN,
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        self._env = mock.patch.dict(os.environ, env)
        self._env.start()
        for k in ("ZMIG_CONFIG", "ZMIG_SESSION_ID"):
            os.environ.pop(k, None)
        if self.with_git:
            self.git("init", "-q", "-b", "main")
            self.git("add", "-A")
            self.git("commit", "-q", "-m", "base")
        self.cfg = zmlib.load_config()

    def tearDown(self):
        self._env.stop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers
    def git(self, *args):
        return subprocess.run(["git", "-C", self.repo, *args], capture_output=True, text=True,
                              env=git_env(self.home), check=True).stdout

    def p(self, rel):
        return os.path.join(self.repo, rel)

    def read(self, rel):
        with open(self.p(rel), encoding="utf-8") as f:
            return f.read()

    def manifest(self, **over):
        m = {"service": "objectives", "endpoint": "POST /module/objective/meeting-listing/v0.0.1",
             "controller": {"file": CONTROLLER, "method": "moduleObjectiveMeetingListingV001Post"},
             "style": "parallel", "phase": "mapped", "base_sha": "",
             "allow_paths": [f"{DOCS}/shared-doc.graphql", f"{DOCS}/single-doc.graphql", f"{DOCS}/new-doc.graphql"],
             "allow_globs": ["backend/services/objectives/src/main/java/**/dto/graphql/meeting/**",
                             "backend/services/objectives/src/test/**"],
             "service_classes": {SVC_CLASS: {"allowed_methods": ["meetingListing", "fetchMeetingListingPage"],
                                             "allow_new_methods": True}},
             "controller_switch": True, "deviations": [], "evidence": [], "side_effects": [],
             "history": [{"ts": zmlib.iso(), "from": None, "to": "planned", "check": "init"}]}
        m.update(over)
        slug = zmlib.slugify(m["endpoint"])
        zmlib.write_manifest("objectives", slug, m, self.cfg)
        zmlib.write_json_atomic(zmlib.ledger_root(self.cfg) / "active.json",
                                {"service": "objectives", "endpoint": slug})
        self.slug = slug
        return m

    def run_hook(self, name, payload, extra_env=None):
        env = dict(os.environ)
        env.update(extra_env or {})
        r = subprocess.run([sys.executable, "-I", os.path.join(HOOKS, name)], input=json.dumps(payload),
                           capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout) if r.stdout.strip() else None

    def decision(self, out):
        return out["hookSpecificOutput"]["permissionDecision"] if out else None

    def edit_payload(self, rel_or_abs, tool="Edit", cwd=None, **ti):
        path = rel_or_abs if os.path.isabs(rel_or_abs) else self.p(rel_or_abs)
        key = "notebook_path" if tool == "NotebookEdit" else "file_path"
        return {"session_id": "s1", "cwd": cwd or self.repo, "tool_name": tool,
                "tool_input": dict({key: path}, **ti)}

    def bash(self, command, session="s1", cwd=None):
        inp = {"session_id": session, "cwd": cwd or self.repo, "tool_name": "Bash",
               "tool_input": {"command": command}}
        return guardlib.classify_bash(command, inp, self.cfg)

    def events(self):
        p = zmlib.ledger_root(self.cfg) / "events.jsonl"
        if not p.exists():
            return []
        return [json.loads(x) for x in p.read_text().splitlines() if x.strip()]

    def grant(self, cls, env=None, session="any", action_hash=None, endpoint=None):
        pend = zmlib.create_pending(cls, env=env, session_id=session, action_hash=action_hash,
                                    endpoint=endpoint, cfg=self.cfg)
        return zmlib.grant_approval(pend["id"], "terminal", cfg=self.cfg)
