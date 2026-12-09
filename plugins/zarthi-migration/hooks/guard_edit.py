#!/usr/bin/env python3
"""PreToolUse guard for Edit|Write|MultiEdit|NotebookEdit (SPEC 4.1-4.3). Crash -> ask."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib"))
import guardlib  # noqa: E402
from guardlib import zmlib  # noqa: E402

ASK_CLASSES = ("contract_edit", "shared_client_edit", "infra_edit", "db_object_edit")


def decide(inp):
    cfg = guardlib.load_cfg()
    tool = inp.get("tool_name") or ""
    ti = inp.get("tool_input") or {}
    cwd = inp.get("cwd") or os.getcwd()
    target = ti.get("file_path") or ti.get("notebook_path")
    if not target:
        return None
    path = guardlib.abs_in_cwd(target, cwd)
    if not (guardlib.is_active(cfg, cwd, [path]) or (cfg and zmlib.in_drafts(path))):
        return None
    manifest = zmlib.active_manifest(cfg)
    tier, rule = zmlib.classify_path(path, manifest, cfg)
    try:
        rel = zmlib.repo_rel(path, cfg)
    except ValueError:
        rel = path
    decision, reason = None, ""
    if tier == "outside":
        return None
    if tier != "deny" and zmlib.local_test_source(rel, manifest):
        guardlib.log(inp, cfg, event="guard_edit", tool=tool, decision="allow", rule="local_test_source", path=rel)
        return guardlib.pretool_output("allow", f"{rel}: local-only test file covered by migration scope")
    if rule == "infra_edit" and rel == zmlib.local_test_pom_path(manifest):
        try:
            with open(path, encoding="utf-8") as f:
                before = f.read()
            after = zmlib.apply_edit(before, tool, ti)
        except (OSError, UnicodeDecodeError, zmlib.EditApplyError):
            pass
        else:
            if zmlib.local_test_pom_change(before, after):
                guardlib.log(inp, cfg, event="guard_edit", tool=tool, decision="allow", rule="local_test_pom", path=rel)
                return guardlib.pretool_output("allow", f"{rel}: test-only dependency covered by migration scope")
    blocker = zmlib.implementation_blocker(manifest) if manifest else None
    if blocker and rule != "drafts_dir" and tier != "deny":
        # v0.6.0: a write unit's app code stays untouched until its legacy endpoint baseline exists
        decision, reason = "deny", f"{rel}: {blocker}"
        guardlib.log(inp, cfg, event="guard_edit", tool=tool, decision=decision, rule="baseline_required", path=rel)
        return guardlib.pretool_output(decision, reason)
    if tier == "deny":
        decision, reason = "deny", f"{rel} is protected ({rule}); edits to secrets, the ledger, the plugin " \
                                   f"and .claude/settings are never allowed"
    elif tier == "allow" and rule == "drafts_dir":
        decision, reason = "allow", "plugin drafts dir (outside app_repo and ledger)"
    elif tier == "allow":
        decision, reason = "allow", f"{rel} is in the endpoint manifest ({rule})"
    elif tier in ("method_check", "controller_check"):
        try:
            before = ""
            if os.path.exists(path):
                with open(os.path.realpath(path), encoding="utf-8") as f:
                    before = f.read()
            after = zmlib.apply_edit(before, tool, ti)
        except (OSError, UnicodeDecodeError, zmlib.EditApplyError) as e:
            decision, reason = "ask", f"cannot apply edit in memory ({e}); review manually"
        else:
            if tier == "method_check":
                sc = (manifest.get("service_classes") or {}).get(rel) or {}
                decision, reason = zmlib.method_diff(before, after, sc.get("allowed_methods") or [],
                                                     bool(sc.get("allow_new_methods")))
            else:
                decision, reason = zmlib.controller_diff(before, after)
            reason = f"{rel}: {reason}"
    else:
        h = zmlib.edit_action_hash(path, tool, ti)
        if rule in ASK_CLASSES:
            a = zmlib.find_approval(rule, action_hash=h, cfg=cfg)
            if a:
                zmlib.consume_approval(a, cfg)
                decision, reason = "allow", f"{rel}: single-use approval {a['id']} ({rule}) consumed"
            else:
                decision, reason = "ask", f"{rel} is a {rule} path; confirm, or pre-approve with `ledger.py " \
                                          f"request-approval {rule} --action-hash {h}`"
        elif rule == "shared_document":
            decision, reason = "ask", f"{rel} is a shared graphql document used by more than one Java call " \
                                      f"site (PR #1217 lesson); prefer a new document"
        elif rule == "no_active_endpoint":
            decision, reason = "ask", f"{rel}: no active endpoint manifest; run ledger.py init/activate first"
        else:
            decision, reason = "ask", f"{rel} is outside the endpoint manifest ({rule}); propose scope via " \
                                      f"ledger.py propose-scope"
    guardlib.log(inp, cfg, event="guard_edit", tool=tool, decision=decision, rule=rule, path=rel)
    return guardlib.pretool_output(decision, reason)


if __name__ == "__main__":
    sys.exit(guardlib.run_hook(decide, "ask"))
