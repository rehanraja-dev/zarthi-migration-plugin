#!/usr/bin/env python3
"""Level 3 live mutation validation on the development environment. DISABLED BY DEFAULT.

Two steps, both re-checking every safety condition:
  --plan     compute the action hash and create a single-use `write_test` approval request; prints
             exactly what the user approves (document, variables, env, host, fixtures, cleanup,
             expected effects). No network, no database.
  --execute  with that approval granted: snapshot (read-only SQL, db_read) -> run the mutation once
             -> snapshot -> diff vs expected effects -> evidence + side effect recorded. Cleanup is
             PRINTED, NEVER EXECUTED.

Refuses (exit 78, "blocked") unless all hold:
  1. config live_mutation_validation.enabled is true (default false);
  2. env in allowed_envs (default ["dev"]); GraphQL host in allowed_hosts; no "prod"/"stag" in env or URL;
  3. exactly one mutation operation; every root field in the manifest's scope-approved
     mutation_fields and none on the maintenance denylist;
  4. fixtures registered (ledger.py register-fixture) and every id value in the variables is one;
  5. a reversible cleanup plan registered (ledger.py set-cleanup) whose file still matches its hash;
  6. expected effects declared (ledger.py add-expected-effect);
  7. a single-use write_test approval for this exact action hash (else exit 77).
Never runs from tests against a live system; gql_replay.py keeps refusing mutations.

Usage: gql_mutation_test.py --env dev --doc <name|path> --vars @vars.json --snapshot-sql @snap.sql
                            (--plan | --execute) [--id-field inRecordId] [--json]
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import zmlib  # noqa: E402
import check_variables as cv  # noqa: E402
import check_mutation as cm  # noqa: E402
import gql_replay as gr  # noqa: E402
import introspect  # noqa: E402
import sql_readonly  # noqa: E402

TOOL = "gql_mutation_test"
EXIT_BLOCKED = getattr(zmlib, "EXIT_BLOCKED", 78)
ID_KEY_RE = re.compile(r"(?:^id$|^inRecordId$|RecordId$|InRecordId$|Id$)")


class Blocked(Exception):
    """A safety precondition is not met. `state` is the ledger side state to suggest."""

    def __init__(self, msg, state="hold:decision", code=None):
        super().__init__(msg)
        self.state = state
        self.code = code if code is not None else EXIT_BLOCKED


def _lm(cfg):
    return (cfg or {}).get("live_mutation_validation") or {}


def check_target(cfg, env):
    """Returns (url, host). Development only, explicitly allowlisted."""
    lm = _lm(cfg)
    if not lm.get("enabled"):
        raise Blocked("live mutation validation is disabled (config live_mutation_validation.enabled=false, the "
                      "default); keep unit-only validation")
    allowed_envs = lm.get("allowed_envs") or ["dev"]
    url = ((cfg.get("envs") or {}).get(env) or {}).get("graphql_url") or ""
    if env not in allowed_envs:
        raise Blocked("env %s is not in live_mutation_validation.allowed_envs %s" % (env, allowed_envs))
    if re.search(r"prod|stag", env, re.I) or re.search(r"prod|stag", url, re.I):
        raise Blocked("refused: env or URL looks like staging/production (%s); development only" % env)
    host = urlparse(url).hostname or ""
    hosts = lm.get("allowed_hosts") or []
    if not host or host not in hosts:
        raise Blocked("GraphQL host %r is not in live_mutation_validation.allowed_hosts %s" % (host, hosts))
    return url, host


def check_document(doc_text, manifest, cfg):
    try:
        defs = cv.parse_document(doc_text)
    except cv.GraphQLSyntaxError as exc:
        raise Blocked("document parse error: %s" % exc)
    ops = [d for d in defs if d["kind"] == "operation"]
    if len(ops) != 1 or ops[0]["op"] != "mutation":
        raise Blocked("document must contain exactly one mutation operation")
    frags = {d["name"]: d for d in defs if d["kind"] == "fragment"}
    roots = [s["name"] for s in cm._expand(ops[0]["selections"], frags)]
    allowed = set(manifest.get("mutation_fields") or [])
    outside = [r for r in roots if r not in allowed]
    if outside:
        raise Blocked("root field(s) %s not in the scope-approved mutation_fields %s (propose-scope)"
                      % (", ".join(outside), sorted(allowed)))
    for r in roots:
        for p in cm.denied_patterns(cfg):
            if re.search(p, r):
                raise Blocked("%s matches the maintenance/admin denylist (%s)" % (r, p))
    return defs, roots


def id_values(obj, key=None):
    out = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            out.extend(id_values(v, k))
    elif isinstance(obj, list):
        for v in obj:
            out.extend(id_values(v, key))
    elif key and ID_KEY_RE.search(key) and obj is not None:
        out.append(str(obj))
    return out


def check_prerequisites(manifest, variables, service, slug):
    mt = manifest.get("mutation_test") or {}
    fixtures = mt.get("fixtures") or []
    if not fixtures:
        raise Blocked("no test fixtures registered (ledger.py register-fixture)")
    known = {str(f["id"]) for f in fixtures}
    unknown = sorted(set(id_values(variables)) - known)
    if unknown:
        raise Blocked("variables reference ids that are not registered fixtures: %s" % ", ".join(unknown))
    cl = mt.get("cleanup")
    if not cl:
        raise Blocked("no cleanup plan registered (ledger.py set-cleanup)", state="blocked:cleanup-not-defined")
    if not cl.get("reversible"):
        raise Blocked("cleanup plan is marked not reversible: safe cleanup cannot be guaranteed",
                      state="blocked:cleanup-not-defined")
    path = os.path.join(str(zmlib.endpoint_dir(service, slug)), cl.get("file", ""))
    try:
        actual = hashlib.sha256(open(path, "rb").read()).hexdigest()
    except OSError:
        raise Blocked("cleanup plan file missing: %s" % cl.get("file"), state="blocked:cleanup-not-defined")
    if actual != cl.get("sha256"):
        raise Blocked("cleanup plan changed since it was registered", state="blocked:cleanup-not-defined")
    if not mt.get("expected_effects"):
        raise Blocked("no expected side effects declared (ledger.py add-expected-effect)")
    return fixtures, cl, mt["expected_effects"]


def action_hash(doc_text, variables, env, host, fixtures, cleanup, effects, snapshot_sql):
    blob = json.dumps({"doc": hashlib.sha256(doc_text.encode()).hexdigest(), "vars": variables, "env": env,
                       "host": host, "fixtures": fixtures, "cleanup": cleanup.get("sha256"), "effects": effects,
                       "snapshot": hashlib.sha256(snapshot_sql.encode()).hexdigest()}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def diff_snapshots(before, after, id_field):
    def key(r):
        return str(gr.project_value(r, id_field))
    b = {key(r): r for r in before or []}
    a = {key(r): r for r in after or []}
    changes = []
    for k in sorted(set(a) - set(b)):
        changes.append({"id": k, "change": "insert"})
    for k in sorted(set(b) - set(a)):
        changes.append({"id": k, "change": "delete"})
    for k in sorted(set(a) & set(b)):
        for col in sorted(set(a[k]) | set(b[k])):
            if a[k].get(col) != b[k].get(col):
                changes.append({"id": k, "change": "update", "column": col,
                                "from": b[k].get(col), "to": a[k].get(col)})
    return changes


def compare_effects(changes, expected):
    def norm(v):
        return None if v is None else str(v)
    unmatched_expected = []
    used = set()
    for e in expected:
        hit = None
        for i, c in enumerate(changes):
            if i in used or str(c["id"]) != str(e["id"]) or c["change"] != e["change"]:
                continue
            if e["change"] == "update" and (c.get("column") != e.get("column") or norm(c.get("to")) != norm(e.get("to"))):
                continue
            hit = i
            break
        if hit is None:
            unmatched_expected.append(e)
        else:
            used.add(hit)
    unexpected = [c for i, c in enumerate(changes) if i not in used]
    return {"pass": not unmatched_expected and not unexpected,
            "missing_expected": unmatched_expected, "unexpected_changes": unexpected[:20]}


def _ledger(*args):
    proc = subprocess.run([sys.executable, "-I", os.path.join(HERE, "ledger.py"), *args],
                          capture_output=True, text=True)
    return proc.returncode, (proc.stdout + proc.stderr).strip()


def run(args, cfg):
    active = zmlib.active_endpoint()
    if not active:
        raise Blocked("no active endpoint: run ledger.py activate first", code=zmlib.EXIT_USAGE)
    service, slug = active
    manifest = zmlib.read_manifest(service, slug)
    if ((manifest.get("classification") or {}).get("operation") or "query") == "query":
        raise Blocked("endpoint is not classified as mutation/mixed (ledger.py classify)")
    url, host = check_target(cfg, args.env)
    doc_path = gr.resolve_doc(cfg, args.doc, service)
    if not doc_path:
        raise Blocked("document not found: %s" % args.doc, code=zmlib.EXIT_USAGE)
    doc_text = open(doc_path, encoding="utf-8").read()
    defs, roots = check_document(doc_text, manifest, cfg)
    variables = gr.load_json_arg(args.vars) or {}
    snap_src = args.snapshot_sql[1:] if args.snapshot_sql.startswith("@") else args.snapshot_sql
    snapshot_sql = open(snap_src, encoding="utf-8").read()
    try:
        sql_readonly.validate_sql(snapshot_sql)
    except sql_readonly.SqlRejected as exc:
        raise Blocked("snapshot SQL rejected: %s" % exc)
    fixtures, cleanup, effects = check_prerequisites(manifest, variables, service, slug)
    h = action_hash(doc_text, variables, args.env, host, fixtures, cleanup, effects, snapshot_sql)
    doc_name = os.path.splitext(os.path.basename(doc_path))[0]
    plan = {"endpoint": "%s/%s" % (service, slug), "env": args.env, "host": host, "document": doc_name,
            "root_fields": roots, "variables": variables, "fixtures": fixtures,
            "cleanup": {"file": cleanup.get("file"), "sha256": cleanup.get("sha256")},
            "expected_effects": effects, "action_hash": h}

    if args.plan:
        summary = ("LIVE MUTATION on %s (%s): %s on %s; cleanup %s"
                   % (args.env, host, ",".join(roots), ",".join("%s#%s" % (f["table"], f["id"]) for f in fixtures),
                      cleanup.get("sha256", "")[:10]))[:140]
        pend = zmlib.create_pending("write_test", env=args.env, action_hash=h, summary=summary) \
            if hasattr(zmlib, "create_pending") else {"id": "stub"}
        plan["approval_id"] = pend["id"]
        zmlib.append_event(actor="script", tool=TOOL, event="mutation_plan", decision="n/a",
                           endpoint=plan["endpoint"], detail="approval=%s hash=%s" % (pend["id"], h[:12]))
        return zmlib.EXIT_OK, plan, ("plan ready; the user approves exactly this with: approve %s" % pend["id"])

    # --execute
    try:
        zmlib.require_approval("write_test", env=args.env, action_hash=h)
    except zmlib.ApprovalMissing as exc:
        raise Blocked("no granted write_test approval for this exact plan (%s); run --plan and ask the user"
                      % exc, state="blocked:approval-required", code=zmlib.EXIT_APPROVAL)
    try:
        zmlib.require_approval("db_read", env=args.env)
    except zmlib.ApprovalMissing as exc:
        raise Blocked("snapshots need db_read: %s" % exc, state="blocked:approval-required", code=zmlib.EXIT_APPROVAL)
    key = None
    try:
        headers, key = introspect.env_headers(cfg, args.env)
        db = ((cfg.get("envs") or {}).get(args.env) or {}).get("db") or {}
        before, _ = sql_readonly.run_query(db, snapshot_sql, key, max_rows=1000)
        zmlib.require_approval("write_test", env=args.env, action_hash=h, consume=True)  # single use
        resp = introspect.post_graphql(url, cv.executable_text(doc_text, defs), variables, headers,
                                       args.timeout_s, secrets=(key,))
        after, _ = sql_readonly.run_query(db, snapshot_sql, key, max_rows=1000)
    except (introspect.NetworkUnavailable, sql_readonly.DbUnavailable) as exc:
        raise Blocked("environment unavailable: %s" % introspect.scrub(exc, key), state="blocked:db",
                      code=zmlib.EXIT_ENV)
    errors = [introspect.scrub(e.get("message", e), key)[:300] for e in (resp.get("errors") or [])[:5]]
    changes = diff_snapshots(before, after, args.id_field)
    cmp_ = compare_effects(changes, effects)
    passed = cmp_["pass"] and not errors
    record = {"tool": TOOL, "plan": plan, "graphql_errors": errors, "response": resp,
              "before": before, "after": after, "changes": changes, "comparison": cmp_, "pass": passed}
    ev_path, sha = gr.save_evidence(service, slug, "mutation-" + doc_name, args.env, record)
    verdict = "PASS" if passed else "FAIL"
    claim = "dev-mutation %s %s env=%s (%d changes, %d missing expected, %d unexpected)" % (
        verdict, doc_name, args.env, len(changes), len(cmp_["missing_expected"]), len(cmp_["unexpected_changes"]))
    warn = gr.record_in_ledger(claim, "dev-mutation" if passed else "check",
                               "evidence/%s#%s" % (os.path.basename(ev_path), sha))
    ids = sorted({str(c["id"]) for c in changes} | {str(f["id"]) for f in fixtures})
    _ledger("record-side-effect", "--env", args.env, "--what", "live mutation %s (%s)" % (",".join(roots), verdict),
            "--ids", ",".join(ids), "--cleanup", "plan %s (NOT executed)" % cleanup.get("file"))
    zmlib.append_event(actor="script", tool=TOOL, event="mutation_execute", decision="allow",
                       endpoint=plan["endpoint"], detail="%s sha256=%s" % (verdict, sha[:16]))
    out = {"verdict": verdict, "evidence": ev_path, "sha256": sha, "comparison": cmp_, "graphql_errors": errors,
           "cleanup": "NOT executed - apply %s yourself" % cleanup.get("file")}
    if warn:
        out["warning"] = warn
    return (zmlib.EXIT_OK if passed else zmlib.EXIT_FINDINGS), out, (
        "%s; cleanup NOT executed: apply %s yourself%s" % (claim, cleanup.get("file"),
                                                           "" if passed else "; consider set-phase failed"))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="gql_mutation_test.py", description=__doc__.splitlines()[0])
    ap.add_argument("--env", required=True)
    ap.add_argument("--doc", required=True)
    ap.add_argument("--vars", default="{}")
    ap.add_argument("--snapshot-sql", required=True, help="@file.sql: one read-only SELECT over the fixture rows")
    ap.add_argument("--id-field", default="in_record_id")
    ap.add_argument("--timeout-s", type=int, default=60)
    ap.add_argument("--json", action="store_true")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--plan", action="store_true")
    g.add_argument("--execute", action="store_true")
    args = ap.parse_args(argv)
    try:
        cfg = zmlib.load_config()
    except (Exception, SystemExit) as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    try:
        code, out, line = run(args, cfg)
    except Blocked as exc:
        try:
            zmlib.append_event(actor="script", tool=TOOL, event="mutation_refused", decision="deny",
                               detail=str(exc)[:200])
        except Exception:
            pass
        msg = {"verdict": "REFUSED", "reason": str(exc), "suggested_state": exc.state}
        print(json.dumps(msg, indent=1) if args.json else
              "REFUSED: %s\nsuggested: ledger.py set-phase %s --reason \"...\"" % (exc, exc.state), file=sys.stdout)
        return exc.code
    except (OSError, ValueError) as exc:
        print("usage error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    print(json.dumps(out, indent=1, default=str) if args.json else line)
    return code


if __name__ == "__main__":
    sys.exit(main())
