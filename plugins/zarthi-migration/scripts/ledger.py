#!/usr/bin/env python3
"""Endpoint ledger: manifests, phases, evidence, deviations, scope proposals, approval requests.

Scope (allow_paths / allow_globs / service_classes / controller_switch) only changes through
`apply-scope <id>` with a user-granted `scope` approval. Run with --help for subcommands.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zmlib  # noqa: E402

PHASES = ["planned", "traced", "mapped", "implemented", "validated", "reviewed", "pr", "done"]
VALIDATED = ("validated", "validated:unit-only")
SIDE = ("hold:decision", "blocked:db", "rejected", "superseded")
TERMINAL = ("rejected", "superseded", "done")
SCOPE_KEYS = ("allow_paths", "allow_globs", "service_classes", "controller_switch")
NEXT_STEP = {
    "planned": "trace legacy behaviour (analyze skill), write behavior-sheet.md, then set-phase traced",
    "traced": "map to the live schema (introspect.py), propose scope, then set-phase mapped",
    "mapped": "implement within the manifest scope, then set-phase implemented (runs audit_diff.py)",
    "implemented": "validate: check_variables, unit tests, replay (approval net_read), then set-phase validated",
    "validated": "run the migration-reviewer agent, add-evidence --kind review, then set-phase reviewed",
    "validated:unit-only": "run the migration-reviewer agent, add-evidence --kind review, then set-phase reviewed",
    "reviewed": "report-and-pr skill: final report, git_safe.sh commit, push (approval push), set-phase pr",
    "pr": "after merge: set-phase done",
}
AUDIT_SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "audit_diff.py")


class Fail(Exception):
    def __init__(self, msg, code=zmlib.EXIT_FINDINGS):
        super().__init__(msg)
        self.code = code


def phase_index(phase):
    if phase in VALIDATED:
        return PHASES.index("validated")
    return PHASES.index(phase) if phase in PHASES else -1


def last_main_phase(man):
    for h in reversed(man.get("history") or []):
        if h.get("from") not in SIDE and h.get("from"):
            return h["from"]
    return "planned"


def git(repo, *args):
    try:
        r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def require_active(cfg):
    a = zmlib.active_endpoint(cfg)
    if not a:
        raise Fail("no active endpoint: run `ledger.py init ...` or `ledger.py activate <service> <slug>`",
                   zmlib.EXIT_USAGE)
    try:
        return a[0], a[1], zmlib.read_manifest(a[0], a[1], cfg)
    except FileNotFoundError:
        raise Fail(f"manifest missing for {a[0]}/{a[1]}", zmlib.EXIT_USAGE)


def save(cfg, svc, slug, man):
    zmlib.write_manifest(svc, slug, man, cfg)


def event(cfg, ev, **kw):
    zmlib.append_event(cfg=cfg, actor="script", event=ev, tool="ledger.py", **kw)


def approve_text(aid):
    return f"ask the user to type: approve {aid}   (or run in their terminal: python3 approve.py grant {aid})"


# ----------------------------------------------------------------------------- commands

def cmd_init(a, cfg):
    slug = zmlib.slugify(a.endpoint)
    d = zmlib.endpoint_dir(a.service, slug, cfg)
    if (d / "manifest.json").exists():
        raise Fail(f"manifest already exists for {a.service}/{slug}; use activate", zmlib.EXIT_USAGE)
    style = a.style or ((cfg.get("services") or {}).get(a.service) or {}).get("style") or "in-place"
    base_sha = git(zmlib.app_repo(cfg), "rev-parse", cfg.get("base_ref") or "HEAD")
    man = {"service": a.service, "endpoint": a.endpoint,
           "controller": {"file": a.controller_file, "method": a.controller_method},
           "style": style, "phase": "planned", "base_sha": base_sha,
           "allow_paths": [], "allow_globs": [], "service_classes": {}, "controller_switch": False,
           "deviations": [], "evidence": [], "side_effects": [],
           "history": [{"ts": zmlib.iso(), "from": None, "to": "planned", "check": "init"}]}
    for sub in ("evidence", "reports"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    save(cfg, a.service, slug, man)
    zmlib.write_json_atomic(zmlib.ledger_root(cfg) / "active.json", {"service": a.service, "endpoint": slug})
    event(cfg, "ledger_init", endpoint=f"{a.service}/{slug}")
    return f"initialised and activated {a.service}/{slug} (phase planned, base {base_sha[:10] or 'unknown'})"


def cmd_activate(a, cfg):
    slug = zmlib.slugify(a.slug)
    zmlib.read_manifest(a.service, slug, cfg)
    zmlib.write_json_atomic(zmlib.ledger_root(cfg) / "active.json", {"service": a.service, "endpoint": slug})
    event(cfg, "ledger_activate", endpoint=f"{a.service}/{slug}")
    return f"active endpoint: {a.service}/{slug}"


def summary(man):
    return {"service": man.get("service"), "endpoint": man.get("endpoint"), "phase": man.get("phase"),
            "style": man.get("style"), "allow_paths": len(man.get("allow_paths") or []),
            "allow_globs": len(man.get("allow_globs") or []),
            "service_classes": len(man.get("service_classes") or {}),
            "evidence": len(man.get("evidence") or []),
            "open_deviations": [d["id"] for d in man.get("deviations") or [] if d.get("status") == "proposed"]}


def cmd_status(a, cfg):
    rows = []
    if a.all:
        root = zmlib.ledger_root(cfg) / "endpoints"
        for p in sorted(root.glob("*/*/manifest.json")) if root.is_dir() else []:
            man = zmlib.read_json(p, {})
            rows.append(summary(man))
    else:
        svc, slug, man = require_active(cfg)
        rows.append(summary(man))
    pending = zmlib.list_approvals("pending", cfg)
    granted = [x for x in zmlib.list_approvals("granted", cfg) if zmlib.approval_valid(x)]
    if a.json:
        return {"endpoints": rows, "pending": pending, "granted": granted}
    out = [f"{r['service']}/{zmlib.slugify(r['endpoint'] or '')}: phase {r['phase']}, paths {r['allow_paths']}, "
           f"globs {r['allow_globs']}, classes {r['service_classes']}, evidence {r['evidence']}"
           + (f", open deviations {','.join(r['open_deviations'])}" if r["open_deviations"] else "") for r in rows]
    out.append(f"approvals: {len(pending)} pending, {len(granted)} granted")
    for x in pending[:10]:
        out.append(f"  pending {x['id']} {x['class']} {x.get('env') or ''} - {x.get('summary', '')}")
    return "\n".join(out)


def has_evidence(man, kind, level=None):
    return any(e.get("kind") == kind and (level is None or e.get("level") == level) for e in man.get("evidence") or [])


def tests_waived(man):
    """True when the user approved a deviation that waives unit tests for this endpoint."""
    return any(x.get("status") == "approved" and str(x.get("summary", "")).lower().startswith("tests waived")
               for x in man.get("deviations") or [])


def recorded_audit(man):
    """A VERIFIED check/audit evidence entry citing audit_diff, recorded since the last phase change."""
    hist = man.get("history") or []
    since = zmlib.parse_iso(hist[-1].get("ts")) if hist else None
    for e in man.get("evidence") or []:
        if e.get("kind") in ("check", "audit") and e.get("level") == "VERIFIED" \
                and "audit_diff" in str(e.get("source", "")) + str(e.get("claim", "")):
            ts = zmlib.parse_iso(e.get("ts"))
            if since is None or (ts is not None and ts >= since):
                return True
    return False


def run_audit(cfg, svc, slug, man):
    if not os.path.exists(AUDIT_SCRIPT):
        raise Fail("audit_diff.py not found; cannot verify the implemented phase", zmlib.EXIT_ENV)
    r = subprocess.run([sys.executable, "-I", AUDIT_SCRIPT, "--endpoint", f"{svc}/{slug}"],
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        tail = "\n".join((r.stdout or r.stderr).splitlines()[-15:])
        raise Fail(f"implemented requires audit_diff.py --endpoint exit 0 (got {r.returncode}):\n{tail}")
    head = git(zmlib.app_repo(cfg), "rev-parse", "HEAD")
    man.setdefault("evidence", []).append({"ts": zmlib.iso(), "claim": "audit_diff.py --endpoint exit 0",
                                           "level": "VERIFIED", "kind": "audit",
                                           "source": f"audit_diff.py@{head[:12] or 'unknown'}"})


def check_transition(cfg, svc, slug, man, target, reason):
    cur = man.get("phase")
    if target not in PHASES + list(VALIDATED) + list(SIDE):
        raise Fail(f"unknown phase {target}", zmlib.EXIT_USAGE)
    if cur in TERMINAL:
        raise Fail(f"phase {cur} is terminal")
    if target in SIDE:
        if not reason:
            raise Fail(f"{target} needs --reason", zmlib.EXIT_USAGE)
        return
    if cur in SIDE:
        resume_from = last_main_phase(man)
        if phase_index(target) > phase_index(resume_from) + 1:
            raise Fail(f"from {cur} resume at {resume_from} or its next phase")
        ref = resume_from
    else:
        ref = cur
    ti, ci = phase_index(target), phase_index(ref)
    if ti > ci + 1 or (ti == ci and target == ref and cur not in SIDE):
        raise Fail(f"strict order: {cur} -> {target} not allowed (next: "
                   f"{'validated|validated:unit-only' if ref == 'implemented' else PHASES[min(ci + 1, len(PHASES) - 1)]})")
    if ti < ci and not reason:
        raise Fail("moving back a phase needs --reason", zmlib.EXIT_USAGE)
    d = zmlib.endpoint_dir(svc, slug, cfg)
    if target in VALIDATED + ("reviewed", "pr"):
        # Pilot 1 (reviewer F1): code implemented two deviations nobody had decided on yet.
        undecided = [x.get("id") for x in man.get("deviations", []) if x.get("status") == "proposed"]
        if undecided:
            raise Fail(f"{target} requires every deviation decided; still proposed: {', '.join(undecided)} "
                       "(set-deviation <id> approved|rejected needs a scope approval)")
    if target == "validated" and not has_evidence(man, "unit-tests") and not tests_waived(man):
        # Pilot 1 (reviewer F5): skipping unit tests is the user's decision, not an ASSUMPTION.
        raise Fail("validated requires evidence kind unit-tests, or an approved deviation whose summary "
                   "starts with 'tests waived' (add-deviation, then set-deviation <id> approved)")
    if target == "traced":
        sheet = d / "behavior-sheet.md"
        if not sheet.exists() or not sheet.read_text().strip():
            raise Fail("traced requires a non-empty behavior-sheet.md")
    elif target == "implemented":
        if not recorded_audit(man):
            run_audit(cfg, svc, slug, man)
    elif target == "validated":
        if not has_evidence(man, "replay", "VERIFIED"):
            raise Fail("validated requires evidence kind replay with level VERIFIED")
    elif target == "validated:unit-only":
        if not reason:
            raise Fail("validated:unit-only needs --reason", zmlib.EXIT_USAGE)
        if not has_evidence(man, "unit-tests"):
            raise Fail("validated:unit-only requires evidence kind unit-tests")
        key = f"{svc}/{slug}"
        replay_ok = [x for st in ("granted", "used") for x in zmlib.list_approvals(st, cfg)
                     if x.get("class") == "net_read" and x.get("endpoint") == key]
        if replay_ok and not man.get("has_write_paths"):
            raise Fail("validated:unit-only only when the endpoint has write paths or no live replay was "
                       "approved; a net_read approval exists, so record a replay")
    elif target == "reviewed":
        if not has_evidence(man, "review"):
            raise Fail("reviewed requires evidence kind review")
    elif target == "pr":
        if ref != "reviewed":
            raise Fail("pr requires phase reviewed")


def cmd_set_phase(a, cfg):
    svc, slug, man = require_active(cfg)
    cur = man.get("phase")
    check_transition(cfg, svc, slug, man, a.phase, a.reason)
    man["phase"] = a.phase
    man.setdefault("history", []).append({"ts": zmlib.iso(), "from": cur, "to": a.phase,
                                          "check": "ok", **({"reason": a.reason} if a.reason else {})})
    save(cfg, svc, slug, man)
    event(cfg, "set_phase", decision="allow", detail=f"{cur}->{a.phase}")
    return f"{svc}/{slug}: {cur} -> {a.phase}"


ATTACH_TARGETS = {"behavior-sheet": "behavior-sheet.md", "feasibility": "reports/feasibility.md",
                  "final": "reports/final.md"}


def attach_file(cfg, svc, slug, kind, src):
    try:
        data = open(src, "rb").read()
    except OSError as e:
        raise Fail(f"cannot read {src}: {e.__class__.__name__}", zmlib.EXIT_USAGE)
    if not data.strip():
        raise Fail(f"{src} is empty")
    dest = zmlib.endpoint_dir(svc, slug, cfg) / ATTACH_TARGETS[kind]
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest)
    return hashlib.sha256(data).hexdigest(), ATTACH_TARGETS[kind]


def cmd_attach(a, cfg):
    svc, slug, man = require_active(cfg)
    sha, rel = attach_file(cfg, svc, slug, a.kind, a.file)
    man.setdefault("evidence", []).append({"ts": zmlib.iso(), "claim": f"{a.kind} attached", "level": "VERIFIED",
                                           "kind": "trace" if a.kind == "behavior-sheet" else "check",
                                           "source": f"{rel}#{sha}", "sha256": sha})
    save(cfg, svc, slug, man)
    event(cfg, "attach", detail=f"kind={a.kind}")
    return f"{a.kind} attached at {rel} (sha256 {sha[:12]})"


def cmd_add_evidence(a, cfg):
    svc, slug, man = require_active(cfg)
    entry = {"ts": zmlib.iso(), "claim": a.claim, "level": a.level, "kind": a.kind, "source": a.source}
    sheet_exists = os.path.exists(zmlib.endpoint_dir(svc, slug, cfg) / "behavior-sheet.md")
    if a.file and a.kind == "trace" and ("behavior" in os.path.basename(a.file).lower() or not sheet_exists):
        sha, rel = attach_file(cfg, svc, slug, "behavior-sheet", a.file)
        entry["sha256"] = sha
        entry["source"] = (a.source + " | " if a.source else "") + f"{rel}#{sha}"
    elif a.file:
        data = open(a.file, "rb").read()
        sha = hashlib.sha256(data).hexdigest()
        dest_dir = zmlib.endpoint_dir(svc, slug, cfg) / "evidence"
        dest_dir.mkdir(parents=True, exist_ok=True)
        name = f"{sha[:8]}-{os.path.basename(a.file)}"
        shutil.copyfile(a.file, dest_dir / name)
        entry["sha256"] = sha
        entry["source"] = (a.source + " | " if a.source else "") + f"evidence/{name}#{sha}"
    man.setdefault("evidence", []).append(entry)
    save(cfg, svc, slug, man)
    event(cfg, "add_evidence", detail=f"kind={a.kind} level={a.level}")
    return f"evidence #{len(man['evidence'])} recorded ({a.kind}, {a.level})"


def cmd_add_deviation(a, cfg):
    svc, slug, man = require_active(cfg)
    devs = man.setdefault("deviations", [])
    did = a.id or f"D{len(devs) + 1}"
    if any(d["id"] == did for d in devs):
        raise Fail(f"deviation {did} exists", zmlib.EXIT_USAGE)
    devs.append({"id": did, "summary": a.summary, "status": "proposed"})
    save(cfg, svc, slug, man)
    event(cfg, "add_deviation", detail=f"id={did}")
    return f"deviation {did} proposed"


def cmd_set_deviation(a, cfg):
    svc, slug, man = require_active(cfg)
    dev = next((d for d in man.get("deviations") or [] if d["id"] == a.id), None)
    if not dev:
        raise Fail(f"no deviation {a.id}", zmlib.EXIT_USAGE)
    if a.status in ("approved", "rejected"):
        h = hashlib.sha256(f"deviation\0{svc}/{slug}\0{a.id}\0{a.status}".encode()).hexdigest()
        try:
            zmlib.require_approval("scope", action_hash=h, consume=True, cfg=cfg)
        except zmlib.ApprovalMissing:
            p = zmlib.create_pending("scope", action_hash=h, cfg=cfg, dedupe=True,
                                     summary=f"deviation {a.id} -> {a.status}: {dev['summary']}")
            raise Fail(f"needs approval scope {p['id']}; {approve_text(p['id'])}; then rerun", zmlib.EXIT_APPROVAL)
    dev["status"] = a.status
    save(cfg, svc, slug, man)
    event(cfg, "set_deviation", detail=f"id={a.id} status={a.status}")
    return f"deviation {a.id}: {a.status}"


def proposal_hash(prop):
    return hashlib.sha256(json.dumps(prop, sort_keys=True).encode()).hexdigest()


def cmd_propose_scope(a, cfg):
    svc, slug, man = require_active(cfg)
    try:
        prop = json.load(open(a.json_file))
    except (OSError, ValueError) as e:
        raise Fail(f"cannot read proposal: {e}", zmlib.EXIT_USAGE)
    unknown = [k for k in prop if k not in SCOPE_KEYS]
    if unknown or not isinstance(prop, dict):
        raise Fail(f"proposal keys must be among {SCOPE_KEYS}; unknown {unknown}", zmlib.EXIT_USAGE)
    if not isinstance(prop.get("allow_paths", []), list) or not isinstance(prop.get("allow_globs", []), list) \
            or not isinstance(prop.get("service_classes", {}), dict):
        raise Fail("allow_paths/allow_globs must be lists, service_classes an object", zmlib.EXIT_USAGE)
    for g in list(prop.get("allow_paths", [])) + list(prop.get("allow_globs", [])) + list(prop.get("service_classes", {})):
        tier, rule = zmlib.classify_path(g.replace("**", "x").replace("*", "x"), None, cfg)
        if tier == "deny" or g.startswith("/") or ".." in g.split("/"):
            raise Fail(f"proposal entry {g} is not allowed ({rule})", zmlib.EXIT_USAGE)
    s = (f"scope: {len(prop.get('allow_paths', []))} paths, {len(prop.get('allow_globs', []))} globs, "
         f"{len(prop.get('service_classes', {}))} service classes, controller_switch={bool(prop.get('controller_switch'))}")
    p = zmlib.create_pending("scope", action_hash=proposal_hash(prop), summary=s, cfg=cfg,
                             extra={"proposal": prop})
    event(cfg, "propose_scope", detail=f"id={p['id']}")
    lines = [f"pending scope approval {p['id']}: {s}"]
    lines += [f"  path  {x}" for x in prop.get("allow_paths", [])]
    lines += [f"  glob  {x}" for x in prop.get("allow_globs", [])]
    for f, v in prop.get("service_classes", {}).items():
        lines.append(f"  class {f} methods={v.get('allowed_methods')} new={v.get('allow_new_methods')}")
    lines.append(f"then: ledger.py apply-scope {p['id']}.  {approve_text(p['id'])}")
    return "\n".join(lines)


def cmd_apply_scope(a, cfg):
    svc, slug, man = require_active(cfg)
    rec = next((x for x in zmlib.list_approvals("granted", cfg) if x.get("id") == a.id), None)
    if not rec or "proposal" not in rec:
        raise Fail(f"no granted scope proposal {a.id}; {approve_text(a.id)}", zmlib.EXIT_APPROVAL)
    if rec.get("action_hash") != proposal_hash(rec["proposal"]):
        raise Fail("proposal hash mismatch; refusing", zmlib.EXIT_APPROVAL)
    try:
        zmlib.require_approval("scope", action_hash=rec["action_hash"], approval_id=a.id, consume=True, cfg=cfg)
    except zmlib.ApprovalMissing as e:
        raise Fail(str(e), zmlib.EXIT_APPROVAL)
    prop = rec["proposal"]
    for k in SCOPE_KEYS:
        if k in prop:
            man[k] = prop[k]
    man.setdefault("history", []).append({"ts": zmlib.iso(), "from": man.get("phase"), "to": man.get("phase"),
                                          "check": f"scope applied ({a.id})"})
    save(cfg, svc, slug, man)
    event(cfg, "apply_scope", decision="allow", detail=f"id={a.id}")
    return f"scope {a.id} applied to {svc}/{slug}"


def cmd_request_approval(a, cfg):
    if a.cls not in zmlib.APPROVAL_CLASSES:
        raise Fail(f"class must be one of {', '.join(zmlib.APPROVAL_CLASSES)}", zmlib.EXIT_USAGE)
    if a.cls == "scope":
        raise Fail("scope approvals come from propose-scope or set-deviation", zmlib.EXIT_USAGE)
    p = zmlib.create_pending(a.cls, env=a.env, action_hash=a.action_hash, summary=a.summary or "", cfg=cfg,
                             session_id=os.environ.get("ZMIG_SESSION_ID"), dedupe=True)
    event(cfg, "request_approval", rule=a.cls, detail=f"id={p['id']}")
    return f"pending approval {p['id']} ({a.cls}{', env ' + a.env if a.env else ''}): {p['summary']}\n{approve_text(p['id'])}"


def cmd_record_side_effect(a, cfg):
    svc, slug, man = require_active(cfg)
    man.setdefault("side_effects", []).append({"ts": zmlib.iso(), "env": a.env, "what": a.what,
                                               "ids": [x for x in (a.ids or "").split(",") if x],
                                               "cleanup": a.cleanup})
    save(cfg, svc, slug, man)
    event(cfg, "side_effect", detail=f"env={a.env}")
    return f"side effect recorded ({len(man['side_effects'])} total)"


def cmd_resume(a, cfg):
    svc, slug, man = require_active(cfg)
    repo = zmlib.app_repo(cfg)
    phase = man.get("phase")
    base_now = git(repo, "rev-parse", cfg.get("base_ref") or "HEAD")
    base = man.get("base_sha") or ""
    head = git(repo, "rev-parse", "HEAD")
    lines = [f"{svc}/{slug}: phase {phase}", f"next: {NEXT_STEP.get(phase, 'resolve the side state, then set-phase')}"]
    if base and base_now and base != base_now:
        lines.append(f"base {cfg.get('base_ref')} moved {base[:10]} -> {base_now[:10]}: fetch and rebase before continuing")
    elif not base_now:
        lines.append(f"base ref {cfg.get('base_ref')} not available locally (git fetch)")
    if base and head and subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", base, "HEAD"],
                                        capture_output=True).returncode != 0:
        lines.append("recorded base is not an ancestor of HEAD")
    open_dev = [d["id"] for d in man.get("deviations") or [] if d.get("status") == "proposed"]
    if open_dev:
        lines.append(f"open deviations: {', '.join(open_dev)}")
    return "\n".join(lines)


# ----------------------------------------------------------------------------- main

def build_parser():
    ap = argparse.ArgumentParser(prog="ledger.py", description=__doc__.split("\n")[0])
    ap.add_argument("--json", action="store_true", help="machine-readable output")
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("init")
    p.add_argument("service")
    p.add_argument("endpoint", help='"METHOD /path"')
    p.add_argument("--controller-file", required=True)
    p.add_argument("--controller-method", required=True)
    p.add_argument("--style", choices=["parallel", "in-place"])
    p = sp.add_parser("activate")
    p.add_argument("service")
    p.add_argument("slug")
    p = sp.add_parser("status")
    p.add_argument("--all", action="store_true")
    p.add_argument("--json", action="store_true", dest="json_sub")
    p = sp.add_parser("set-phase")
    p.add_argument("phase")
    p.add_argument("--reason")
    p = sp.add_parser("add-evidence")
    p.add_argument("--claim", required=True)
    p.add_argument("--level", required=True, choices=["VERIFIED", "ASSUMPTION"])
    p.add_argument("--source", default="")
    p.add_argument("--kind", default="check", choices=["replay", "unit-tests", "review", "check", "trace"])
    p.add_argument("--file")
    p = sp.add_parser("add-deviation")
    p.add_argument("--summary", required=True)
    p.add_argument("--id")
    p = sp.add_parser("set-deviation")
    p.add_argument("id")
    p.add_argument("status", choices=["proposed", "approved", "rejected"])
    p = sp.add_parser("propose-scope")
    p.add_argument("--json-file", required=True)
    p = sp.add_parser("apply-scope")
    p.add_argument("id")
    p = sp.add_parser("request-approval")
    p.add_argument("cls", metavar="class")
    p.add_argument("--env")
    p.add_argument("--summary")
    p.add_argument("--action-hash")
    p = sp.add_parser("record-side-effect")
    p.add_argument("--env", required=True)
    p.add_argument("--what", required=True)
    p.add_argument("--ids")
    p.add_argument("--cleanup", required=True)
    sp.add_parser("resume")
    p = sp.add_parser("attach")
    p.add_argument("--kind", required=True, choices=sorted(ATTACH_TARGETS))
    p.add_argument("--file", required=True)
    return ap


COMMANDS = {"init": cmd_init, "activate": cmd_activate, "status": cmd_status, "set-phase": cmd_set_phase,
            "add-evidence": cmd_add_evidence, "add-deviation": cmd_add_deviation,
            "set-deviation": cmd_set_deviation, "propose-scope": cmd_propose_scope,
            "apply-scope": cmd_apply_scope, "request-approval": cmd_request_approval,
            "record-side-effect": cmd_record_side_effect, "resume": cmd_resume, "attach": cmd_attach}


def main(argv=None):
    a = build_parser().parse_args(argv)
    a.json = a.json or getattr(a, "json_sub", False)
    try:
        cfg = zmlib.load_config()
    except zmlib.ConfigMissing as e:
        return e.code
    try:
        out = COMMANDS[a.cmd](a, cfg)
    except Fail as e:
        if a.json:
            print(json.dumps({"ok": False, "error": str(e)}))
        else:
            print(f"ledger: {e}", file=sys.stderr)
        return e.code
    except FileNotFoundError as e:
        print(f"ledger: not found: {e}", file=sys.stderr)
        return zmlib.EXIT_USAGE
    if a.json:
        print(json.dumps(out if isinstance(out, dict) else {"ok": True, "message": out}, indent=2, default=str))
    else:
        print(out if isinstance(out, str) else json.dumps(out, indent=2, default=str))
    return zmlib.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
