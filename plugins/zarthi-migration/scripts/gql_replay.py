#!/usr/bin/env python3
"""Replay one read-only GraphQL document on an env (approval net_read) and compare the result.

Refuses mutation/subscription documents. Comparison is typed JSON, NULL-safe (null never equals
"" or 0; never CSV). Expected data comes from --expect (JSON file, e.g. a legacy endpoint
capture) or --compare-sql (sql_readonly.py rules; approval db_read). The full result is saved
under the endpoint's evidence/ and recorded in the ledger with its sha256.
"""
import argparse
import datetime
import decimal
import hashlib
import json
import os
import random
import re
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import zmlib  # noqa: E402
import check_variables as cv  # noqa: E402
import introspect  # noqa: E402
import sql_readonly  # noqa: E402

TOOL = "gql_replay"
MAX_DIFFS = 5


# ---------------------------------------------------------------- comparison
def norm_key(k):
    return re.sub(r"[^a-z0-9]", "", str(k).lower())


def _is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _dec(v):
    try:
        return decimal.Decimal(str(v).strip())
    except (decimal.InvalidOperation, ValueError):
        return None


def scalar_equal(a, b):
    """(equal, coerced). null only equals null; bool only bool; numeric strings may equal numbers
    (PostGraphile renders BigInt/Numeric as strings) and count as coerced."""
    if a is None or b is None:
        return a is None and b is None, False
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b, False
    if _is_num(a) and _is_num(b):
        return _dec(a) == _dec(b), False
    if (_is_num(a) and isinstance(b, str)) or (_is_num(b) and isinstance(a, str)):
        da, db = _dec(a), _dec(b)
        return (da is not None and da == db), True
    return type(a) is type(b) and a == b, False


class Comparator:
    def __init__(self, max_diffs=MAX_DIFFS):
        self.diffs = []
        self.diff_count = 0
        self.coerced = 0
        self.max_diffs = max_diffs

    def add(self, path, expected, actual, why):
        self.diff_count += 1
        if len(self.diffs) < self.max_diffs:
            self.diffs.append({"path": path or "$", "expected": expected, "actual": actual, "why": why})

    def compare(self, exp, act, path=""):
        if isinstance(exp, dict) and isinstance(act, dict):
            ak = {norm_key(k): k for k in act}
            ok = True
            for k, v in exp.items():
                nk = norm_key(k)
                if nk not in ak:
                    self.add("%s.%s" % (path, k), v, "<missing>", "field missing in actual")
                    ok = False
                    continue
                ok = self.compare(v, act[ak[nk]], "%s.%s" % (path, k)) and ok
            return ok
        if isinstance(exp, list) and isinstance(act, list):
            ok = True
            if len(exp) != len(act):
                self.add(path, "len %d" % len(exp), "len %d" % len(act), "list length differs")
                ok = False
            for i, (e, a) in enumerate(zip(exp, act)):
                ok = self.compare(e, a, "%s[%d]" % (path, i)) and ok
            return ok
        if isinstance(exp, (dict, list)) or isinstance(act, (dict, list)):
            self.add(path, exp, act, "type differs")
            return False
        eq, coerced = scalar_equal(exp, act)
        if eq and coerced:
            self.coerced += 1
        if not eq:
            self.add(path, exp, act, "value differs")
        return eq


def _id_of(row, id_field):
    if not isinstance(row, dict):
        return None
    if "," in id_field:
        # Composite key (e.g. exploded parent/child rows): missing parts become "∅", so rows stay keyed.
        parts = []
        for f in id_field.split(","):
            v = project_value(row, f.strip())
            parts.append("∅" if v is None else str(v))
        return "|".join(parts)
    nk = norm_key(id_field)
    for k, v in row.items():
        if norm_key(k) == nk:
            return None if v is None else str(v)
    return None


