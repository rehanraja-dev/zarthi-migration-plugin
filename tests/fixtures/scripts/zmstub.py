"""Test helper for Builder-2 script tests: a minimal in-memory zmlib stub and a loader that
imports the scripts with the stub without leaking it into sys.modules (other test files may
import the real zmlib)."""
import importlib
import os
import re
import subprocess
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SCRIPTS = ROOT / "plugins" / "zarthi-migration" / "scripts"
FIXTURES = Path(__file__).resolve().parent


class ApprovalMissing(Exception):
    pass


def make_stub(cfg=None, ledger=None, active=None, manifest=None, approvals=(), secrets=None,
              classify=None):
    m = types.ModuleType("zmlib")
    m.EXIT_OK, m.EXIT_FINDINGS, m.EXIT_USAGE = 0, 1, 2
    m.EXIT_ENV, m.EXIT_NET_BUILD, m.EXIT_APPROVAL = 75, 76, 77
    m.ApprovalMissing = ApprovalMissing
    m.events = []
    m.approval_calls = []
    cfg = cfg if cfg is not None else {}
    ledger = Path(ledger or "/nonexistent-ledger")
    approvals = set(approvals)
    secrets = secrets or {}

    m.load_config = lambda: cfg
    m.ledger_root = lambda: ledger
    m.endpoint_dir = lambda service, slug: ledger / "endpoints" / service / slug
    m.active_endpoint = lambda: active
    m.read_manifest = lambda service, slug: manifest or {}
    m.append_event = lambda **f: m.events.append(f)

    def require_approval(cls, env=None, action_hash=None, consume=False):
        m.approval_calls.append((cls, env, consume))
        if (cls, env) in approvals:
            return {"id": "abc123", "class": cls, "env": env}
        raise ApprovalMissing("needs approval %s (env %s)" % (cls, env))

    m.require_approval = require_approval
    m.read_secret = lambda service, prop: secrets.get((service, prop), "")

    def default_classify(rel, manifest=None):
        man = manifest or {}
        if rel in (man.get("allow_paths") or []):
            return "allow", "allow_paths"
        return "ask", "outside endpoint manifest"

    m.classify_path = classify or default_classify
    m.slugify = lambda e: re.sub(r"[^a-z0-9]+", "-", e.lower()).strip("-")
    m.repo_rel = lambda p: os.path.relpath(p, cfg.get("app_repo", "/")) if cfg.get("app_repo") else p
    return m


def load(*names):
    """Import scripts by module name with a stub zmlib, then restore sys.modules['zmlib']."""
    saved = sys.modules.get("zmlib")
    sys.modules["zmlib"] = make_stub()
    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    try:
        return [importlib.import_module(n) for n in names]
    finally:
        if saved is None:
            sys.modules.pop("zmlib", None)
        else:
            sys.modules["zmlib"] = saved


def use(stub, *mods):
    for mod in mods:
        mod.zmlib = stub
    return stub


GIT_ENV = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull,
               GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
               GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")


def git(repo, *args):
    """Git in a throwaway test repo (never the app repo or the plugin repo)."""
    return subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args],
                          check=True, capture_output=True, text=True, env=GIT_ENV).stdout


def copy_tree(src, dst):
    for dirpath, _, files in os.walk(src):
        rel = os.path.relpath(dirpath, src)
        os.makedirs(os.path.join(dst, rel), exist_ok=True)
        for f in files:
            with open(os.path.join(dirpath, f), "rb") as a, open(os.path.join(dst, rel, f), "wb") as b:
                b.write(a.read())
