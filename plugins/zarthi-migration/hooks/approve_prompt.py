#!/usr/bin/env python3
"""UserPromptSubmit: `approve <id>` / `deny <id>` typed by the user grants or denies a pending approval."""
import os
import re
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
import guardlib  # noqa: E402
from guardlib import zmlib  # noqa: E402

PROMPT_RE = re.compile(r"^\s*/?(?:zarthi-migration:)?(approve|deny)\s+([a-f0-9]{6,12})\s*$", re.IGNORECASE)


def context(text):
    return {"hookSpecificOutput": {"hookEventName": "UserPromptSubmit", "additionalContext": text}}


def main(inp):
    m = PROMPT_RE.match(str(inp.get("prompt") or ""))
    if not m:
        return None
    cfg = guardlib.load_cfg()
    if not cfg:
        return None
    verb, aid = m.group(1).lower(), m.group(2).lower()
    pending = zmlib.approvals_dir(cfg) / "pending" / f"{aid}.json"
    if not pending.exists():
        if guardlib.is_active(cfg, inp.get("cwd") or os.getcwd()):
            return context(f"approval {aid}: no pending approval with that id (already granted, denied or unknown)")
        return None
    sess = inp.get("session_id")
    if verb == "approve":
        a = zmlib.grant_approval(aid, "user-prompt", session_id=sess, cfg=cfg)
        zmlib.append_event(cfg=cfg, actor="user", event="approval_granted", session_id=sess,
                           decision="allow", rule=a.get("class"), endpoint=a.get("endpoint"), detail=f"id={aid}")
        return context(f"approval {aid} ({a.get('class')}) granted until {a.get('expires')}")
    a = zmlib.move_approval(aid, "pending", "denied", cfg)
    zmlib.append_event(cfg=cfg, actor="user", event="approval_denied", session_id=sess, decision="deny",
                       rule=a.get("class"), endpoint=a.get("endpoint"), detail=f"id={aid}")
    return context(f"approval {aid} ({a.get('class')}) denied by the user; do not retry that action")


if __name__ == "__main__":
    try:
        guardlib.emit(main(guardlib.read_input()))
    except Exception:
        pass
    sys.exit(0)