def project_value(row, path):
    """A row's value at `path`: a literal key first (SQL aliases like "p.isMandatory"), then a dot path."""
    if not isinstance(row, dict):
        return None
    if path in row:
        return row[path]
    return get_path(row, path)


def explode_rows(rows, spec):
    """`PATH:alias` → one row per element of the list at PATH (alias = that element); a row whose list is
    empty or missing is kept once with alias = None, like a SQL LEFT JOIN."""
    path, _, alias = spec.partition(":")
    alias = alias or path.split(".")[0]
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        children = get_path(r, path)
        base = dict(r)
        if not isinstance(children, list) or not children:
            out.append(dict(base, **{alias: None}))
            continue
        for c in children:
            out.append(dict(base, **{alias: c}))
    return out


def project_rows(rows, paths):
    """Keep only the listed fields of each row, named by their path."""
    if not isinstance(rows, list):
        return rows
    return [{p: project_value(r, p) for p in paths} for r in rows]


def compare_results(expected, actual, id_field="inRecordId", sample=None):
    comp = Comparator()
    summary = {"mode": "value"}
    keyed = (isinstance(expected, list) and isinstance(actual, list) and expected and actual
             and all(_id_of(r, id_field) is not None for r in expected + actual))
    if keyed:
        e_by = {_id_of(r, id_field): r for r in expected}
        a_by = {_id_of(r, id_field): r for r in actual}
        missing = sorted(set(e_by) - set(a_by))
        extra = sorted(set(a_by) - set(e_by))
        common = sorted(set(e_by) & set(a_by))
        sampled = common
        if sample and len(common) > sample:
            sampled = sorted(random.Random(0).sample(common, sample))
        for i in missing[:MAX_DIFFS]:
            comp.add("[%s=%s]" % (id_field, i), "<row>", "<missing>", "row missing in actual")
        comp.diff_count += max(0, len(missing) - MAX_DIFFS)
        for i in extra[:MAX_DIFFS]:
            comp.add("[%s=%s]" % (id_field, i), "<missing>", "<row>", "extra row in actual")
        comp.diff_count += max(0, len(extra) - MAX_DIFFS)
        mismatched = 0
        for i in sampled:
            if not comp.compare(e_by[i], a_by[i], "[%s=%s]" % (id_field, i)):
                mismatched += 1
        summary.update(mode="keyed", expected_rows=len(expected), actual_rows=len(actual),
                       duplicate_ids=(len(expected) - len(e_by)) + (len(actual) - len(a_by)),
                       missing=len(missing), extra=len(extra), compared=len(sampled),
                       common=len(common), mismatched_rows=mismatched)
        if summary["duplicate_ids"]:
            comp.add("$", "unique %s" % id_field, "duplicates", "duplicate ids")
    else:
        if isinstance(expected, list) and isinstance(actual, list):
            summary.update(expected_rows=len(expected), actual_rows=len(actual))
        comp.compare(expected, actual)
    summary.update({"pass": comp.diff_count == 0, "diff_count": comp.diff_count,
                    "coerced_numeric_strings": comp.coerced, "diffs": comp.diffs})
    return summary


def get_path(data, path):
    if not path:
        return data
    cur = data
    for part in path.split("."):
        if isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if idx < len(cur) else None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
        if cur is None:
            return None
    return cur


def load_json_arg(value):
    if value is None:
        return None
    if value.startswith("@"):
        with open(value[1:], encoding="utf-8") as fh:
            return json.load(fh)
    return json.loads(value)


def resolve_doc(cfg, doc, service):
    if os.path.isfile(doc):
        return doc
    name = doc[:-8] if doc.endswith(".graphql") else doc
    if not service or "/" in name:
        return None
    p = os.path.join(cfg.get("app_repo", ""), "backend", "services", service,
                     cv.DOCS_DIR, name + ".graphql")
    return p if os.path.isfile(p) else None


