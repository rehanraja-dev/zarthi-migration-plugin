#!/usr/bin/env python3
"""Stop: when the active endpoint is at phase >= implemented, audit the diff; warn, never block."""
import os
import subprocess
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
import guardlib  # noqa: E402
from guardlib import zmlib  # noqa: E402

AUDIT_PHASES = ("implemented", "reviewed", "pr", "done")  # plus every validated* phase


def audited(phase):
    return phase in AUDIT_PHASES or str(phase).split(":", 1)[0] == "validated"


def git(repo, *args):
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=4)
    return r.stdout if r.returncode == 0 else None


def changed_paths(repo, base):
    paths = set()
    if base:
        out = git(repo, "diff", "--name-only", f"{base}...HEAD")
        paths.update(p for p in (out or "").splitlines() if p)
    for ln in (git(repo, "status", "--porcelain", "--untracked-files=all") or "").splitlines():
        p = ln[3:]
        if " -> " in p:
            p = p.split(" -> ", 1)[1]
        if p:
            paths.add(p.strip('"'))
    return sorted(paths)


def audit(cfg, manifest):
    repo = zmlib.app_repo(cfg)
    base = manifest.get("base_sha") or ""
    violations = []
    for rel in changed_paths(repo, base):
        tier, rule = zmlib.classify_path(rel, manifest, cfg)
        if tier in ("deny", "ask"):
            violations.append(f"{rel} ({rule})")
        elif tier in ("method_check", "controller_check"):
            before = git(repo, "show", f"{base or 'HEAD'}:{rel}") or ""
            try:
                after = (repo / rel).read_text(encoding="utf-8")
            except OSError:
                after = ""
            if tier == "method_check":
                sc = (manifest.get("service_classes") or {}).get(rel) or {}
                d, why = zmlib.method_diff(before, after, sc.get("allowed_methods") or [],
                                           bool(sc.get("allow_new_methods")))
            else:
                d, why = zmlib.controller_diff(before, after)
            if d != "allow":
                violations.append(f"{rel} ({why})")
    return violations


def main(inp):
    cfg = guardlib.load_cfg()
    if not cfg or not guardlib.is_active(cfg, inp.get("cwd") or os.getcwd()):
        return None
    manifest = zmlib.active_manifest(cfg)
    if not manifest or not audited(manifest.get("phase")):
        return None
    try:
        violations = audit(cfg, manifest)
    except (OSError, subprocess.SubprocessError) as e:
        guardlib.log(inp, cfg, event="stop_audit", decision="n/a", detail=f"error={e.__class__.__name__}")
        return None
    guardlib.log(inp, cfg, event="stop_audit", decision="n/a", rule="violations" if violations else "clean",
                 detail=f"count={len(violations)}")
    if not violations:
        return None
    shown = "; ".join(violations[:8]) + (f"; +{len(violations) - 8} more" if len(violations) > 8 else "")
    return {"systemMessage": f"zarthi-migration audit: {len(violations)} violation(s) vs manifest: {shown}. "
                             f"Run audit_diff.py --endpoint for details."}


if __name__ == "__main__":
    try:
        guardlib.emit(main(guardlib.read_input()))
    except Exception:
        pass
    sys.exit(0)
