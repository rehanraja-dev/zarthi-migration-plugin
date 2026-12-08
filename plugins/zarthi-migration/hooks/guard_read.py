#!/usr/bin/env python3
"""PreToolUse guard for Read|Grep|Glob (SPEC 4.5). Crash -> deny (secret class)."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
import guardlib  # noqa: E402

HINT = "use config_get.py (redacts secrets)"


def expand_braces(pat):
    i = pat.find("{")
    j = pat.find("}", i + 1)
    if i < 0 or j < 0:
        return [pat]
    out = []
    for alt in pat[i + 1:j].split(","):
        out.extend(expand_braces(pat[:i] + alt + pat[j + 1:]))
    return out


def decide(inp):
    cfg = guardlib.load_cfg()
    tool = inp.get("tool_name") or ""
    ti = inp.get("tool_input") or {}
    cwd = inp.get("cwd") or os.getcwd()
    if tool == "Glob" or not cfg:
        return None
    if tool == "Read":
        target = ti.get("file_path")
        if not target:
            return None
        path = guardlib.abs_in_cwd(target, cwd)
        if not guardlib.is_active(cfg, cwd, [path]):
            return None
        rule = guardlib.read_secret_rule(path)
        if not rule:
            return None
        guardlib.log(inp, cfg, event="guard_read", tool=tool, decision="deny", rule=rule)
        return guardlib.pretool_output("deny", f"{os.path.basename(path)} may hold secrets ({rule}); {HINT}")
    if tool == "Grep":
        path = guardlib.abs_in_cwd(ti.get("path") or ".", cwd)
        if not guardlib.is_active(cfg, cwd, [path]):
            return None
        filters = []
        if ti.get("glob"):
            filters.extend(expand_braces(str(ti["glob"])))
        if ti.get("type"):
            filters.append("type:" + str(ti["type"]))
        rule = None
        if not os.path.isdir(path):
            rule = guardlib.read_secret_rule(path)
        elif guardlib.recursive_search_rule([path], filters, cwd):
            rule = "recursive_secret"
        if not rule:
            return None
        guardlib.log(inp, cfg, event="guard_read", tool=tool, decision="deny", rule=rule)
        return guardlib.pretool_output("deny", f"Grep over {ti.get('path') or '.'} covers application*.yml or "
                                               f"secret files ({rule}); add glob '*.java' or type, or {HINT}")
    return None


if __name__ == "__main__":
    sys.exit(guardlib.run_hook(decide, "deny"))