# ---------------------------------------------------------------- evidence
def save_evidence(service, slug, doc_name, env, record):
    ev_dir = os.path.join(str(zmlib.endpoint_dir(service, slug)), "evidence")
    os.makedirs(ev_dir, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    name = "replay-%s-%s-%s.json" % (re.sub(r"[^a-z0-9-]", "-", doc_name.lower()), env, ts)
    data = json.dumps(record, indent=1, sort_keys=True, default=str).encode("utf-8")
    path = os.path.join(ev_dir, name)
    with open(path, "wb") as fh:
        fh.write(data)
    return path, hashlib.sha256(data).hexdigest()


def record_in_ledger(claim, kind, source):
    """Record via ledger.py add-evidence (Builder 1). Returns None on success, else a warning."""
    ledger = os.path.join(HERE, "ledger.py")
    if not os.path.isfile(ledger):
        return "ledger.py not found; evidence saved but not recorded"
    proc = subprocess.run([sys.executable, "-I", ledger, "add-evidence", "--claim", claim,
                           "--level", "VERIFIED", "--source", source, "--kind", kind],
                          capture_output=True, text=True)
    if proc.returncode != 0:
        return "ledger add-evidence failed: %s" % (proc.stderr or proc.stdout).strip()[:200]
    return None


def _event(**fields):
    try:
        zmlib.append_event(**dict({"actor": "script", "tool": TOOL, "decision": "n/a"}, **fields))
    except Exception as exc:
        print("warning: could not append event: %s" % exc, file=sys.stderr)


# ---------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(prog="gql_replay.py", description=__doc__.splitlines()[0])
    ap.add_argument("--env", required=True)
    ap.add_argument("--doc", required=True, help="document name (active service) or .graphql path")
    ap.add_argument("--vars", default="{}", help="variables JSON or @file.json")
    ap.add_argument("--expect", help="@file.json with the expected value (legacy capture)")
    ap.add_argument("--compare-sql", help="@file.sql: one SELECT whose JSON rows are the expected value")
    ap.add_argument("--key-path", help="dot path inside data, e.g. allRequests.nodes")
    ap.add_argument("--id-field", default="inRecordId", help="row key for keyed comparison")
    ap.add_argument("--sample", type=int, help="compare at most N common rows (default config sample_size)")
    ap.add_argument("--timeout-s", type=int, default=60)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--vars-list", help="@file.json: JSON array of variable objects; one request per item")
    ap.add_argument("--batch-key", help="with --vars-list: copy this variable into each result row as _batch")
    ap.add_argument("--explode", help="PATH:alias - one row per element of a nested list (e.g. "
                                      "participants.nodes:p); empty lists keep the parent once (LEFT JOIN)")
    ap.add_argument("--project", help="comma-separated fields/dot paths to compare (SQL may alias "
                                      "columns with the same dotted names)")
    args = ap.parse_args(argv)
    if args.expect and args.compare_sql:
        print("give at most one of --expect / --compare-sql", file=sys.stderr)
        return zmlib.EXIT_USAGE
    if args.vars_list and args.vars != "{}":
        print("give at most one of --vars / --vars-list", file=sys.stderr)
        return zmlib.EXIT_USAGE
    try:
        cfg = zmlib.load_config()
        variables = load_json_arg(args.vars) or {}
        vars_list = load_json_arg(args.vars_list) if args.vars_list else None
        if vars_list is not None and (not isinstance(vars_list, list)
                                      or not all(isinstance(v, dict) for v in vars_list)):
            raise ValueError("--vars-list must be a JSON array of objects")
        expected = load_json_arg(args.expect) if args.expect else None
        sql = None
        if args.compare_sql:
            src = args.compare_sql[1:] if args.compare_sql.startswith("@") else args.compare_sql
            with open(src, encoding="utf-8") as fh:
                sql = fh.read()
    except (OSError, ValueError, SystemExit) as exc:  # zmlib.ConfigMissing is a SystemExit
        print("usage error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    active = zmlib.active_endpoint()
    if not active:
        print("no active endpoint: run ledger.py activate first", file=sys.stderr)
        return zmlib.EXIT_USAGE
    service, slug = active
    doc_path = resolve_doc(cfg, args.doc, service)
    if not doc_path:
        print("document not found: %s" % args.doc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    with open(doc_path, encoding="utf-8") as fh:
        doc_text = fh.read()
    try:
        defs = cv.parse_document(doc_text)
    except cv.GraphQLSyntaxError as exc:
        print("document parse error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    ops = [d for d in defs if d["kind"] == "operation"]
    writes = [o for o in ops if o["op"] in ("mutation", "subscription")]
    doc_name = os.path.splitext(os.path.basename(doc_path))[0]
    if writes:
        _event(event="gql_replay", decision="deny", endpoint="%s/%s" % active,
               detail="refused %s %s" % (writes[0]["op"], doc_name))
        print("refused: %s operation; replay is read-only (use a recorded write test)" % writes[0]["op"],
              file=sys.stderr)
        return zmlib.EXIT_FINDINGS
    if len(ops) != 1:
        print("document must contain exactly one operation (found %d)" % len(ops), file=sys.stderr)
        return zmlib.EXIT_USAGE
    if sql is not None:
        try:
            sql_readonly.validate_sql(sql)
        except sql_readonly.SqlRejected as exc:
            print("--compare-sql rejected: %s" % exc, file=sys.stderr)
            return zmlib.EXIT_FINDINGS
    try:
        zmlib.require_approval("net_read", env=args.env)
        if sql is not None:
            zmlib.require_approval("db_read", env=args.env)
    except zmlib.ApprovalMissing as exc:
        _event(event="gql_replay", decision="deny", endpoint="%s/%s" % active, detail="approval missing")
        print("needs approval: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_APPROVAL
    url = ((cfg.get("envs") or {}).get(args.env) or {}).get("graphql_url")
    if not url:
        print("config error: envs.%s.graphql_url missing" % args.env, file=sys.stderr)
        return zmlib.EXIT_USAGE
    key = None
    batch_actual = None
    try:
        headers, key = introspect.env_headers(cfg, args.env)
        if vars_list is None:
            resp = introspect.post_graphql(url, cv.executable_text(doc_text, defs), variables, headers,
                                           args.timeout_s, secrets=(key,))
        else:
            # Batch mode (pilot fix 5): one request per variable set; rows are concatenated.
            responses, batch_actual = [], []
            for vs in vars_list:
                r = introspect.post_graphql(url, cv.executable_text(doc_text, defs), vs, headers,
                                            args.timeout_s, secrets=(key,))
                responses.append({"variables": vs, "response": r})
                part = get_path(r.get("data"), args.key_path)
                items = part if isinstance(part, list) else ([] if part is None else [part])
                for it in items:
                    if isinstance(it, dict) and args.batch_key:
                        it = dict(it, _batch=vs.get(args.batch_key))
                    batch_actual.append(it)
            errs = [e for x in responses for e in (x["response"].get("errors") or [])]
            resp = {"data": None, "errors": errs, "batch": responses}
            variables = {"vars_list": len(vars_list)}
        if sql is not None:
            db = ((cfg.get("envs") or {}).get(args.env) or {}).get("db") or {}
            expected, truncated = sql_readonly.run_query(db, sql, key, max_rows=100000,
                                                         timeout_s=args.timeout_s)
            if truncated:
                print("warning: SQL baseline truncated at 100000 rows", file=sys.stderr)
    except (introspect.NetworkUnavailable, sql_readonly.DbUnavailable) as exc:
        _event(event="gql_replay", endpoint="%s/%s" % active, detail="environment unavailable")
        print("environment unavailable: %s" % introspect.scrub(exc, key), file=sys.stderr)
        return zmlib.EXIT_ENV
    except (introspect.GraphQLRequestError, sql_readonly.QueryFailed) as exc:
        print("request failed: %s" % introspect.scrub(exc, key), file=sys.stderr)
        return zmlib.EXIT_FINDINGS
    except Exception as exc:  # config / secret lookup (e.g. zmlib.SecretUnavailable)
        print("config error: %s" % introspect.scrub(exc, key), file=sys.stderr)
        return zmlib.EXIT_USAGE
    errors = resp.get("errors") or []
    data = resp.get("data")
    actual = batch_actual if batch_actual is not None else get_path(data, args.key_path)
    if expected is not None and args.key_path and isinstance(expected, dict):
        for root in (expected.get("data") if isinstance(expected.get("data"), dict) else None, expected):
            v = get_path(root, args.key_path) if root is not None else None
            if v is not None:
                expected = v
                break
    if args.explode and isinstance(actual, list):
        actual = explode_rows(actual, args.explode)
    if args.project:
        paths = [p.strip() for p in args.project.split(",") if p.strip()]
        actual = project_rows(actual, paths)
        expected = project_rows(expected, paths) if isinstance(expected, list) else expected
    sample = args.sample if args.sample is not None else cfg.get("sample_size")
    if expected is not None:
        cmp_ = compare_results(expected, actual, args.id_field, sample)
    else:
        cmp_ = {"mode": "none", "pass": None, "diffs": [], "diff_count": 0,
                "actual_rows": len(actual) if isinstance(actual, list) else None}
    if errors:
        cmp_["pass"] = False
        cmp_["graphql_errors"] = [introspect.scrub(e.get("message", e), key)[:300] for e in errors[:5]]
    record = {"tool": TOOL, "env": args.env, "doc": doc_name, "doc_sha256": hashlib.sha256(
        doc_text.encode("utf-8")).hexdigest(), "variables": variables, "key_path": args.key_path,
        "id_field": args.id_field, "expected_source": "sql" if sql is not None else ("file" if args.expect else None),
        "comparison": cmp_, "response": resp, "expected": expected}
    ev_path, sha = save_evidence(service, slug, doc_name, args.env, record)
    verdict = {True: "PASS", False: "FAIL", None: "RAN (no comparison)"}[cmp_["pass"]]
    claim = "replay %s env=%s %s (diffs=%s, mode=%s)" % (doc_name, args.env, verdict,
                                                         cmp_.get("diff_count"), cmp_.get("mode"))
    kind = "replay" if cmp_["pass"] is True else "check"
    warn = record_in_ledger(claim, kind, "evidence/%s#%s" % (os.path.basename(ev_path), sha))
    _event(event="gql_replay", endpoint="%s/%s" % active, detail="%s sha256=%s" % (verdict, sha[:16]))
    out = {"verdict": verdict, "evidence": ev_path, "sha256": sha, "comparison": cmp_}
    if warn:
        out["warning"] = warn
    if args.json:
        print(json.dumps(out, indent=1, default=str))
    else:
        print("%s  %s env=%s" % (verdict, doc_name, args.env))
        counts = {k: v for k, v in cmp_.items() if k not in ("diffs", "graphql_errors", "pass")}
        print("counts: " + ", ".join("%s=%s" % kv for kv in counts.items()))
        for e in cmp_.get("graphql_errors", []):
            print("graphql error: " + e)
        for d in cmp_["diffs"]:
            print("diff %s: expected=%s actual=%s (%s)" % (d["path"], json.dumps(d["expected"], default=str)[:120],
                                                         json.dumps(d["actual"], default=str)[:120], d["why"]))
        print("evidence: %s sha256=%s" % (ev_path, sha))
        if warn:
            print("warning: " + warn)
    return zmlib.EXIT_OK if cmp_["pass"] in (True, None) else zmlib.EXIT_FINDINGS


if __name__ == "__main__":
    sys.exit(main())
