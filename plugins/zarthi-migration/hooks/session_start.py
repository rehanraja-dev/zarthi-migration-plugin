#!/usr/bin/env python3
"""SessionStart: one status line (repo, branch, ahead/behind, endpoint+phase, pending approvals)."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
import guardlib  # noqa: E402
from guardlib import zmlib  # noqa: E402

SAFE_MODES = ("default", "plan")


def git(repo, *args):
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=3)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def write_pointer():
    """Let scripts run from Bash (where CLAUDE_PLUGIN_DATA may be unset) find the same data dir."""
    d = os.environ.get("CLAUDE_PLUGIN_DATA")
    if not d:
        return
    try:
        home = zmlib.home_state_dir()
        home.mkdir(parents=True, exist_ok=True)
        ptr = home / "data-dir.txt"
        if not ptr.exists() or ptr.read_text().strip() != d:
            ptr.write_text(d + "\n")
    except OSError:
        pass


def context(text):
    return {"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text[:300]}}


def main(inp):
    write_pointer()
    cfg = guardlib.load_cfg()
    cwd = inp.get("cwd") or os.getcwd()
    if not cfg:
        marker = zmlib.data_dir() / ".config-missing-warned"
        if marker.exists():
            return None
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("1\n")
        except OSError:
            pass
        return context(f"zarthi-migration: no config at {zmlib.config_path()}; guards are inactive. Copy "
                       f"config.example.json there and set app_repo.")
    if not guardlib.is_active(cfg, cwd):
        return None
    repo = zmlib.app_repo(cfg)
    branch = git(repo, "branch", "--show-current") or "detached"
    counts = git(repo, "rev-list", "--left-right", "--count", "@{u}...HEAD").split()
    ab = f"ahead {counts[1]}/behind {counts[0]}" if len(counts) == 2 else "no upstream"
    a = zmlib.active_endpoint(cfg)
    ep = "no active endpoint"
    if a:
        try:
            ep = f"endpoint {a[0]}/{a[1]} phase {zmlib.read_manifest(a[0], a[1], cfg).get('phase')}"
        except FileNotFoundError:
            ep = f"endpoint {a[0]}/{a[1]} (manifest missing)"
    pending = len(zmlib.list_approvals("pending", cfg))
    mode = inp.get("permission_mode") or "unknown"
    warn = "" if mode in SAFE_MODES else f" WARNING mode {mode}: DB/network stay approval-gated."
    line = (f"zarthi-migration: {repo.name} on {branch} ({ab}); {ep}; {pending} pending approval(s).{warn} "
            f"scripts={zmlib.plugin_root()}/scripts")
    guardlib.log(inp, cfg, event="session_start", detail=f"mode={mode}")
    return context(line)


if __name__ == "__main__":
    try:
        guardlib.emit(main(guardlib.read_input()))
    except Exception:
        pass
    sys.exit(0)
