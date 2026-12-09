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
VALIDATED = ("validated", "validated:unit-only", "validated:dev-mutation", "validated:endpoint-parity",
             "validated:parity-waived")
SIDE = ("hold:decision", "blocked:db", "blocked:approval-required", "blocked:cleanup-not-defined",
        "failed", "rejected", "superseded")
CLOSED = "closed:no-change"   # v0.7.0: keep-function unit whose in-scope paths already call the function
CLOSED_LABEL = "PostgreSQL-backed (approved exception)"
TERMINAL = ("rejected", "superseded", "done", CLOSED)
SCOPE_KEYS = ("allow_paths", "allow_globs", "service_classes", "controller_switch", "mutation_fields",
              "local_test_pom", "local_test_sources")
PATH_SCOPE_KEYS = ("allow_paths", "allow_globs", "service_classes")
EVIDENCE_KINDS = ["replay", "unit-tests", "review", "check", "trace", "static", "dev-mutation",
                  "endpoint-baseline", "endpoint-parity", "exception", "no-change"]
CLASSIFICATION = {
    "operation": ("query", "mutation", "mixed"),
    "write_kind": ("none", "single-step", "multi-step"),
    "write_mechanism": ("none", "crud-mutation", "function-mutation", "reimplemented"),
    "trigger_side_effects": ("yes", "no", "unknown"),
    "schema_mapping": ("existing", "needs-investigation"),
}
NEXT_STEP = {
    "planned": "trace legacy behaviour (analyze skill), write behavior-sheet.md, then set-phase traced",
    "traced": "map to the live schema (introspect.py), propose scope, then set-phase mapped",
    "mapped": "implement within the manifest scope, then set-phase implemented (runs audit_diff.py)",
    "implemented": "run static checks and unit tests, then record the replay, endpoint parity, or approved waiver",
    "validated": "run the migration-reviewer agent, add-evidence --kind review, then set-phase reviewed",
    "validated:unit-only": "run the migration-reviewer agent, add-evidence --kind review, then set-phase reviewed",
    "validated:dev-mutation": "run the migration-reviewer agent, add-evidence --kind review, then set-phase reviewed",
    "validated:endpoint-parity": "run the migration-reviewer agent, add-evidence --kind review, then set-phase reviewed",
    "validated:parity-waived": "review the current diff and document the lead's waiver and outstanding live parity",
    "blocked:approval-required": "summarize pending actions with approval-plan and request the missing grants",
    "blocked:cleanup-not-defined": "prepare equivalent fixtures or confirm a restore owner and the current cleanup plan",
    "failed": "record the cause, fix within scope, then move back to implemented with --reason",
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

def read_csv_row(path, row):
    import csv
    try:
        with open(path, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
    except OSError as e:
        raise Fail(f"cannot read CSV: {e}", zmlib.EXIT_USAGE)
    if not 1 <= row <= len(rows):
        raise Fail(f"--row must be 1..{len(rows)}", zmlib.EXIT_USAGE)
    r = {k.strip().lower(): (v or "").strip() for k, v in rows[row - 1].items() if k}
    if not r.get("function"):
        raise Fail("CSV row needs a 'function' column (optional: signature, service, assignee, task)",
                   zmlib.EXIT_USAGE)
    return r


def unit_from_args(a):
    """(kind, id, slug, extra) for the start input. REST endpoints are one kind among several."""
    starts = [x for x in ("endpoint", "function", "gql_field", "document", "method", "csv") if getattr(a, x, None)]
    if len(starts) != 1:
        raise Fail('give exactly one start: "<METHOD path>" | --function | --gql-field | --document | '
                   '--method | --csv (with --row)', zmlib.EXIT_USAGE)
    kind = starts[0]
    extra = {}
    if kind == "csv":
        r = read_csv_row(a.csv, a.row or 1)
        a.function, a.signature = r["function"], a.signature or r.get("signature") or None
        extra["task"] = {k: r[k] for k in ("assignee", "task", "service") if r.get(k)}
        kind = "function"
    if kind == "endpoint":
        return "endpoint", a.endpoint, zmlib.slugify(a.endpoint), extra
    if kind == "function":
        name = a.function.split("(")[0].split(".")[-1]
        extra["function"] = {"name": name, "signature": a.signature or None}
        return "function", f"fn:{name}" + (f"({a.signature})" if a.signature else ""), zmlib.slugify("fn " + name), extra
    if kind == "gql_field":
        return "gql-field", f"gql:{a.gql_field}", zmlib.slugify("gql " + a.gql_field), extra
    if kind == "document":
        return "document", f"doc:{a.document}", zmlib.slugify("doc " + a.document), extra
    return "service-method", f"method:{a.method}", zmlib.slugify("method " + a.method.replace("#", " ")), extra


def cmd_init(a, cfg):
    kind, uid, slug, extra = unit_from_args(a)
    d = zmlib.endpoint_dir(a.service, slug, cfg)
    if (d / "manifest.json").exists():
        raise Fail(f"manifest already exists for {a.service}/{slug}; use activate", zmlib.EXIT_USAGE)
    style = a.style or ((cfg.get("services") or {}).get(a.service) or {}).get("style") or "in-place"
    base_sha = git(zmlib.app_repo(cfg), "rev-parse", cfg.get("base_ref") or "HEAD")
    controller = ({"file": a.controller_file, "method": a.controller_method}
                  if (a.controller_file or a.controller_method) else None)
    man = {"service": a.service, "unit": {"kind": kind, "id": uid},
           "endpoint": a.endpoint if kind == "endpoint" else None,
           "controller": controller,
           "style": style, "phase": "planned", "base_sha": base_sha,
           **extra,
           **({"strategy": {"decision": "undecided"}} if kind == "function" else {}),
           "allow_paths": [], "allow_globs": [], "service_classes": {}, "controller_switch": False,
           "deviations": [], "evidence": [], "side_effects": [],
           "history": [{"ts": zmlib.iso(), "from": None, "to": "planned", "check": "init"}]}
    for sub in ("evidence", "reports"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    save(cfg, a.service, slug, man)
    zmlib.write_json_atomic(zmlib.ledger_root(cfg) / "active.json", {"service": a.service, "endpoint": slug})
    event(cfg, "ledger_init", endpoint=f"{a.service}/{slug}", detail=f"unit={kind}")
    return (f"initialised and activated {a.service}/{slug} ({kind} {uid}; phase planned, base "
            f"{base_sha[:10] or 'unknown'})" + ("; next: trace_callers.py, then set-invocation" if kind != "endpoint" else ""))


def cmd_activate(a, cfg):
    slug = zmlib.slugify(a.slug)
    zmlib.read_manifest(a.service, slug, cfg)
    zmlib.write_json_atomic(zmlib.ledger_root(cfg) / "active.json", {"service": a.service, "endpoint": slug})
    event(cfg, "ledger_activate", endpoint=f"{a.service}/{slug}")
    return f"active endpoint: {a.service}/{slug}"


def operation(man):
    """query | mutation | mixed; unclassified endpoints count as query (backward compatible)."""
    return ((man.get("classification") or {}).get("operation")) or "query"


def validation_level(man):
    """Highest validation level reached, from evidence (query and mutation levels differ)."""
    op = operation(man)
    base = has_evidence(man, "static", "VERIFIED") and has_evidence(man, "unit-tests", "VERIFIED")
    if base and has_evidence(man, "endpoint-parity", "VERIFIED") and not zmlib.parity_missing(man):
        return "endpoint-parity"
    if base and zmlib.parity_waiver(man) and any(
        entry.get("to") == "validated:parity-waived" for entry in man.get("history") or []
    ):
        return "parity-waived"
    if op != "query" and base and has_evidence(man, "dev-mutation", "VERIFIED"):
        return "dev-mutation"  # levels build on each other: live evidence alone is not a level
    if op == "query" and has_evidence(man, "replay", "VERIFIED"):
        return "replay"
    if has_evidence(man, "unit-tests", "VERIFIED") and (op == "query" or has_evidence(man, "static", "VERIFIED")):
        return "unit-only"
    if has_evidence(man, "static", "VERIFIED"):
        return "static"
    return "not-validated"


def unit_of(man):
    """Unit kind/id; manifests from before v0.4.0 are endpoint units."""
    return man.get("unit") or {"kind": "endpoint", "id": man.get("endpoint")}


def function_backed_paths(man):
    """Invocation paths that call a database function field through PostGraphile (logic still in PostgreSQL)."""
    inv = man.get("invocation") or {}
    return [p["id"] for p in inv.get("paths") or [] if p.get("function_backed") and not p.get("possibly_dead")]


def uses_db_function(man):
    inv = man.get("invocation") or {}
    return bool(man.get("function") or (man.get("classification") or {}).get("db_functions")
                or unit_of(man)["kind"] == "function"
                or inv.get("status") == "function-backed" or function_backed_paths(man))


def summary(man):
    inv = man.get("invocation") or {}
    return {"service": man.get("service"), "endpoint": man.get("endpoint"), "phase": man.get("phase"),
            "unit": unit_of(man), "strategy": (man.get("strategy") or {}).get("decision"),
            "invocation": {"overall_entry": inv.get("overall_entry"), "status": inv.get("status"),
                           "paths": len(inv.get("paths") or []), "in_scope": man.get("paths_in_scope") or [],
                           "function_backed": function_backed_paths(man)},
            "operation": operation(man), "validation_level": validation_level(man),
            "endpoint_parity": {"status": zmlib.parity_status(man), "scenarios": zmlib.parity_scenarios(man),
                                "baseline_missing": zmlib.baseline_missing(man) if zmlib.parity_status(man) == "required" else [],
                                "parity_missing": zmlib.parity_missing(man) if zmlib.parity_status(man) == "required" else [],
                                "waiver": zmlib.parity_waiver(man)},
            "classified": bool(man.get("classification")),
            "style": man.get("style"), "allow_paths": len(man.get("allow_paths") or []),
            "allow_globs": len(man.get("allow_globs") or []),
            "service_classes": len(man.get("service_classes") or {}),
            "evidence": len(man.get("evidence") or []),
            "open_deviations": [d["id"] for d in man.get("deviations") or [] if d.get("status") == "proposed"],
            "outcome": outcome_of(man)}


def outcome_of(man):
    """Completion category: java-migrated (done) | postgresql-backed-exception (closed:no-change) |
    rejected | superseded | open. A closed:no-change unit is never counted as Java-migrated."""
    ph = man.get("phase")
    return {"done": "java-migrated", CLOSED: "postgresql-backed-exception", "rejected": "rejected",
            "superseded": "superseded"}.get(ph, "open")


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
    grants = zmlib.list_approvals("granted", cfg)
    granted = [x for x in grants if zmlib.approval_valid(x)]
    expired = [x for x in grants if not zmlib.approval_valid(x)]
    if a.json:
        return {"endpoints": rows, "pending": pending, "granted": granted, "expired": expired}
    out = []
    for r in rows:
        u, inv = r["unit"], r["invocation"]
        waiver = r["endpoint_parity"].get("waiver")
        out.append(f"{r['service']}/{zmlib.slugify(r['endpoint'] or '') if u['kind'] == 'endpoint' else ''}"
                   f"{'' if u['kind'] == 'endpoint' else u['id']}: phase {r['phase']}"
                   + (f" — {CLOSED_LABEL}, no Java reimplementation" if r["phase"] == CLOSED else "") + ", "
                   f"{r['operation']}{'' if r['classified'] else ' (unclassified)'}, validation {r['validation_level']}, "
                   f"paths {r['allow_paths']}, "
                   f"globs {r['allow_globs']}, classes {r['service_classes']}, evidence {r['evidence']}"
                   + (f", open deviations {','.join(r['open_deviations'])}" if r["open_deviations"] else "")
                   + (f", strategy {r['strategy']}" if r["strategy"] else "")
                   + (f", endpoint parity {r['endpoint_parity']['status']}"
                      + (f" (baseline missing {','.join(r['endpoint_parity']['baseline_missing'])})"
                         if r["endpoint_parity"]["baseline_missing"] else "")
                      if r["endpoint_parity"]["status"] != "not-required" else "")
                   + (f", invocation {inv['overall_entry']}/{inv['status']} ({inv['paths']} paths, in scope "
                      f"{','.join(inv['in_scope']) or '-'}"
                      + (f", function-backed {','.join(inv['function_backed'])}" if inv["function_backed"] else "")
                      + ")" if inv["overall_entry"] else ""))
        if waiver:
            out.append(f"  Live HTTP parity waiver recorded for {waiver['lead']} ({waiver['source']}): {waiver['reason']}")
    if a.all:
        cnt = {}
        for r in rows:
            cnt[r["outcome"]] = cnt.get(r["outcome"], 0) + 1
        out.append(f"completion: java-migrated {cnt.get('java-migrated', 0)} · {CLOSED_LABEL} "
                   f"{cnt.get('postgresql-backed-exception', 0)} (not Java-migrated) · rejected "
                   f"{cnt.get('rejected', 0)} · superseded {cnt.get('superseded', 0)} · open {cnt.get('open', 0)}")
    out.append(f"approvals: {len(pending)} pending, {len(granted)} granted"
               + (f", {len(expired)} expired" if expired else ""))
    for x in pending[:10]:
        out.append(f"  pending {x['id']} {x['class']} {x.get('env') or ''} - {x.get('summary', '')}")
    return "\n".join(out)


def has_evidence(man, kind, level=None):
    return any(e.get("kind") == kind and (level is None or e.get("level") == level) for e in man.get("evidence") or [])


def tests_waived(man):
    """True when the user approved a deviation that waives unit tests for this endpoint."""
    return any(x.get("status") == "approved" and str(x.get("summary", "")).lower().startswith("tests waived")
               for x in man.get("deviations") or [])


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
    if target not in PHASES + list(VALIDATED) + list(SIDE) + [CLOSED]:
        raise Fail(f"unknown phase {target}", zmlib.EXIT_USAGE)
    if cur in TERMINAL:
        raise Fail(f"phase {cur} is terminal")
    if target == CLOSED:
        # not a step in mapped -> implemented -> validated -> reviewed -> pr: a separate terminal state
        blockers = closure_blockers(cfg, man)
        if blockers:
            raise Fail("closed:no-change refused:\n- " + "\n- ".join(blockers))
        return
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
                   f"{'|'.join(VALIDATED) if ref == 'implemented' else PHASES[min(ci + 1, len(PHASES) - 1)]})")
    if ti < ci and not reason:
        raise Fail("moving back a phase needs --reason", zmlib.EXIT_USAGE)
    d = zmlib.endpoint_dir(svc, slug, cfg)
    if target in VALIDATED + ("reviewed", "pr"):
        # Pilot 1 (reviewer F1): code implemented two deviations nobody had decided on yet.
        undecided = [x.get("id") for x in man.get("deviations", []) if x.get("status") == "proposed"]
        if undecided:
            raise Fail(f"{target} requires every deviation decided; still proposed: {', '.join(undecided)} "
                       "(set-deviation <id> approved|rejected needs a scope approval)")
    op = operation(man)
    pst = zmlib.parity_status(man)
    if target == "validated" and op != "query":
        raise Fail(f"{op} endpoints use validated:endpoint-parity (REST write path in scope) or "
                   "validated:unit-only / validated:dev-mutation; a query replay alone proves nothing about writes")
    if target == "validated:dev-mutation" and op == "query":
        raise Fail("validated:dev-mutation is only for mutation or mixed endpoints (classify first)")
    if target in ("validated:unit-only", "validated:dev-mutation") and pst == "not-applicable-unapproved":
        raise Fail("write validation requires an approved endpoint parity not applicable deviation")
    if target in ("validated:unit-only", "validated:dev-mutation") and pst == "required":
        raise Fail(f"{target} refused: this write unit has a REST path in scope, so post-migration endpoint parity "
                   "is required (validated:endpoint-parity); unit tests and direct GraphQL mutation tests do not "
                   "substitute for the endpoint comparison")
    if target == "validated:parity-waived":
        if pst != "required" or not zmlib.parity_waiver(man):
            raise Fail("validated:parity-waived requires a recorded endpoint parity waiver for the current scope")
        missing = [kind for kind in ("static", "unit-tests") if not has_evidence(man, kind, "VERIFIED")]
        if op == "mixed" and not has_evidence(man, "replay", "VERIFIED"):
            missing.append("replay (read part of a mixed endpoint)")
        if missing:
            raise Fail("validated:parity-waived requires " + ", ".join(missing))
        run_audit(cfg, svc, slug, man)
    if target == "validated:endpoint-parity":
        if pst != "required":
            raise Fail(f"validated:endpoint-parity is for write units with a REST path in scope (status {pst})")
        missing = [k for k in ("static", "unit-tests", "endpoint-parity") if not has_evidence(man, k, "VERIFIED")]
        if op == "mixed" and not has_evidence(man, "replay", "VERIFIED"):
            missing.append("replay (read part of a mixed endpoint)")
        head = git(zmlib.app_repo(cfg), "rev-parse", "HEAD")
        try:
            worktree = zmlib.parity_worktree(cfg, man)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Fail("cannot fingerprint the migrated working tree") from exc
        unpaired = zmlib.parity_missing(man, code_ref=head or "<unavailable>", worktree=worktree)
        if unpaired:
            missing.append("passing endpoint comparison for scenario(s) " + ", ".join(unpaired))
        if missing:
            raise Fail("validated:endpoint-parity requires " + "; ".join(missing))
    if target in ("validated:unit-only", "validated:dev-mutation") and op != "query":
        missing = [k for k in ("static", "unit-tests") if not has_evidence(man, k, "VERIFIED")]
        if op == "mixed" and not has_evidence(man, "replay", "VERIFIED"):
            missing.append("replay (read part of a mixed endpoint)")
        if target == "validated:dev-mutation" and not has_evidence(man, "dev-mutation", "VERIFIED"):
            missing.append("dev-mutation")
        if missing:
            raise Fail(f"{target} for a {op} endpoint requires VERIFIED evidence: {', '.join(missing)} "
                       "(unit tests cannot be waived for writes)")
    if target in ("reviewed", "pr") and pst == "required":
        if ref == "validated:parity-waived" or any(
            h.get("to") == "validated:parity-waived" for h in man.get("history") or []
        ):
            if not zmlib.parity_waiver(man) and zmlib.parity_missing(man):
                raise Fail("the endpoint parity waiver no longer applies to the current scope")
    if target == "validated" and not has_evidence(man, "unit-tests") and not tests_waived(man):
        # Pilot 1 (reviewer F5): skipping unit tests is the user's decision, not an ASSUMPTION.
        raise Fail("validated requires evidence kind unit-tests, or an approved deviation whose summary "
                   "starts with 'tests waived' (add-deviation, then set-deviation <id> approved)")
    if target == "traced":
        sheet = d / "behavior-sheet.md"
        if not sheet.exists() or not sheet.read_text().strip():
            raise Fail("traced requires a non-empty behavior-sheet.md")
        if unit_of(man)["kind"] != "endpoint" and not man.get("invocation"):
            raise Fail("traced requires an invocation map for a non-endpoint unit (trace_callers.py --json, then "
                       "ledger.py set-invocation --file <map.json>); a missing REST endpoint never blocks")
    elif target == "mapped":
        if uses_db_function(man) and (man.get("strategy") or {}).get("decision") in (None, "undecided"):
            raise Fail("mapped requires a decided strategy for a unit that uses a database function: "
                       "ledger.py decide-strategy keep-function|reimplement-java --rationale \"...\" (user decision)")
        inv = man.get("invocation")
        if inv:
            live = [p["id"] for p in inv.get("paths") or [] if not p.get("possibly_dead")]
            if not live:
                raise Fail("no live invocation path is established (all unknown or possibly dead): set-phase "
                           "hold:decision --reason with the missing evidence")
            if not man.get("paths_in_scope"):
                raise Fail(f"mapped requires the paths this migration changes: ledger.py set-path-scope --in "
                           f"{','.join(live)} (others are recorded as remaining legacy)")
        blocker = zmlib.implementation_blocker(man)
        if blocker:
            raise Fail("mapped refused: " + blocker)
    elif target == "implemented":
        blocker = zmlib.implementation_blocker(man)
        if blocker:
            raise Fail("implemented refused: " + blocker)
        run_audit(cfg, svc, slug, man)
    elif target == "validated":
        if not has_evidence(man, "replay", "VERIFIED"):
            raise Fail("validated requires evidence kind replay with level VERIFIED")
    elif target == "validated:dev-mutation":
        pass  # evidence checked above
    elif target == "validated:unit-only":
        if not reason:
            raise Fail("validated:unit-only needs --reason", zmlib.EXIT_USAGE)
        if not has_evidence(man, "unit-tests"):
            raise Fail("validated:unit-only requires evidence kind unit-tests")
        key = f"{svc}/{slug}"
        replay_ok = [x for st in ("granted", "used") for x in zmlib.list_approvals(st, cfg)
                     if x.get("class") == "net_read" and x.get("endpoint") == key]
        # v0.3.0: the classification replaces the never-set has_write_paths flag.
        if replay_ok and op == "query":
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
    if a.phase == CLOSED:
        man["closure"] = closure_record(man)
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
    unknown = [k for k in prop if k not in SCOPE_KEYS] if isinstance(prop, dict) else []
    if unknown or not isinstance(prop, dict):
        raise Fail(f"proposal keys must be among {SCOPE_KEYS}; unknown {unknown}", zmlib.EXIT_USAGE)
    if not isinstance(prop.get("allow_paths", []), list) or not isinstance(prop.get("allow_globs", []), list) \
            or not isinstance(prop.get("service_classes", {}), dict):
        raise Fail("allow_paths/allow_globs must be lists, service_classes an object", zmlib.EXIT_USAGE)
    for flag in ("local_test_pom", "local_test_sources"):
        if flag in prop and not isinstance(prop[flag], bool):
            raise Fail(f"{flag} must be true or false", zmlib.EXIT_USAGE)
    mf = prop.get("mutation_fields", [])
    if not isinstance(mf, list) or not all(isinstance(x, str) and x.isidentifier() for x in mf):
        raise Fail("mutation_fields must be a list of GraphQL root mutation field names", zmlib.EXIT_USAGE)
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
    lines += [f"  mutation field {x}" for x in prop.get("mutation_fields", [])]
    if prop.get("local_test_pom"):
        lines.append(f"  local only: backend/services/{svc}/pom.xml may add the test-scoped Spring Boot test starter")
    if prop.get("local_test_sources"):
        lines.append(f"  local only: backend/services/{svc}/src/test/ may contain verification tests")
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
    if a.cls in ("scope", "local_service"):
        raise Fail("use the scope or local service planning command for a concrete approval", zmlib.EXIT_USAGE)
    if a.cls in zmlib.REUSABLE_CLASSES:
        valid = zmlib.find_approval(a.cls, env=a.env, session_id=os.environ.get("ZMIG_SESSION_ID"), cfg=cfg)
        if valid:
            return f"approval {valid['id']} ({a.cls}) already granted until {valid['expires']}"
    p = zmlib.create_pending(a.cls, env=a.env, action_hash=a.action_hash, summary=a.summary or "", cfg=cfg,
                             session_id=os.environ.get("ZMIG_SESSION_ID"), dedupe=True)
    event(cfg, "request_approval", rule=a.cls, detail=f"id={p['id']}")
    return f"pending approval {p['id']} ({a.cls}{', env ' + a.env if a.env else ''}): {p['summary']}\n{approve_text(p['id'])}"


def cmd_approval_plan(a, cfg):
    svc, slug, _ = require_active(cfg)
    key = f"{svc}/{slug}"
    pending = {item["id"]: item for item in zmlib.list_approvals("pending", cfg) if item.get("endpoint") == key}
    records = []
    for aid in dict.fromkeys(x.lower() for x in a.ids):
        if aid not in pending:
            raise Fail(f"{aid} is not a pending approval for {key}", zmlib.EXIT_USAGE)
        records.append(pending[aid])
    lines = [f"Approval plan for {key}"]
    for item in records:
        scope = f" [{item['action_hash'][:12]}]" if item.get("action_hash") else ""
        lines.append(f"  {item['id']} {item['class']} {item.get('env') or '-'}{scope} — {zmlib.scrub(item['summary'])}")
    return "\n".join(lines + ["approve " + " ".join(item["id"] for item in records)])


def cmd_parity_waiver(a, cfg):
    svc, slug, man = require_active(cfg)
    owner, source, reason = (value.strip() for value in (a.lead, a.source, a.reason))
    if not all((owner, source, reason)):
        raise Fail("parity-waiver needs the lead, decision reference and reason", zmlib.EXIT_USAGE)
    if zmlib.parity_status(man) != "required" or man.get("phase") in TERMINAL:
        raise Fail("parity-waiver needs an open unit with a REST write path", zmlib.EXIT_USAGE)
    payload = {"lead": owner, "source": source, "reason": reason, "scope": zmlib.parity_waiver_scope(man)}
    if all((zmlib.parity_waiver(man) or {}).get(key) == value for key, value in payload.items()):
        return "endpoint parity waiver already recorded for this scope"
    digest = proposal_hash({"endpoint": f"{svc}/{slug}", "parity_waiver": payload})
    try:
        grant = zmlib.require_approval("scope", action_hash=digest, consume=True, cfg=cfg)
    except zmlib.ApprovalMissing:
        rec = zmlib.create_pending("scope", action_hash=digest,
                                  summary=f"waive live HTTP parity for {svc}/{slug}, lead {owner}: {reason}",
                                  extra={"parity_waiver": payload}, dedupe=True, cfg=cfg)
        raise Fail(f"review the recorded lead decision at {source}. {approve_text(rec['id'])}; rerun parity-waiver",
                   zmlib.EXIT_APPROVAL)
    man["parity_waiver"] = {**payload, "approval": grant["id"], "ts": zmlib.iso()}
    save(cfg, svc, slug, man)
    event(cfg, "parity_waiver", decision="allow", detail=f"approval={grant['id']}")
    return "endpoint parity waived for this scope. Report live parity as unverified."


def cmd_record_side_effect(a, cfg):
    svc, slug, man = require_active(cfg)
    man.setdefault("side_effects", []).append({"ts": zmlib.iso(), "env": a.env, "what": a.what,
                                               "ids": [x for x in (a.ids or "").split(",") if x],
                                               "cleanup": a.cleanup})
    save(cfg, svc, slug, man)
    event(cfg, "side_effect", detail=f"env={a.env}")
    return f"side effect recorded ({len(man['side_effects'])} total)"


def cmd_classify(a, cfg):
    """Record the read/write classification. After `mapped` a change needs a scope approval, so an
    endpoint cannot be re-labelled as a query to reach the query gates."""
    svc, slug, man = require_active(cfg)
    new = {"operation": a.operation, "write_kind": a.write_kind, "write_mechanism": a.mechanism,
           "trigger_side_effects": a.triggers, "schema_mapping": a.schema_mapping,
           "db_functions": [x for x in (a.db_functions or "").split(",") if x]}
    if a.operation == "query" and (a.write_kind != "none" or a.mechanism != "none"):
        raise Fail("a query has write_kind none and mechanism none", zmlib.EXIT_USAGE)
    if a.operation != "query" and a.write_kind == "none":
        raise Fail(f"a {a.operation} endpoint needs --write-kind single-step|multi-step", zmlib.EXIT_USAGE)
    old = man.get("classification")
    if old and old != {**new, "source": old.get("source")} and phase_index(man.get("phase")) >= PHASES.index("mapped"):
        h = hashlib.sha256(("classify\0%s/%s\0%s" % (svc, slug, json.dumps(new, sort_keys=True))).encode()).hexdigest()
        try:
            zmlib.require_approval("scope", action_hash=h, consume=True, cfg=cfg)
        except zmlib.ApprovalMissing:
            p = zmlib.create_pending("scope", action_hash=h, cfg=cfg, dedupe=True,
                                     summary=f"reclassify {svc}/{slug}: {old.get('operation')} -> {a.operation}")
            raise Fail(f"changing the classification after mapped needs approval scope {p['id']}; "
                       f"{approve_text(p['id'])}; then rerun", zmlib.EXIT_APPROVAL)
    man["classification"] = {**new, "source": a.source}
    save(cfg, svc, slug, man)
    event(cfg, "classify", detail=f"op={a.operation} kind={a.write_kind} mech={a.mechanism}")
    return f"{svc}/{slug}: classified {a.operation} ({a.write_kind}, {a.mechanism}, triggers {a.triggers})"


STRATEGIES = ("keep-function", "reimplement-java")


def cmd_decide_strategy(a, cfg):
    """Keep calling the PostgreSQL function through its GraphQL field, or move its orchestration into
    Java with standard PostGraphile CRUD. A design decision: only applied with the user's scope grant."""
    svc, slug, man = require_active(cfg)
    if not a.rationale or len(a.rationale.strip()) < 10:
        raise Fail("--rationale must explain the decision (anatomy, atomicity, RLS/security definer, callers)",
                   zmlib.EXIT_USAGE)
    h = hashlib.sha256(f"strategy\0{svc}/{slug}\0{a.decision}\0{a.rationale.strip()}".encode()).hexdigest()
    try:
        appr = zmlib.require_approval("scope", action_hash=h, consume=True, cfg=cfg)
    except zmlib.ApprovalMissing:
        p = zmlib.create_pending("scope", action_hash=h, cfg=cfg, dedupe=True,
                                 summary=f"strategy {a.decision} for {unit_of(man)['id']}: {a.rationale.strip()[:80]}")
        raise Fail(f"strategy is the user's decision: needs approval scope {p['id']}; {approve_text(p['id'])}; then rerun",
                   zmlib.EXIT_APPROVAL)
    man["strategy"] = {"decision": a.decision, "rationale": a.rationale.strip(), "decided": zmlib.iso(),
                       "approval": appr.get("id")}
    save(cfg, svc, slug, man)
    event(cfg, "decide_strategy", decision="allow", detail=a.decision)
    fb = function_backed_paths(man)
    note = ""
    if fb and a.decision == "keep-function":
        note = (f"; note: {','.join(fb)} already call the function through PostGraphile - keep-function leaves "
                f"them as they are (no code change; the logic stays in PostgreSQL); legacy paths in scope move to "
                f"the function field")
    elif fb:
        note = (f"; note: {','.join(fb)} call the function through PostGraphile - reimplement-java replaces "
                f"those calls with Java + CRUD documents (atomicity, RLS and error parity are review checks)")
    return f"strategy for {unit_of(man)['id']}: {a.decision}{note}"


def cmd_set_invocation(a, cfg):
    """Store the invocation map produced by trace_callers.py --json (summary in the manifest, full map as evidence)."""
    svc, slug, man = require_active(cfg)
    try:
        data = json.load(open(a.file))
    except (OSError, ValueError) as e:
        raise Fail(f"cannot read invocation map: {e}", zmlib.EXIT_USAGE)
    if "paths" not in data or "overall_entry" not in data:
        raise Fail("not a trace_callers.py --json output", zmlib.EXIT_USAGE)
    if unit_of(man)["kind"] == "function" and data.get("status") == "migrated":
        raise Fail("the invocation map says migrated (every live path uses data/CRUD fields only): there is no "
                   "function logic left to migrate for this unit. A function still called through its GraphQL "
                   "field is function-backed, not migrated; rerun trace_callers.py --function <name> --json",
                   zmlib.EXIT_USAGE)
    raw = open(a.file, "rb").read()
    sha = hashlib.sha256(raw).hexdigest()
    dest = zmlib.endpoint_dir(svc, slug, cfg) / "evidence"
    dest.mkdir(parents=True, exist_ok=True)
    name = f"{sha[:8]}-invocation-map.json"
    shutil.copyfile(a.file, dest / name)
    paths = [{"id": p.get("id"), "entry": p.get("entry", {}).get("kind"), "detail": p.get("entry", {}).get("detail"),
              "mechanism": p.get("mechanism"), "confidence": p.get("confidence"),
              "possibly_dead": bool(p.get("possibly_dead")), "services": p.get("services"),
              "status": p.get("status"), "function_backed": bool(p.get("function_backed")),
              "function_fields": p.get("function_fields") or [],
              "from": "%s#%s" % (p["hops"][0].get("class"), p["hops"][0].get("method")) if p.get("hops") else None,
              "to": "%s#%s" % (p["hops"][-1].get("class"), p["hops"][-1].get("method")) if p.get("hops") else None,
              "route": next((h.get("route") for h in reversed(p.get("hops") or []) if h.get("route")), None)}
             for p in data["paths"]]
    man["invocation"] = {k: data.get(k) for k in ("overall_entry", "entry_kinds", "status", "mechanisms",
                                                     "partially_migrated", "services", "multi_service",
                                                     "shared_documents", "possibly_dead_paths", "missing_evidence",
                                                     "function_backed_paths", "function_fields",
                                                     "logic_in_database", "start_allowed")}
    man["invocation"].update(paths=paths, start=data.get("start"), evidence=f"evidence/{name}#{sha}")
    routes = sorted({p["route"] for p in paths if p["entry"] == "rest-endpoint" and p["route"]})
    man["rest_endpoints"] = routes  # optional metadata: may be empty
    man.setdefault("evidence", []).append({"ts": zmlib.iso(), "claim": f"invocation map: {data['overall_entry']}, "
                                           f"{len(paths)} paths, status {data.get('status')}", "level": "VERIFIED",
                                           "kind": "trace", "source": f"trace_callers.py | evidence/{name}#{sha}"})
    if data.get("missing_evidence"):
        man["evidence"].append({"ts": zmlib.iso(), "claim": "invocation unknown: " + "; ".join(data["missing_evidence"]),
                                "level": "ASSUMPTION", "kind": "trace", "source": "trace_callers.py"})
    save(cfg, svc, slug, man)
    event(cfg, "set_invocation", detail=f"paths={len(paths)} overall={data['overall_entry']}")
    return f"invocation map stored: {data['overall_entry']}, {len(paths)} paths, status {data.get('status')}"


def cmd_set_path_scope(a, cfg):
    svc, slug, man = require_active(cfg)
    inv = man.get("invocation") or {}
    ids = {p["id"] for p in inv.get("paths") or []}
    if not ids:
        raise Fail("no invocation map: run set-invocation first", zmlib.EXIT_USAGE)
    ins = [x for x in (a.in_ or "").split(",") if x]
    rem = [x for x in (a.remaining or "").split(",") if x] or sorted(ids - set(ins))
    bad = sorted((set(ins) | set(rem)) - ids)
    if bad or not ins or set(ins) & set(rem):
        raise Fail(f"--in must be a non-empty subset of {sorted(ids)}, disjoint from --remaining (bad: {bad})",
                   zmlib.EXIT_USAGE)
    if man.get("paths_in_scope") and man["paths_in_scope"] != ins and \
            phase_index(man.get("phase")) >= PHASES.index("mapped"):
        h = hashlib.sha256(f"path-scope\0{svc}/{slug}\0{','.join(ins)}".encode()).hexdigest()
        try:
            zmlib.require_approval("scope", action_hash=h, consume=True, cfg=cfg)
        except zmlib.ApprovalMissing:
            p = zmlib.create_pending("scope", action_hash=h, cfg=cfg, dedupe=True,
                                     summary=f"change paths in scope for {unit_of(man)['id']} to {','.join(ins)}")
            raise Fail(f"changing path scope after mapped needs approval scope {p['id']}; {approve_text(p['id'])}",
                       zmlib.EXIT_APPROVAL)
    man["paths_in_scope"], man["paths_remaining_legacy"] = ins, rem
    save(cfg, svc, slug, man)
    event(cfg, "set_path_scope", detail=f"in={','.join(ins)} remaining={','.join(rem)}")
    return f"paths in scope: {', '.join(ins)}; remaining legacy: {', '.join(rem) or '-'}"


def _mutation_test(man):
    return man.setdefault("mutation_test", {"fixtures": [], "cleanup": None, "expected_effects": []})


def cmd_register_fixture(a, cfg):
    svc, slug, man = require_active(cfg)
    mt = _mutation_test(man)
    if any(f["table"] == a.table and str(f["id"]) == str(a.id) for f in mt["fixtures"]):
        raise Fail(f"fixture {a.table}#{a.id} already registered", zmlib.EXIT_USAGE)
    mt["fixtures"].append({"table": a.table, "id": str(a.id), "marker": a.marker, "note": a.note or ""})
    save(cfg, svc, slug, man)
    event(cfg, "register_fixture", detail=f"{a.table}#{a.id}")
    return f"fixture {a.table}#{a.id} registered (marker {a.marker}); existing write_test approvals no longer match"


def cmd_set_cleanup(a, cfg):
    svc, slug, man = require_active(cfg)
    try:
        data = open(a.file, "rb").read()
    except OSError as e:
        raise Fail(f"cannot read cleanup plan: {e}", zmlib.EXIT_USAGE)
    if not data.strip():
        raise Fail("cleanup plan is empty", zmlib.EXIT_USAGE)
    sha = hashlib.sha256(data).hexdigest()
    dest = zmlib.endpoint_dir(svc, slug, cfg) / "evidence"
    dest.mkdir(parents=True, exist_ok=True)
    name = f"{sha[:8]}-cleanup-{os.path.basename(a.file)}"
    shutil.copyfile(a.file, dest / name)
    _mutation_test(man)["cleanup"] = {"file": f"evidence/{name}", "sha256": sha, "reversible": a.reversible == "yes"}
    save(cfg, svc, slug, man)
    event(cfg, "set_cleanup", detail=f"sha={sha[:12]} reversible={a.reversible}")
    note = "" if a.reversible == "yes" else " - not reversible: live mutation tests will refuse"
    return f"cleanup plan registered ({sha[:12]}){note}"


def cmd_add_expected_effect(a, cfg):
    svc, slug, man = require_active(cfg)
    if a.change == "update" and not a.column:
        raise Fail("an update effect needs --column (and --to)", zmlib.EXIT_USAGE)
    eff = {"table": a.table, "id": str(a.id), "change": a.change}
    if a.column:
        eff.update(column=a.column, to=a.to)
        if a.frm is not None:
            eff["from"] = a.frm
    _mutation_test(man)["expected_effects"].append(eff)
    save(cfg, svc, slug, man)
    event(cfg, "add_expected_effect", detail=f"{a.change} {a.table}#{a.id}")
    return f"expected effect recorded: {a.change} {a.table}#{a.id}" + (f".{a.column}" if a.column else "")


# ----------------------------------------------------------------------------- endpoint parity (v0.6.0)

def _parity(man):
    return man.setdefault("endpoint_parity", {"scenarios": {}, "fixture_sets": {}, "snapshot": None,
                                              "write_tables": [], "normalization": None, "captures": [],
                                              "comparisons": []})


def _parity_locked(cfg, svc, slug, man, what, payload):
    """Scenarios, requests, snapshot, written tables and normalization are fixed once a baseline exists:
    a change then needs a scope approval bound to exactly this change."""
    if not any(c.get("role") == "baseline" for c in _parity(man).get("captures") or []):
        return
    h = hashlib.sha256(f"parity\0{svc}/{slug}\0{what}\0{payload}".encode()).hexdigest()
    try:
        zmlib.require_approval("scope", action_hash=h, consume=True, cfg=cfg)
    except zmlib.ApprovalMissing:
        p = zmlib.create_pending("scope", action_hash=h, cfg=cfg, dedupe=True,
                                 summary=f"change endpoint-parity {what} after a baseline was captured ({svc}/{slug})")
        raise Fail(f"a baseline already exists: changing {what} needs approval scope {p['id']} (baselines captured "
                   f"under the old definition may no longer compare); {approve_text(p['id'])}; then rerun",
                   zmlib.EXIT_APPROVAL)


def _copy_evidence(cfg, svc, slug, path, label):
    try:
        data = open(path, "rb").read()
    except OSError as e:
        raise Fail(f"cannot read {path}: {e}", zmlib.EXIT_USAGE)
    if not data.strip():
        raise Fail(f"{path} is empty", zmlib.EXIT_USAGE)
    sha = hashlib.sha256(data).hexdigest()
    dest = zmlib.endpoint_dir(svc, slug, cfg) / "evidence"
    dest.mkdir(parents=True, exist_ok=True)
    name = f"{sha[:8]}-{label}-{os.path.basename(path)}"
    shutil.copyfile(path, dest / name)
    return {"file": f"evidence/{name}", "sha256": sha}, data


def cmd_parity_scenario(a, cfg):
    """Declare one scenario (from the behavior sheet) with its request template."""
    svc, slug, man = require_active(cfg)
    if zmlib.parity_expected_status({"expect": a.expect}) is None:
        raise Fail("--expect must start with an HTTP status, such as '200 success' or '417 empty result'",
                   zmlib.EXIT_USAGE)
    ref, data = _copy_evidence(cfg, svc, slug, a.request, f"request-{a.id}")
    try:
        req = json.loads(data)
    except ValueError as e:
        raise Fail(f"request template is not JSON: {e}", zmlib.EXIT_USAGE)
    if not isinstance(req, dict) or req.get("method", "").upper() not in ("POST", "PUT", "PATCH", "DELETE", "GET") \
            or not str(req.get("path", "")).startswith("/"):
        raise Fail('request template needs {"method": "POST|PUT|PATCH|DELETE|GET", "path": "/...", '
                   '"headers": {...}, "body": ...}', zmlib.EXIT_USAGE)
    effects = []
    for e in a.effect or []:
        parts = e.split(":")
        if len(parts) not in (2, 3) or parts[1] not in ("insert", "update", "delete"):
            raise Fail("--effect is table:insert|update|delete[:column]", zmlib.EXIT_USAGE)
        effects.append({"table": parts[0], "change": parts[1], **({"column": parts[2]} if len(parts) == 3 else {})})
    entry = {"expect": a.expect, "request": ref, "effects": effects, "source": a.source or ""}
    _parity_locked(cfg, svc, slug, man, f"scenario {a.id}", json.dumps(entry, sort_keys=True))
    _parity(man)["scenarios"][a.id] = entry
    save(cfg, svc, slug, man)
    event(cfg, "parity_scenario", detail=f"{a.id} {a.expect}")
    return f"endpoint-parity scenario {a.id} declared ({a.expect}); request {ref['sha256'][:12]}"


def cmd_parity_fixture_set(a, cfg):
    svc, slug, man = require_active(cfg)
    ep = _parity(man)
    if a.scenario not in ep["scenarios"]:
        raise Fail(f"unknown scenario {a.scenario}: declare it with parity-scenario first", zmlib.EXIT_USAGE)
    old = ep["fixture_sets"].get(a.name)
    if old and (old.get("consumed") or old.get("pre_state")):
        raise Fail(f"fixture set {a.name} is consumed; register a new equivalent set (or verify-reset)",
                   zmlib.EXIT_USAGE)
    values = {}
    for kv in a.fixture:
        k, _, v = kv.partition("=")
        if not k or not v or not zmlib_safe_value(v):
            raise Fail(f"--fixture key=value with a numeric or UUID value (got {kv!r})", zmlib.EXIT_USAGE)
        values[k] = v
    write_keys = sorted(set(a.write_key or []))
    if any(key not in values for key in write_keys):
        raise Fail("--write-key must name a registered fixture key", zmlib.EXIT_USAGE)
    ep["fixture_sets"][a.name] = {"scenario": a.scenario, "role": a.role, "fixtures": values,
                                  "write_keys": write_keys, "marker": a.marker, "consumed": False, "pre_state": None}
    save(cfg, svc, slug, man)
    event(cfg, "parity_fixture_set", detail=f"{a.name} {a.scenario} {a.role}")
    return f"fixture set {a.name} ({a.role}, scenario {a.scenario}): " + ", ".join(f"{k}={v}" for k, v in values.items())


def zmlib_safe_value(v):
    import re as _re
    return bool(_re.fullmatch(r"[0-9]{1,19}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", v))


def cmd_parity_recovery(a, cfg):
    svc, slug, man = require_active(cfg)
    ep = _parity(man)
    if a.scenario not in ep["scenarios"]:
        raise Fail(f"unknown scenario {a.scenario}", zmlib.EXIT_USAGE)
    cleanup = (man.get("mutation_test") or {}).get("cleanup") or {}
    if not cleanup.get("reversible") or not a.owner.strip() or not a.source.strip():
        raise Fail("register a reversible cleanup plan and name the owner who confirmed restore access",
                   zmlib.EXIT_USAGE)
    recovery = {"owner": a.owner.strip(), "source": a.source.strip(), "cleanup_sha": cleanup["sha256"]}
    _parity_locked(cfg, svc, slug, man, f"recovery for {a.scenario}", json.dumps(recovery, sort_keys=True))
    ep.setdefault("recovery", {})[a.scenario] = recovery
    save(cfg, svc, slug, man)
    event(cfg, "parity_recovery", detail=f"scenario={a.scenario}")
    return f"recovery owner recorded for {a.scenario}: {recovery['owner']} ({recovery['source']})"


def cmd_parity_snapshot(a, cfg):
    svc, slug, man = require_active(cfg)
    ref, data = _copy_evidence(cfg, svc, slug, a.file, "parity-snapshot")
    _parity_locked(cfg, svc, slug, man, "snapshot SQL", ref["sha256"])
    _parity(man)["snapshot"] = ref
    save(cfg, svc, slug, man)
    event(cfg, "parity_snapshot", detail=ref["sha256"][:12])
    return f"endpoint-parity snapshot SQL registered ({ref['sha256'][:12]})"


def cmd_parity_write_tables(a, cfg):
    svc, slug, man = require_active(cfg)
    tables = sorted({t.strip() for t in a.tables.split(",") if t.strip()})
    if not tables:
        raise Fail("--tables needs at least one table", zmlib.EXIT_USAGE)
    _parity_locked(cfg, svc, slug, man, "written tables", ",".join(tables))
    ep = _parity(man)
    ep["write_tables"] = tables
    ep["write_tables_source"] = a.source
    save(cfg, svc, slug, man)
    event(cfg, "parity_write_tables", detail=",".join(tables))
    return f"tables written by the function, nested functions and triggers: {', '.join(tables)} (source {a.source})"


NORMALIZATION_KINDS = ("generated-id", "fixture-id", "timestamp")


def cmd_parity_normalization(a, cfg):
    svc, slug, man = require_active(cfg)
    ref, data = _copy_evidence(cfg, svc, slug, a.file, "parity-normalization")
    try:
        rules = json.loads(data)
    except ValueError as e:
        raise Fail(f"normalization rules are not JSON: {e}", zmlib.EXIT_USAGE)
    for r in (rules.get("response") or []) + (rules.get("db") or []):
        if r.get("kind") not in NORMALIZATION_KINDS:
            raise Fail(f"rule {r} has kind {r.get('kind')!r}; allowed {NORMALIZATION_KINDS} (no 'ignore': excluding a "
                       "field from the comparison is a deviation the user approves)", zmlib.EXIT_USAGE)
    for r in rules.get("response") or []:
        if not str(r.get("path", "")).startswith("$"):
            raise Fail(f"response rule {r} needs a path starting with $", zmlib.EXIT_USAGE)
    for r in rules.get("db") or []:
        if not r.get("table") or not r.get("column"):
            raise Fail(f"db rule {r} needs table and column", zmlib.EXIT_USAGE)
        if "path" in r and (not isinstance(r["path"], str) or not r["path"].startswith("$")):
            raise Fail("db normalization path must be relative to the column and start with $", zmlib.EXIT_USAGE)
    _parity_locked(cfg, svc, slug, man, "normalization rules", ref["sha256"])
    _parity(man)["normalization"] = ref
    save(cfg, svc, slug, man)
    event(cfg, "parity_normalization", detail=ref["sha256"][:12])
    return (f"normalization rules registered ({ref['sha256'][:12]}): {len(rules.get('response') or [])} response, "
            f"{len(rules.get('db') or [])} db")


# ----------------------------------------------------------------------------- closed:no-change (v0.7.0)
# A keep-function unit whose every in-scope path already calls the database function through
# PostGraphile needs no code change. It closes as a distinct terminal state, reported as
# "PostgreSQL-backed (approved exception)" and never counted as Java-migrated.

POSTGRAPHILE_MECHS = ("postgraphile", "postgraphile-raw")
LEGACY_MECHS = ("database-service", "raw-sql")


def user_approval(cfg, aid, cls="scope"):
    """The approval record if `aid` is a user-granted approval of class `cls` (granted or used)."""
    if not aid:
        return None
    for st in ("used", "granted"):
        for x in zmlib.list_approvals(st, cfg):
            if x.get("id") == aid and x.get("class") == cls and x.get("granted_by"):
                return x
    return None


def invocation_map_file(cfg, svc, slug, man):
    """Full trace_callers map stored by set-invocation (hash-checked), or None."""
    ref = (man.get("invocation") or {}).get("evidence") or ""
    rel, _, sha = ref.partition("#")
    if not rel:
        return None
    p = zmlib.endpoint_dir(svc, slug, cfg) / rel
    try:
        data = p.read_bytes()
    except OSError:
        return None
    if sha and hashlib.sha256(data).hexdigest() != sha:
        return None
    try:
        return json.loads(data)
    except ValueError:
        return None


def path_files(full_map, ids):
    """Source files on the given invocation paths: every hop file plus each PostGraphile document."""
    files = set()
    for p in (full_map or {}).get("paths") or []:
        if p.get("id") not in ids:
            continue
        for h in p.get("hops") or []:
            if h.get("file"):
                files.add(h["file"])
            if h.get("document") and h.get("service"):
                files.add(f"backend/services/{h['service']}/src/main/resources/graphql-documents/{h['document']}.graphql")
    return sorted(files)


def files_changed_since_base(cfg, man, files):
    """Files changed between the unit base and the working tree; None when git cannot tell."""
    base = man.get("base_sha")
    if not base or not files:
        return None
    try:
        r = subprocess.run(["git", "-C", str(zmlib.app_repo(cfg)), "diff", "--name-only", base, "--", *files],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    return [x for x in r.stdout.splitlines() if x.strip()]


def scope_grants_changes(man):
    return bool(man.get("allow_paths") or man.get("allow_globs") or man.get("service_classes")
                or man.get("controller_switch"))


def in_scope_path_problems(man):
    """Reasons an explicit in-scope path does not already call the function through PostGraphile."""
    inv = man.get("invocation") or {}
    by_id = {p.get("id"): p for p in inv.get("paths") or []}
    out = []
    for pid in man.get("paths_in_scope") or []:
        p = by_id.get(pid)
        if not p:
            out.append(f"in-scope path {pid} is not in the invocation map")
            continue
        if p.get("possibly_dead"):
            out.append(f"in-scope path {pid} is possibly dead (unresolved invocation evidence)")
        if p.get("entry") in (None, "unknown"):
            out.append(f"in-scope path {pid} has no resolved entry point (unresolved invocation evidence)")
        mech = p.get("mechanism")
        if mech in LEGACY_MECHS:
            out.append(f"in-scope path {pid} still uses legacy database access ({mech})")
        elif mech not in POSTGRAPHILE_MECHS:
            out.append(f"in-scope path {pid} has no PostGraphile database access (mechanism {mech or 'unknown'})")
        elif not p.get("function_backed") or p.get("status") not in (None, "function-backed"):
            out.append(f"in-scope path {pid} does not call the function field through PostGraphile "
                       f"(status {p.get('status') or 'unknown'})")
    return out


def closure_blockers(cfg, man):
    b = []
    unit = unit_of(man)
    if not uses_db_function(man):
        b.append("only units that use a database function can close as no-change")
    st = man.get("strategy") or {}
    if st.get("decision") == "reimplement-java":
        b.append("strategy is reimplement-java: the logic must move to Java; follow the normal phases")
    elif st.get("decision") != "keep-function":
        b.append("strategy keep-function is not decided (ledger.py decide-strategy, user decision)")
    else:
        if len((st.get("rationale") or "").strip()) < 10:
            b.append("the keep-function decision has no recorded rationale")
        if not user_approval(cfg, st.get("approval")):
            b.append("the keep-function decision has no user-granted scope approval")
    exc = man.get("architecture_exception") or {}
    if not exc.get("summary") or not user_approval(cfg, exc.get("approval")) \
            or not has_evidence(man, "exception", "VERIFIED"):
        b.append("no approved architecture exception (ledger.py record-exception --summary \"...\", scope grant)")
    inv = man.get("invocation") or {}
    if not inv:
        b.append("no invocation map (trace_callers.py --json, then set-invocation)")
    else:
        if not inv.get("paths"):
            b.append("the invocation map has no paths (unresolved invocation evidence)")
        if inv.get("status") in ("unknown", "not-referenced", None):
            b.append(f"the invocation map status is {inv.get('status') or 'missing'} (incomplete)")
        if inv.get("missing_evidence"):
            b.append("the invocation map has missing evidence: " + "; ".join(inv["missing_evidence"])[:200])
        fn = (man.get("function") or {}).get("name")
        start_fn = (inv.get("start") or {}).get("function")
        if unit["kind"] == "function" and fn and start_fn and start_fn != fn:
            b.append(f"the invocation map was traced for {start_fn}, not {fn}")
    if not man.get("paths_in_scope"):
        b.append("no explicit path scope (ledger.py set-path-scope --in <paths>)")
    else:
        b.extend(in_scope_path_problems(man))
    if not man.get("no_change") or not has_evidence(man, "no-change", "VERIFIED"):
        b.append("no recorded no-change evidence (ledger.py record-no-change --claim ... --source ...)")
    if scope_grants_changes(man):
        b.append("the applied scope grants app-code changes (allow_paths/globs/service_classes/controller_switch)")
    if has_evidence(man, "audit") or phase_index(last_main_phase(man) if man.get("phase") in SIDE
                                                 else man.get("phase")) >= phase_index("implemented"):
        b.append("code was already implemented for this unit; it is not a no-change unit")
    undecided = [x.get("id") for x in man.get("deviations") or [] if x.get("status") == "proposed"]
    if undecided:
        b.append("deviations still proposed: " + ", ".join(undecided))
    pst = zmlib.parity_status(man)
    if pst != "exempt-no-change":
        b.append(f"endpoint parity status is {pst}, not exempt-no-change")
    return b


def closure_record(man):
    inv = man.get("invocation") or {}
    scope = man.get("paths_in_scope") or []
    return {"kind": "no-change", "status_label": CLOSED_LABEL, "java_reimplemented": False,
            "function": man.get("function"), "unit": unit_of(man),
            "strategy": man.get("strategy"), "architecture_exception": man.get("architecture_exception"),
            "invocation": {"status": inv.get("status"), "overall_entry": inv.get("overall_entry"),
                           "evidence": inv.get("evidence"), "paths_in_scope": scope,
                           "paths": [p for p in inv.get("paths") or [] if p.get("id") in scope],
                           "remaining_paths": man.get("paths_remaining_legacy") or []},
            "no_change": man.get("no_change"), "endpoint_parity": zmlib.parity_status(man),
            "closed": zmlib.iso()}


def cmd_record_exception(a, cfg):
    """Approved architecture exception: the logic stays in PostgreSQL (user decision, scope grant)."""
    svc, slug, man = require_active(cfg)
    if (man.get("strategy") or {}).get("decision") != "keep-function":
        raise Fail("an architecture exception only applies to a decided keep-function strategy", zmlib.EXIT_USAGE)
    summary = (a.summary or "").strip()
    if len(summary) < 20:
        raise Fail("--summary must state the exception and why (at least 20 characters)", zmlib.EXIT_USAGE)
    h = hashlib.sha256(f"exception\0{svc}/{slug}\0{summary}".encode()).hexdigest()
    try:
        appr = zmlib.require_approval("scope", action_hash=h, consume=True, cfg=cfg)
    except zmlib.ApprovalMissing:
        p = zmlib.create_pending("scope", action_hash=h, cfg=cfg, dedupe=True,
                                 summary=f"architecture exception for {unit_of(man)['id']}: {summary[:80]}")
        raise Fail(f"an architecture exception is the user's decision: needs approval scope {p['id']}; "
                   f"{approve_text(p['id'])}; then rerun", zmlib.EXIT_APPROVAL)
    man["architecture_exception"] = {"summary": summary, "approval": appr.get("id"), "recorded": zmlib.iso()}
    man.setdefault("evidence", []).append({"ts": zmlib.iso(), "claim": "architecture exception: " + summary[:300],
                                           "level": "VERIFIED", "kind": "exception",
                                           "source": f"record-exception, scope approval {appr.get('id')}"})
    save(cfg, svc, slug, man)
    event(cfg, "record_exception", decision="allow", detail=appr.get("id"))
    return f"architecture exception recorded for {unit_of(man)['id']} (approval {appr.get('id')})"


def cmd_record_no_change(a, cfg):
    """Evidence that no application-code or database-function change is needed (checked, not asserted)."""
    svc, slug, man = require_active(cfg)
    if (man.get("strategy") or {}).get("decision") != "keep-function":
        raise Fail("no-change evidence only applies to a decided keep-function strategy", zmlib.EXIT_USAGE)
    if not man.get("paths_in_scope"):
        raise Fail("set the explicit path scope first (ledger.py set-path-scope --in <paths>)", zmlib.EXIT_USAGE)
    problems = in_scope_path_problems(man)
    if problems:
        raise Fail("not a no-change unit: " + "; ".join(problems))
    if scope_grants_changes(man):
        raise Fail("the applied scope grants app-code changes; a no-change unit has an empty scope")
    full = invocation_map_file(cfg, svc, slug, man)
    if full is None:
        raise Fail("the stored invocation map evidence is missing or changed; rerun set-invocation")
    files = path_files(full, set(man["paths_in_scope"]))
    changed = files_changed_since_base(cfg, man, files)
    if changed is None:
        raise Fail("cannot verify with git that the in-scope path files are unchanged since the unit base")
    if changed:
        raise Fail("files on the in-scope paths changed since the unit base: " + ", ".join(changed))
    facts = {"claim": a.claim, "source": a.source, "paths": man["paths_in_scope"], "files_unchanged": files,
             "base_sha": man.get("base_sha"), "scope_empty": True, "database_functions_changed": False,
             "recorded": zmlib.iso()}
    man["no_change"] = facts
    man.setdefault("evidence", []).append({
        "ts": zmlib.iso(), "level": "VERIFIED", "kind": "no-change", "source": a.source,
        "claim": f"no change needed: {a.claim} (paths {','.join(man['paths_in_scope'])} already call the function "
                 f"through PostGraphile; {len(files)} path files unchanged since {str(man.get('base_sha'))[:10]}; "
                 f"scope empty)"})
    save(cfg, svc, slug, man)
    event(cfg, "record_no_change", detail=f"paths={','.join(man['paths_in_scope'])} files={len(files)}")
    return f"no-change evidence recorded: {len(files)} path files unchanged since base; scope empty"


def closure_markdown(man):
    c = man.get("closure") or {}
    st = c.get("strategy") or {}
    exc = c.get("architecture_exception") or {}
    inv = c.get("invocation") or {}
    nc = c.get("no_change") or {}
    lines = [f"# Closure: {(c.get('unit') or {}).get('id')} ({man.get('service')})",
             f"Status: **{CLOSED_LABEL}** · phase `{CLOSED}` · closed {c.get('closed')}",
             "", "**No Java reimplementation occurred.** The business logic remains in the PostgreSQL function, "
             "called through PostGraphile. This unit is not counted as Java-migrated.",
             "", "## Strategy",
             f"- Decision: {st.get('decision')} (user-granted scope approval {st.get('approval')}, {st.get('decided')})",
             f"- Rationale: {st.get('rationale')}",
             "", "## Approved architecture exception",
             f"- {exc.get('summary')} (approval {exc.get('approval')})",
             "", "## Invocation evidence",
             f"- Map: {inv.get('evidence')} · status {inv.get('status')} · entry {inv.get('overall_entry')}",
             f"- Paths in scope: {', '.join(inv.get('paths_in_scope') or []) or '-'} · remaining: "
             f"{', '.join(inv.get('remaining_paths') or []) or 'none'}"]
    for p in inv.get("paths") or []:
        lines.append(f"  - {p.get('id')}: {p.get('entry')} {p.get('route') or p.get('detail') or ''} — "
                     f"{p.get('mechanism')}, function fields {', '.join(p.get('function_fields') or []) or '-'} "
                     f"({p.get('to')} → {p.get('from')})")
    lines += ["", "## No-change evidence",
              f"- {nc.get('claim')} (source {nc.get('source')})",
              f"- Path files unchanged since {str(nc.get('base_sha'))[:10]}: {len(nc.get('files_unchanged') or [])}; "
              f"scope empty; no database function change",
              f"- Endpoint parity: {c.get('endpoint_parity')} (no baseline or comparison required)"]
    return "\n".join(lines) + "\n"


def cmd_closure_report(a, cfg):
    svc, slug, man = require_active(cfg)
    if man.get("phase") != CLOSED:
        raise Fail(f"closure-report needs phase {CLOSED} (current {man.get('phase')})", zmlib.EXIT_USAGE)
    text = closure_markdown(man)
    dest = zmlib.endpoint_dir(svc, slug, cfg) / "reports" / "closure.md"
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(text, encoding="utf-8")
    event(cfg, "closure_report", detail=CLOSED)
    return text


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
    p = sp.add_parser("init", help="start a migration unit from any input (REST endpoint is optional)")
    p.add_argument("service", help="home/assigned service (the invocation map records every service involved)")
    p.add_argument("endpoint", nargs="?", help='"METHOD /path" (endpoint unit)')
    p.add_argument("--function", help="PostgreSQL function name (function unit)")
    p.add_argument("--signature", help="function argument types, e.g. 'bigint, text'")
    p.add_argument("--gql-field", help="GraphQL query/mutation field")
    p.add_argument("--document", help="existing GraphQL document name")
    p.add_argument("--method", help="[service:]Class#method")
    p.add_argument("--csv", help="task CSV (column 'function'; optional signature, service, assignee, task)")
    p.add_argument("--row", type=int, help="1-based data row of --csv")
    p.add_argument("--controller-file")
    p.add_argument("--controller-method")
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
    p.add_argument("--kind", default="check", choices=EVIDENCE_KINDS)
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
    p = sp.add_parser("approval-plan", help="review specific pending approvals together")
    p.add_argument("ids", nargs="+")
    p = sp.add_parser("parity-waiver", help="record a lead-approved exception to live endpoint parity")
    p.add_argument("--lead", required=True)
    p.add_argument("--source", required=True, help="link or reference to the lead's decision")
    p.add_argument("--reason", required=True)
    p = sp.add_parser("record-side-effect")
    p.add_argument("--env", required=True)
    p.add_argument("--what", required=True)
    p.add_argument("--ids")
    p.add_argument("--cleanup", required=True)
    sp.add_parser("resume")
    p = sp.add_parser("attach")
    p.add_argument("--kind", required=True, choices=sorted(ATTACH_TARGETS))
    p.add_argument("--file", required=True)
    p = sp.add_parser("classify", help="record query/mutation classification (after mapped: needs scope)")
    p.add_argument("--operation", required=True, choices=CLASSIFICATION["operation"])
    p.add_argument("--write-kind", default="none", choices=CLASSIFICATION["write_kind"])
    p.add_argument("--mechanism", default="none", choices=CLASSIFICATION["write_mechanism"])
    p.add_argument("--triggers", default="unknown", choices=CLASSIFICATION["trigger_side_effects"])
    p.add_argument("--schema-mapping", default="needs-investigation", choices=CLASSIFICATION["schema_mapping"])
    p.add_argument("--db-functions", help="comma-separated PostgreSQL function names")
    p.add_argument("--source", default="", help="file:line / evidence backing the classification")
    p = sp.add_parser("decide-strategy", help="keep the DB function or reimplement in Java (user decision)")
    p.add_argument("decision", choices=STRATEGIES)
    p.add_argument("--rationale", required=True)
    p = sp.add_parser("set-invocation", help="store a trace_callers.py --json invocation map")
    p.add_argument("--file", required=True)
    p = sp.add_parser("set-path-scope", help="invocation paths this migration changes")
    p.add_argument("--in", dest="in_", required=True, help="comma-separated path ids, e.g. P1,P3")
    p.add_argument("--remaining", help="paths left on legacy (default: all others)")
    p = sp.add_parser("register-fixture", help="test record a live mutation test may touch")
    p.add_argument("--table", required=True)
    p.add_argument("--id", required=True)
    p.add_argument("--marker", required=True, help="unique test-data marker, e.g. ZMIG-TEST-<date>")
    p.add_argument("--note")
    p = sp.add_parser("set-cleanup", help="register the cleanup/rollback plan for live mutation tests")
    p.add_argument("--file", required=True)
    p.add_argument("--reversible", required=True, choices=["yes", "no"])
    p = sp.add_parser("add-expected-effect", help="declare an expected database side effect")
    p.add_argument("--table", required=True)
    p.add_argument("--id", required=True)
    p.add_argument("--change", required=True, choices=["insert", "update", "delete"])
    p.add_argument("--column")
    p.add_argument("--to")
    p.add_argument("--from", dest="frm")
    p = sp.add_parser("parity-scenario", help="declare an endpoint-parity scenario + request template (v0.6.0)")
    p.add_argument("--id", required=True, help="behavior-sheet id, e.g. B9 or E1")
    p.add_argument("--expect", required=True, help='expected outcome, e.g. "200 success" or "417 empty result"')
    p.add_argument("--request", required=True, help="JSON request template ({{fixture.KEY}} placeholders)")
    p.add_argument("--effect", action="append", help="expected db effect table:insert|update|delete[:column]")
    p.add_argument("--source", help="behavior sheet file:line")
    p = sp.add_parser("parity-fixture-set", help="one controlled fixture set (one per capture; never reused blindly)")
    p.add_argument("--name", required=True)
    p.add_argument("--scenario", required=True)
    p.add_argument("--role", required=True, choices=["baseline", "migrated"])
    p.add_argument("--fixture", action="append", required=True, help="KEY=value (numeric id or UUID)")
    p.add_argument("--marker", required=True, help="unique test-data marker")
    p.add_argument("--write-key", action="append", help="fixture key whose row will be changed")
    p = sp.add_parser("parity-recovery", help="record who can restore the shared fixture set")
    p.add_argument("--scenario", required=True)
    p.add_argument("--owner", required=True, help="authorized person who confirmed restore access")
    p.add_argument("--source", required=True, help="reference to their confirmation")
    p = sp.add_parser("parity-snapshot", help="read-only snapshot SQL template (zmig_table, zmig_id, zmig_row)")
    p.add_argument("--file", required=True)
    p = sp.add_parser("parity-write-tables", help="tables written by the function, nested functions and triggers")
    p.add_argument("--tables", required=True)
    p.add_argument("--source", required=True, help="db_objects evidence backing the list")
    p = sp.add_parser("parity-normalization", help="explicit normalization rules (fixed before the baseline)")
    p.add_argument("--file", required=True)
    p = sp.add_parser("record-exception", help="approved architecture exception: logic stays in PostgreSQL (v0.7.0)")
    p.add_argument("--summary", required=True)
    p = sp.add_parser("record-no-change", help="verified evidence that no app-code/db-function change is needed")
    p.add_argument("--claim", required=True)
    p.add_argument("--source", required=True)
    sp.add_parser("closure-report", help=f"report for a {CLOSED} unit ({CLOSED_LABEL})")
    return ap


COMMANDS = {"parity-recovery": cmd_parity_recovery, "approval-plan": cmd_approval_plan, "parity-waiver": cmd_parity_waiver, "init": cmd_init, "activate": cmd_activate, "status": cmd_status, "set-phase": cmd_set_phase,
            "add-evidence": cmd_add_evidence, "add-deviation": cmd_add_deviation,
            "set-deviation": cmd_set_deviation, "propose-scope": cmd_propose_scope,
            "apply-scope": cmd_apply_scope, "request-approval": cmd_request_approval,
            "record-side-effect": cmd_record_side_effect, "resume": cmd_resume, "attach": cmd_attach,
            "classify": cmd_classify, "register-fixture": cmd_register_fixture, "set-cleanup": cmd_set_cleanup,
            "add-expected-effect": cmd_add_expected_effect, "decide-strategy": cmd_decide_strategy,
            "set-invocation": cmd_set_invocation, "set-path-scope": cmd_set_path_scope,
            "parity-scenario": cmd_parity_scenario, "parity-fixture-set": cmd_parity_fixture_set,
            "parity-snapshot": cmd_parity_snapshot, "parity-write-tables": cmd_parity_write_tables,
            "parity-normalization": cmd_parity_normalization, "record-exception": cmd_record_exception,
            "record-no-change": cmd_record_no_change, "closure-report": cmd_closure_report}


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
