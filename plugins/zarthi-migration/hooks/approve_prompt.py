#!/usr/bin/env python3
"""UserPromptSubmit: `approve <id>` / `deny <id>` typed by the user grants or denies a pending approval."""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
import guardlib  # noqa: E402
from guardlib import zmlib  # noqa: E402

PROMPT_RE = re.compile(r"^\s*/?(?:zarthi-migration:)?(approve|approval|deny)\s+([a-f0-9]{6,12}(?:[ \t,]+[a-f0-9]{6,12})*)\s*$", re.IGNORECASE)


def context(text):
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}


def parse_commands(prompt):
    commands = {}
    for line in prompt.splitlines():
        command = line.strip()
        if not command:
            continue
        if command.startswith("`") and command.endswith("`"):
            command = command[1:-1]
        match = PROMPT_RE.fullmatch(command)
        if not match:
            return {}
        verb, ids = (item.lower() for item in match.groups())
        verb = "approve" if verb == "approval" else verb
        for aid in re.split(r"[ \t,]+", ids):
            if aid in commands and commands[aid] != verb:
                return {}
            commands[aid] = verb
    return commands


def resolve_command(aid, verb, inp, cfg):
    pending = zmlib.approvals_dir(cfg) / "pending" / f"{aid}.json"
    if not pending.exists():
        if guardlib.is_active(cfg, inp.get("cwd") or os.getcwd()):
            return f"approval {aid}: no pending approval with that id (already granted, denied or unknown)"
        return None
    sess = inp.get("session_id")
    if verb == "approve":
        a = zmlib.grant_approval(aid, "user-prompt", session_id=sess, cfg=cfg)
        zmlib.append_event(cfg=cfg, actor="user", event="approval_granted", session_id=sess,
                           decision="allow", rule=a.get("class"), endpoint=a.get("endpoint"), detail=f"id={aid}")
        return f"approval {aid} ({a.get('class')}) granted until {a.get('expires')}"
    a = zmlib.move_approval(aid, "pending", "denied", cfg)
    zmlib.append_event(cfg=cfg, actor="user", event="approval_denied", session_id=sess, decision="deny",
                       rule=a.get("class"), endpoint=a.get("endpoint"), detail=f"id={aid}")
    return f"approval {aid} ({a.get('class')}) denied by the user; do not retry that action"


def main(inp):
    commands = parse_commands(str(inp.get("prompt") or ""))
    if not commands:
        return None
    cfg = guardlib.load_cfg()
    if not cfg:
        return None
    results = []
    for aid, verb in commands.items():
        try:
            results.append(resolve_command(aid, verb, inp, cfg))
        except (zmlib.ApprovalMissing, OSError):
            results.append(f"approval {aid}: could not record this decision. Check ledger status and retry this ID.")
    message = "\n".join(result for result in results if result)
    return context(message) if message else None


if __name__ == "__main__":
    try:
        guardlib.emit(main(guardlib.read_input()))
    except Exception:
        pass
    sys.exit(0)
