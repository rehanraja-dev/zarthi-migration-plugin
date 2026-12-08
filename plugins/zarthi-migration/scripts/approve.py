#!/usr/bin/env python3
"""User-only approval tool. Run it yourself in a terminal; Claude is always denied by guard_bash.

  approve.py list | grant <id> | deny <id> | revoke <id>
grant/deny/revoke ask you to retype the id (needs an interactive terminal).
"""
import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zmlib  # noqa: E402


def confirm(aid, verb):
    if not sys.stdin.isatty():
        print("approve.py must be run by the user in an interactive terminal", file=sys.stderr)
        return False
    try:
        typed = input(f"retype the id to {verb} {aid}: ").strip().lower()
    except EOFError:
        return False
    return typed == aid


def list_text(cfg, as_json=False):
    data = {s: zmlib.list_approvals(s, cfg) for s in ("pending", "granted")}
    if as_json:
        return json.dumps(data, indent=2)
    lines = []
    for x in data["pending"]:
        lines.append(f"pending  {x['id']}  {x['class']:<18} {x.get('env') or '-':<5} {x.get('endpoint')}  {x.get('summary', '')}")
    for x in data["granted"]:
        state = "valid" if zmlib.approval_valid(x) else "expired/used"
        lines.append(f"granted  {x['id']}  {x['class']:<18} {x.get('env') or '-':<5} until {x.get('expires')} ({state})")
    return "\n".join(lines) or "no approvals"


def grant(aid, cfg, granted_by="terminal"):
    a = zmlib.grant_approval(aid, granted_by, cfg=cfg)
    zmlib.append_event(cfg=cfg, actor="user", event="approval_granted", decision="allow", rule=a["class"],
                       endpoint=a.get("endpoint"), detail=f"id={aid} via=terminal")
    return a


def deny(aid, cfg):
    a = zmlib.move_approval(aid, "pending", "denied", cfg)
    zmlib.append_event(cfg=cfg, actor="user", event="approval_denied", decision="deny", rule=a["class"],
                       detail=f"id={aid}")
    return a


def revoke(aid, cfg):
    a = zmlib.move_approval(aid, "granted", "revoked", cfg)
    zmlib.append_event(cfg=cfg, actor="user", event="approval_revoked", decision="deny", rule=a["class"],
                       detail=f"id={aid}")
    return a


def main(argv=None):
    ap = argparse.ArgumentParser(prog="approve.py", description="user-only approval tool")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("action", choices=["list", "grant", "deny", "revoke"])
    ap.add_argument("id", nargs="?")
    a = ap.parse_args(argv)
    try:
        cfg = zmlib.load_config()
    except zmlib.ConfigMissing as e:
        return e.code
    if a.action == "list":
        print(list_text(cfg, a.json))
        return zmlib.EXIT_OK
    if not a.id:
        print("id required", file=sys.stderr)
        return zmlib.EXIT_USAGE
    aid = a.id.lower()
    if not confirm(aid, a.action):
        return zmlib.EXIT_USAGE
    try:
        rec = {"grant": grant, "deny": deny, "revoke": revoke}[a.action](aid, cfg)
    except zmlib.ApprovalMissing as e:
        print(str(e), file=sys.stderr)
        return zmlib.EXIT_APPROVAL
    print(f"{a.action} {aid} ({rec['class']})" + (f" until {rec['expires']}" if a.action == "grant" else ""))
    return zmlib.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
