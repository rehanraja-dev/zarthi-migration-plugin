#!/usr/bin/env python3
"""PreToolUse guard for Bash (SPEC 4.4). Crash -> deny (DB/network/secret classes fail closed)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
import guardlib  # noqa: E402
from guardlib import zmlib  # noqa: E402


def decide(inp):
    cfg = guardlib.load_cfg()
    ti = inp.get("tool_input") or {}
    raw = str(ti.get("command") or "")
    cwd = inp.get("cwd") or os.getcwd()
    if not cfg:
        return None
    sub = guardlib._subst_plugin_root(raw)
    watched = [str(zmlib.app_repo(cfg)), str(zmlib.data_dir()), str(zmlib.home_state_dir())]
    if not (guardlib.is_active(cfg, cwd) or any(w in sub for w in watched) or "approve.py" in raw):
        return None
    v = guardlib.classify_bash(raw, inp, cfg)
    guardlib.log(inp, cfg, event="guard_bash", tool="Bash", decision=v.decision, rule=v.rule, cmd=raw)
    return guardlib.pretool_output(v.decision, v.reason)


if __name__ == "__main__":
    sys.exit(guardlib.run_hook(decide, "deny"))
