#!/usr/bin/env python3
"""Endpoint parity for write units (v0.6.0): legacy HTTP baseline -> migrated response -> comparison.

A write endpoint is migrated only after its real legacy HTTP response was captured, and validated only
when the migrated endpoint returns the same response and the same database side effects. Unit tests and
direct GraphQL mutation tests never substitute for this comparison.

Subcommands (one active unit; scenarios, fixture sets, snapshot SQL, written tables and normalization
rules are declared with ledger.py parity-* first):
  plan          validate one capture and create a single-use `endpoint_write` approval bound to its exact
                action hash (request, target, code ref, fixture set, snapshot, cleanup, rules). No network.
  capture       with that approval and db_read: pre-snapshot -> (migrated: pre-state must equal the
                baseline's under the fixture mapping) -> consume approval + mark the fixture set used ->
                exactly ONE HTTP call (no retry, no redirect) -> post-snapshot -> evidence. A timeout is
                `indeterminate` and still uses the fixture set. Cleanup is printed, never executed.
  compare       baseline vs migrated for a scenario: status, allowlisted headers, body (strict: exact keys
                both ways; null / missing / "" / [] / {} differ; no number-string coercion; list order),
                database changes (inserted rows paired per table), with explicit, listed normalizations.
  verify-reset  for reusing a consumed fixture set: the current state must equal its recorded pre-state.

Safety: disabled by default (config endpoint_parity.enabled); targets come from config and must be on
endpoint_parity.allowed_hosts; names or URLs that look like staging/production are refused; capture is
main-session only (guard) and never reuses a fixture set without a verified reset.

Usage: endpoint_parity.py plan|capture --scenario S --role baseline|migrated --fixture-set NAME
                         --target T --code-ref SHA [--db-env dev] [--timeout-s 30] [--json]
       endpoint_parity.py compare --scenario S [--json]
       endpoint_parity.py verify-reset --fixture-set NAME [--db-env dev] [--json]
Exit: 0 ok/pass · 1 findings (fail) · 2 usage · 75 env unavailable · 77 approval missing · 78 refused.
"""
import argparse
import base64
import datetime
import decimal
import fcntl
import hashlib
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import zmlib  # noqa: E402
import sql_readonly  # noqa: E402
import introspect  # noqa: E402
import gql_replay as gr  # noqa: E402
import gql_mutation_test as gmt  # noqa: E402

TOOL = "endpoint_parity"
EXIT_BLOCKED = getattr(zmlib, "EXIT_BLOCKED", 78)
DEFAULT_REDACT = ("authorization", "proxy-authorization", "cookie", "set-cookie", "x-app-id")
DEFAULT_HEADER_ALLOWLIST = ("content-type",)
SNAPSHOT_ROW_LIMIT = 1000
CONFIG_PLACEHOLDERS = ("dev_user_uuid",)          # non-secret config values a request template may use
PLACEHOLDER = re.compile(r"\{\{\s*(fixture|config)\.([A-Za-z0-9_]+)\s*\}\}")
MISSING = object()


class Blocked(Exception):
    def __init__(self, msg, state=None, code=None):
        super().__init__(msg)
        self.state = state or "hold:decision"
        self.code = code if code is not None else EXIT_BLOCKED


# ---------------------------------------------------------------- target and inputs
def _ep_cfg(cfg):
    return (cfg or {}).get("endpoint_parity") or {}


def check_target(cfg, target, service=None):
    """(base_url, host). Development targets only, explicitly allowlisted."""
    ep = _ep_cfg(cfg)
    if not ep.get("enabled"):
        raise Blocked("endpoint parity capture is disabled (config endpoint_parity.enabled=false, the default)")
    url = (ep.get("targets") or {}).get(target) or ""
    if not url and target == "local" and service:
        try:
            path = zmlib.service_yaml_path(service, cfg)
            port = zmlib.yaml_get(zmlib.parse_yaml(path.read_text()), "server.port")
            port = int(port)
        except (OSError, ValueError, TypeError, KeyError, zmlib.SecretUnavailable):
            port = 0
        if 1 <= port <= 65535:
            url = f"http://127.0.0.1:{port}"
    if not url:
        raise Blocked("target %r is not in endpoint_parity.targets and no local service port was found" % target)
    if re.search(r"prod|stag", target, re.I) or re.search(r"prod|stag", url, re.I):
        raise Blocked("refused: target or URL looks like staging/production (%s); development only" % target)
    u = urlparse(url)
    if (u.scheme not in ("http", "https") or not u.hostname or u.username is not None
            or u.password is not None or u.query or u.fragment):
        raise Blocked("target %s URL must be http(s)://host[:port]" % target)
    if u.hostname not in (ep.get("allowed_hosts") or []):
        raise Blocked("host %r is not in endpoint_parity.allowed_hosts %s" % (u.hostname, ep.get("allowed_hosts") or []))
    return url.rstrip("/"), u.hostname


def active_unit():
    a = zmlib.active_endpoint()
    if not a:
        raise Blocked("no active unit: run ledger.py activate first", code=zmlib.EXIT_USAGE)
    return a[0], a[1], zmlib.read_manifest(a[0], a[1])


def read_ref(service, slug, ref, what):
    if not ref:
        raise Blocked("%s not registered (ledger.py parity-*)" % what)
    path = os.path.join(str(zmlib.endpoint_dir(service, slug)), ref["file"])
    try:
        data = open(path, "rb").read()
    except OSError:
        raise Blocked("%s file missing: %s" % (what, ref["file"]))
    if hashlib.sha256(data).hexdigest() != ref["sha256"]:
        raise Blocked("%s changed since it was registered" % what)
    return data.decode("utf-8")


def fill(obj, fixtures, cfg):
    """Resolve {{fixture.KEY}} / {{config.KEY}}; a whole-string numeric fixture becomes a JSON number."""
    if isinstance(obj, dict):
        return {k: fill(v, fixtures, cfg) for k, v in obj.items()}
    if isinstance(obj, list):
        return [fill(v, fixtures, cfg) for v in obj]
    if not isinstance(obj, str):
        return obj

    def value(m):
        src, key = m.group(1), m.group(2)
        if src == "fixture":
            if key not in fixtures:
                raise Blocked("placeholder fixture.%s has no value in the fixture set" % key)
            return fixtures[key]
        if key not in CONFIG_PLACEHOLDERS:
            raise Blocked("config.%s may not be used in a request template (allowed: %s)" % (key, CONFIG_PLACEHOLDERS))
        return str(cfg.get(key) or "")

    whole = PLACEHOLDER.fullmatch(obj.strip())
    if whole:
        v = value(whole)
        return int(v) if whole.group(1) == "fixture" and v.isdigit() else v
    return PLACEHOLDER.sub(value, obj)


def sanitize_headers(headers, cfg):
    redact = set(DEFAULT_REDACT)
    redact.update(h.lower() for h in _ep_cfg(cfg).get("redact_headers") or [])
    auth_header = (_ep_cfg(cfg).get("auth") or {}).get("header")
    if auth_header:
        redact.add(auth_header.lower())
    return {k: ("<redacted>" if k.lower() in redact else v) for k, v in (headers or {}).items()}


def snapshot_rows_sql(service, slug, ep, fixtures):
    sql = read_ref(service, slug, ep.get("snapshot"), "snapshot SQL")
    tables = ep.get("write_tables") or []
    if not tables:
        raise Blocked("no written tables declared (ledger.py parity-write-tables from db_objects function/triggers)")
    missing = [t for t in tables if not re.search(r"\b%s\b" % re.escape(t), sql, re.I)]
    if missing:
        raise Blocked("snapshot SQL does not cover table(s) written by the function, nested functions or triggers: %s"
                      % ", ".join(missing))
    for v in fixtures.values():
        if not re.fullmatch(r"[0-9]{1,19}|[0-9a-fA-F-]{36}", str(v)):
            raise Blocked("fixture value %r is not a numeric id or UUID" % v)
    filled = PLACEHOLDER.sub(lambda m: fixtures[m.group(2)] if m.group(1) == "fixture" and m.group(2) in fixtures
                             else m.group(0), sql)
    if PLACEHOLDER.search(filled):
        raise Blocked("snapshot SQL has placeholders without fixture values: %s" % PLACEHOLDER.search(filled).group(0))
    try:
        sql_readonly.validate_sql(filled)
    except sql_readonly.SqlRejected as exc:
        raise Blocked("snapshot SQL rejected: %s" % exc)
    return filled


def cleanup_ref(man, service, slug):
    cl = (man.get("mutation_test") or {}).get("cleanup")
    if not cl:
        raise Blocked("no cleanup plan registered (ledger.py set-cleanup)", state="blocked:cleanup-not-defined")
    if not cl.get("reversible"):
        raise Blocked("cleanup plan is marked not reversible", state="blocked:cleanup-not-defined")
    read_ref(service, slug, {"file": cl["file"], "sha256": cl["sha256"]}, "cleanup plan")
    return cl


def git_head(cfg):
    try:
        r = subprocess.run(["git", "-C", str(zmlib.app_repo(cfg)), "rev-parse", "HEAD"], capture_output=True,
                           text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def check_code_ref(man, role, code_ref, cfg):
    """Return the in-scope worktree fingerprint used by the migrated build."""
    base = man.get("base_sha") or ""
    if not re.fullmatch(r"[0-9a-f]{7,64}", code_ref or ""):
        raise Blocked("--code-ref must be the commit the target server runs (at least 7 hex chars)", code=zmlib.EXIT_USAGE)
    if role == "baseline":
        if not base.startswith(code_ref):
            raise Blocked("a baseline must come from the legacy code: --code-ref %s is not the unit base %s"
                          % (code_ref, base[:10]))
    else:
        head = git_head(cfg)
        if not head.startswith(code_ref):
            raise Blocked("a migrated capture must come from the current branch HEAD %s (got %s)" % (head[:10], code_ref))
        try:
            worktree = zmlib.parity_worktree(cfg, man)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Blocked("cannot fingerprint the migrated working tree") from exc
        if base.startswith(code_ref) and not worktree:
            raise Blocked("the migrated capture runs the clean unit base: nothing migrated to compare")
        return worktree
    return ""


# ---------------------------------------------------------------- comparison engine
def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def strict_equal(a, b):
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(strict_equal(a[key], b[key]) for key in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(strict_equal(left, right) for left, right in zip(a, b))
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, bool) or isinstance(b, bool):
        return isinstance(a, bool) and isinstance(b, bool) and a == b
    if _num(a) and _num(b):
        return decimal.Decimal(str(a)) == decimal.Decimal(str(b))
    return type(a) is type(b) and a == b


def _shape(v):
    return re.sub(r"\d", "d", v)


def _rule_regex(path):
    return re.compile(re.escape(path).replace(r"\[\*\]", r"\[\d+\]") + r"\Z")


class Comparer:
    """Strict JSON comparison with explicit normalization rules; every applied rule is recorded."""

    def __init__(self, rules, fixture_map):
        self.resp_rules = [(_rule_regex(r["path"]), r["kind"], r["path"]) for r in rules.get("response") or []]
        self.db_rules = {}
        self.db_paths = {}
        for rule in rules.get("db") or []:
            table, column = rule["table"], rule["column"]
            if "path" in rule:
                full_path = "$." + column + rule["path"][1:]
                self.db_paths.setdefault(table, []).append((_rule_regex(full_path), rule["kind"]))
            else:
                self.db_rules[table, column] = rule["kind"]
        self.fixture_map = dict(fixture_map)          # baseline fixture value -> migrated fixture value
        self.id_map = dict(fixture_map)               # grows with generated ids
        self.rev = {v: k for k, v in self.id_map.items()}
        self.diffs, self.applied = [], []

    def diff(self, where, b, m, why):
        self.diffs.append({"where": where, "baseline": "<missing>" if b is MISSING else b,
                           "migrated": "<missing>" if m is MISSING else m, "why": why})

    def map_id(self, b, m, where, why):
        sb, sm = str(b), str(m)
        if sb in self.id_map:
            if self.id_map[sb] != sm:
                self.diff(where, b, m, "%s: baseline id %s maps to %s, not %s" % (why, sb, self.id_map[sb], sm))
                return False
            return True
        if sm in self.rev:
            self.diff(where, b, m, "%s: migrated id %s already mapped from %s" % (why, sm, self.rev[sm]))
            return False
        self.id_map[sb], self.rev[sm] = sm, sb
        return True

    def apply(self, kind, b, m, where):
        if b is None and m is None:
            return True
        if b is None or m is None or isinstance(b, bool) or isinstance(m, bool):
            self.diff(where, b, m, "%s normalization: null/boolean on one side" % kind)
            return False
        if kind == "timestamp":
            ok = (isinstance(b, str) and isinstance(m, str) and _shape(b) == _shape(m)) or (_num(b) and _num(m))
            if not ok:
                self.diff(where, b, m, "timestamp normalization: formats differ")
                return False
        else:
            if type(b) is not type(m):
                self.diff(where, b, m, "%s normalization: types differ" % kind)
                return False
            if kind == "fixture-id":
                if self.fixture_map.get(str(b), str(b)) != str(m):
                    self.diff(where, b, m, "fixture-id normalization: %s is not the mapped fixture of %s" % (m, b))
                    return False
            elif not self.map_id(b, m, where, "generated-id"):
                return False
        self.applied.append({"where": where, "kind": kind, "baseline": b, "migrated": m})
        return True

    def resp_kind(self, path):
        for rx, kind, _ in self.resp_rules:
            if rx.match(path):
                return kind
        return None

    def compare(self, b, m, path="$", kind_of=None):
        kind_of = kind_of or self.resp_kind
        if isinstance(b, dict) and isinstance(m, dict):
            for k in b:
                if k not in m:
                    self.diff("%s.%s" % (path, k), b[k], MISSING, "field missing in migrated")
            for k in m:
                if k not in b:
                    self.diff("%s.%s" % (path, k), MISSING, m[k], "field only in migrated")
            for k in b:
                if k in m:
                    self.compare(b[k], m[k], "%s.%s" % (path, k), kind_of)
            return
        if isinstance(b, list) and isinstance(m, list):
            if len(b) != len(m):
                self.diff(path, "len %d" % len(b), "len %d" % len(m), "list length differs")
            for i, (x, y) in enumerate(zip(b, m)):
                self.compare(x, y, "%s[%d]" % (path, i), kind_of)
            return
        if isinstance(b, (dict, list)) or isinstance(m, (dict, list)):
            self.diff(path, b, m, "type differs (%s vs %s)" % (type(b).__name__, type(m).__name__))
            return
        kind = kind_of(path)
        if kind:
            self.apply(kind, b, m, path)
        elif not strict_equal(b, m):
            self.diff(path, b, m, "value differs" if type(b) is type(m) or (_num(b) and _num(m))
                      else "type differs (%s vs %s)" % (type(b).__name__, type(m).__name__))

    def compare_row(self, table, b, m, where):
        def kind_of(path):
            for pattern, kind in self.db_paths.get(table, ()):
                if pattern.fullmatch(path):
                    return kind
            col = path[2:].split(".")[0].split("[")[0] if path.startswith("$.") else None
            return self.db_rules.get((table, col))

        diff_count, applied_count = len(self.diffs), len(self.applied)
        self.compare(b, m, "$", kind_of)
        for item in self.diffs[diff_count:] + self.applied[applied_count:]:
            item["where"] = where + item["where"][1:]


# ---------------------------------------------------------------- snapshots
def row_key(r):
    if not isinstance(r, dict) or "zmig_table" not in r or "zmig_id" not in r:
        raise Blocked("snapshot rows need columns zmig_table and zmig_id (and zmig_row json or data columns)")
    return str(r["zmig_table"]), str(r["zmig_id"])


def row_data(r):
    d = r.get("zmig_row")
    if isinstance(d, str):
        try:
            d = json.loads(d)
        except ValueError:
            pass
    if isinstance(d, dict):
        return d
    return {k: v for k, v in r.items() if k not in ("zmig_table", "zmig_id")}


def diff_rows(pre, post):
    b = {row_key(r): row_data(r) for r in pre or []}
    a = {row_key(r): row_data(r) for r in post or []}
    out = []
    for k in sorted(set(a) - set(b)):
        out.append({"table": k[0], "id": k[1], "change": "insert", "row": a[k]})
    for k in sorted(set(b) - set(a)):
        out.append({"table": k[0], "id": k[1], "change": "delete"})
    for k in sorted(set(a) & set(b)):
        for col in sorted(set(a[k]) | set(b[k])):
            before, after = b[k].get(col, MISSING), a[k].get(col, MISSING)
            if not strict_equal(before, after):
                change = {"table": k[0], "id": k[1], "change": "update", "column": col}
                if before is not MISSING:
                    change["from"] = before
                if after is not MISSING:
                    change["to"] = after
                out.append(change)
    return out


def effects_check(changes, effects):
    missing = [e for e in effects or [] if not any(
        c["table"] == e["table"] and c["change"] == e["change"] and (not e.get("column") or c.get("column") == e["column"])
        for c in changes)]
    unexpected = changes if not effects else []
    return {"pass": not missing and not unexpected, "missing_expected": missing, "unexpected": unexpected}


def _sort_id(v):
    return (0, int(v), "") if str(v).isdigit() else (1, 0, str(v))


def compare_changes(cmp_, bch, mch):
    """Pair inserted rows per table (id order), then compare every change under the id mapping."""
    tables = sorted({c["table"] for c in bch + mch})
    for t in tables:
        bi = sorted([c["id"] for c in bch if c["table"] == t and c["change"] == "insert"], key=_sort_id)
        mi = sorted([c["id"] for c in mch if c["table"] == t and c["change"] == "insert"], key=_sort_id)
        if len(bi) != len(mi):
            cmp_.diff("db:%s" % t, "%d inserts" % len(bi), "%d inserts" % len(mi), "insert count differs")
        for x, y in zip(bi, mi):
            cmp_.map_id(x, y, "db:%s#%s" % (t, x), "inserted row pairing")

    def key(c, mapped):
        cid = cmp_.id_map.get(c["id"], c["id"]) if mapped else c["id"]
        return c["table"], cid, c["change"], c.get("column")
    bk = {key(c, True): c for c in bch}
    mk = {key(c, False): c for c in mch}
    for k in sorted(set(bk) - set(mk), key=str):
        cmp_.diff("db:%s#%s %s %s" % (k[0], bk[k]["id"], k[2], k[3] or ""), bk[k].get("to", bk[k]["change"]), MISSING,
                  "change missing in migrated")
    for k in sorted(set(mk) - set(bk), key=str):
        cmp_.diff("db:%s#%s %s %s" % (k[0], k[1], k[2], k[3] or ""), MISSING, mk[k].get("to", mk[k]["change"]),
                  "change only in migrated")
    for k in sorted(set(bk) & set(mk), key=str):
        b, m = bk[k], mk[k]
        where = "db:%s#%s" % (k[0], b["id"])
        if b["change"] == "insert":
            cmp_.compare_row(k[0], b["row"], m["row"], where)
        elif b["change"] == "update":
            for field in ("from", "to"):
                left = {k[3]: b[field]} if field in b else {}
                right = {k[3]: m[field]} if field in m else {}
                cmp_.compare_row(k[0], left, right, f"{where} {field}")


def compare_states(rules, fixture_map, pre_b, pre_m):
    """Pre-state equivalence: set B rows must equal set A rows under the fixture mapping and db rules."""
    cmp_ = Comparer(rules, fixture_map)
    b = {row_key(r): row_data(r) for r in pre_b or []}
    m = {row_key(r): row_data(r) for r in pre_m or []}
    used = set()
    for (t, i), row in sorted(b.items()):
        mid = fixture_map.get(i, i)
        if (t, mid) not in m:
            cmp_.diff("pre:%s#%s" % (t, i), "row", MISSING, "row missing in the migrated fixture set")
            continue
        used.add((t, mid))
        cmp_.compare_row(t, row, m[(t, mid)], "pre:%s#%s" % (t, i))
    for k in sorted(set(m) - used):
        cmp_.diff("pre:%s#%s" % k, MISSING, "row", "extra row in the migrated fixture set")
    return cmp_


# ---------------------------------------------------------------- HTTP (one call, no retry, no redirect)
class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def http_call(method, url, headers, body, timeout):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)
    try:
        try:
            response = opener.open(req, timeout=timeout)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            status = response.code
            rh = {name.lower(): response.headers.get_all(name) for name in response.headers.keys()}
            raw = response.read()
    except (OSError, http.client.HTTPException) as exc:
        return {"outcome": "indeterminate", "error": type(exc).__name__}
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        parsed, body_kind = base64.b64encode(raw).decode("ascii"), "base64"
    else:
        try:
            parsed, body_kind = (json.loads(text), "json") if raw else (None, "empty")
        except ValueError:
            parsed, body_kind = text, "text"
    return {"outcome": "captured", "status": status, "headers": {k.lower(): v for k, v in rh.items()},
            "body": parsed, "body_kind": body_kind, "body_sha256": hashlib.sha256(raw).hexdigest()}


# ---------------------------------------------------------------- plan / capture
def prepare(args, cfg):
    service, slug, man = active_unit()
    if ((man.get("classification") or {}).get("operation") or "query") == "query":
        raise Blocked("unit is not classified as mutation/mixed (ledger.py classify)")
    st = zmlib.parity_status(man)
    if st != "required":
        raise Blocked("endpoint parity is not required for this unit (status %s)" % st)
    ep = man.get("endpoint_parity") or {}
    sc = (ep.get("scenarios") or {}).get(args.scenario)
    if not sc:
        raise Blocked("unknown scenario %s (ledger.py parity-scenario)" % args.scenario, code=zmlib.EXIT_USAGE)
    expected_status = zmlib.parity_expected_status(sc)
    if expected_status is None:
        raise Blocked("register the scenario again with an HTTP status at the start of --expect",
                      code=zmlib.EXIT_USAGE)
    fs = (ep.get("fixture_sets") or {}).get(args.fixture_set)
    if not fs:
        raise Blocked("unknown fixture set %s (ledger.py parity-fixture-set)" % args.fixture_set, code=zmlib.EXIT_USAGE)
    if fs["scenario"] != args.scenario or fs["role"] != args.role:
        raise Blocked("fixture set %s is for scenario %s role %s" % (args.fixture_set, fs["scenario"], fs["role"]))
    if fs.get("consumed"):
        raise Blocked("fixture set %s was already used: a non-idempotent call is never replayed blindly; register a "
                      "new equivalent set or run verify-reset after resetting it yourself" % args.fixture_set)
    base_url, host = check_target(cfg, args.target, service)
    if args.db_env != "dev":
        raise Blocked("endpoint parity snapshots require the dev database environment")
    worktree = check_code_ref(man, args.role, args.code_ref, cfg)
    norm_text = read_ref(service, slug, ep.get("normalization"), "normalization rules")
    norm_sha = ep["normalization"]["sha256"]
    baseline = None
    definition = zmlib.parity_definition(man, args.scenario)
    caps = zmlib.parity_captures(man, args.scenario)
    if args.role == "migrated":
        bl = [c for c in caps if zmlib.parity_baseline_matches(c, sc)]
        if not bl:
            raise Blocked("no captured baseline for scenario %s: capture the legacy response first" % args.scenario)
        baseline = bl[-1]
        if args.db_env != baseline["db_env"]:
            raise Blocked("db-env must match the baseline capture")
        bfs = ep["fixture_sets"][baseline["fixture_set"]]
        if sorted(bfs["fixtures"]) != sorted(fs["fixtures"]):
            raise Blocked("fixture set keys differ from the baseline set %s" % baseline["fixture_set"])
    snapshot_sql = snapshot_rows_sql(service, slug, ep, fs["fixtures"])
    template = json.loads(read_ref(service, slug, sc["request"], "request template for %s" % args.scenario))
    req = fill(template, fs["fixtures"], cfg)
    unknown = sorted(set(gmt.id_values(req.get("body"))) - {str(v) for v in fs["fixtures"].values()})
    if unknown:
        raise Blocked("request body references ids that are not in fixture set %s: %s" % (args.fixture_set,
                                                                                         ", ".join(unknown)))
    cl = cleanup_ref(man, service, slug)
    recovery = baseline_recovery(ep, args, fs, cl) if args.role == "baseline" else None
    request = {"method": req["method"].upper(), "path": req["path"], "headers": req.get("headers") or {},
               "body": req.get("body")}
    db_hash = database_fingerprint(cfg, args.db_env)
    if baseline and baseline["db_hash"] != db_hash:
        raise Blocked("database configuration changed since the baseline; recapture the baseline")
    h = hashlib.sha256(json.dumps({
        "role": args.role, "scenario": args.scenario, "fixture_set": args.fixture_set, "fixtures": fs["fixtures"],
        "target": args.target, "url": base_url + request["path"], "code_ref": args.code_ref, "request": request,
        "snapshot": hashlib.sha256(snapshot_sql.encode()).hexdigest(), "cleanup": cl["sha256"],
        "definition": definition, "db_env": args.db_env, "db_hash": db_hash, "auth": _ep_cfg(cfg).get("auth"),
        "reset": fs.get("resets", 0), "marker": fs["marker"], "worktree": worktree, "recovery": recovery,
    }, sort_keys=True).encode()).hexdigest()
    plan = {"unit": "%s/%s" % (service, slug), "scenario": args.scenario, "expect": sc["expect"],
            "expected_status": expected_status, "role": args.role,
            "fixture_set": args.fixture_set, "fixtures": fs["fixtures"], "target": args.target, "host": host,
            "url": base_url + request["path"], "method": request["method"], "code_ref": args.code_ref,
            "request": dict(request, headers=sanitize_headers(request["headers"], cfg)),
            "write_tables": ep.get("write_tables"), "cleanup": cl["file"], "normalization_sha": norm_sha,
            "definition": definition, "db_env": args.db_env, "worktree": worktree,
            "build_ref_source": "declared by the operator", "recovery": recovery,
            "action_hash": h}
    return {"service": service, "slug": slug, "man": man, "ep": ep, "sc": sc, "fs": fs, "url": base_url,
            "request": request, "snapshot_sql": snapshot_sql, "norm": json.loads(norm_text), "norm_sha": norm_sha,
            "cleanup": cl, "hash": h, "plan": plan, "baseline": baseline,
            "definition": definition, "db_hash": db_hash}


def baseline_recovery(ep, args, fs, cleanup):
    pairs = {name: fixture for name, fixture in ep["fixture_sets"].items()
             if fixture["scenario"] == args.scenario and fixture["role"] == "migrated" and not fixture.get("consumed")}
    if args.paired_set:
        pairs = {name: fixture for name, fixture in pairs.items() if name == args.paired_set}
    if len(pairs) != 1:
        raise Blocked("register one available migrated fixture set or choose it with --paired-set before the baseline")
    name, pair = next(iter(pairs.items()))
    values, after = fs["fixtures"], pair["fixtures"]
    if values.keys() != after.keys():
        raise Blocked("baseline and migrated fixture sets must use the same fixture keys")
    # Shared lookup IDs are common. If a write key is declared, it must refer to a fresh record.
    write_keys = set(fs.get("write_keys") or ()) | set(pair.get("write_keys") or ())
    overlap = (values == after or any(values[key] == after[key] for key in write_keys))
    plan = {"mode": "restore" if overlap else "separate", "paired_set": name, "paired_fixtures": after}
    if overlap:
        recovery = (ep.get("recovery") or {}).get(args.scenario)
        if not recovery or recovery.get("cleanup_sha") != cleanup["sha256"]:
            raise Blocked("the fixture sets share writable records. Use separate fixtures or record a restore owner "
                          "and confirmation for the current cleanup plan with ledger.py parity-recovery",
                          state="blocked:cleanup-not-defined")
        plan["restore"] = recovery
    return plan


def database_fingerprint(cfg, env):
    db = ((cfg.get("envs") or {}).get(env) or {}).get("db") or {}
    identity = {key: db.get(key) for key in ("host", "port", "dbname", "database", "user")}
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def save_evidence(service, slug, name, record):
    ev = os.path.join(str(zmlib.endpoint_dir(service, slug)), "evidence")
    os.makedirs(ev, exist_ok=True)
    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    fname = "%s-%s.json" % (re.sub(r"[^A-Za-z0-9-]", "-", name), ts)
    data = json.dumps(record, indent=1, sort_keys=True, default=str).encode("utf-8")
    with open(os.path.join(ev, fname), "wb") as fh:
        fh.write(data)
    return "evidence/" + fname, hashlib.sha256(data).hexdigest()


def load_evidence(service, slug, ref):
    return json.loads(read_ref(service, slug, ref, "evidence %s" % ref.get("file")))


def fixture_map(ep, baseline_set, migrated_set):
    b, m = ep["fixture_sets"][baseline_set]["fixtures"], ep["fixture_sets"][migrated_set]["fixtures"]
    return {str(b[k]): str(m[k]) for k in b if k in m}


def run_snapshot(cfg, db_env, sql):
    key = None
    try:
        _, key = introspect.env_headers(cfg, db_env)
        db = ((cfg.get("envs") or {}).get(db_env) or {}).get("db") or {}
        rows, truncated = sql_readonly.run_query(db, sql, key, max_rows=SNAPSHOT_ROW_LIMIT)
        if truncated:
            raise Blocked("snapshot exceeds %d rows; narrow the fixture query" % SNAPSHOT_ROW_LIMIT)
        keys = [row_key(row) for row in rows]
        if len(keys) != len(set(keys)):
            raise Blocked("snapshot contains duplicate (zmig_table, zmig_id) rows")
        return rows
    except (introspect.NetworkUnavailable, sql_readonly.DbUnavailable, sql_readonly.QueryFailed) as exc:
        raise Blocked("environment unavailable: %s" % introspect.scrub(exc, key), state="blocked:db", code=zmlib.EXIT_ENV)


def recovery_permissions(cfg):
    """Read catalog grants for the configured dev login without exercising any write."""
    _, _, man = active_unit()
    tables = (man.get("endpoint_parity") or {}).get("write_tables") or []
    if not tables:
        raise Blocked("declare the affected tables with ledger.py parity-write-tables")
    try:
        zmlib.require_approval("db_read", env="dev", cfg=cfg)
    except zmlib.ApprovalMissing as exc:
        raise Blocked(f"restore permissions check needs db_read: {exc}", code=zmlib.EXIT_APPROVAL) from exc
    relations = []
    for name in tables:
        if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)?", name):
            raise Blocked(f"invalid relation name: {name}", code=zmlib.EXIT_USAGE)
        relations.append(name if "." in name else "public." + name)
    source = ", ".join(f"('{relation}')" for relation in relations)
    grants = ", ".join(f"pg_catalog.has_table_privilege(column1, '{verb}') AS can_{verb.lower()}"
                       for verb in ("SELECT", "INSERT", "UPDATE", "DELETE"))
    query = f"SELECT column1 AS relation, {grants}, pg_catalog.row_security_active(column1) AS rls_active FROM (VALUES {source}) AS restore_targets"
    db = cfg["envs"]["dev"]["db"]
    try:
        rows, _ = sql_readonly.run_query(db, query, None, max_rows=len(relations))
    except (sql_readonly.DbUnavailable, sql_readonly.QueryFailed) as exc:
        raise Blocked("could not inspect dev restore permissions", code=zmlib.EXIT_ENV) from exc
    return {"db_env": "dev", "configured_login": rows,
            "note": "Table grants alone do not confirm row visibility or trigger behavior during a restore."}


def check_service_ready(url):
    target = urlparse(url)
    if target.hostname not in ("localhost", "127.0.0.1", "::1"):
        return "remote target configured"
    port = target.port or (443 if target.scheme == "https" else 80)
    try:
        with socket.create_connection((target.hostname, port), timeout=3):
            pass
    except OSError as exc:
        raise Blocked(f"local service is not listening at {target.hostname}:{port}", code=zmlib.EXIT_ENV) from exc
    return "local service listening"


def check_capture_inputs(ctx, args, cfg):
    readiness = check_service_ready(ctx["url"])
    try:
        zmlib.require_approval("db_read", env=args.db_env)
    except zmlib.ApprovalMissing as exc:
        raise Blocked(f"snapshots need db_read: {exc}", state="blocked:approval-required",
                      code=zmlib.EXIT_APPROVAL) from exc
    pre = run_snapshot(cfg, args.db_env, ctx["snapshot_sql"])
    recovery = ctx["plan"]["recovery"]
    comparison = None
    if args.role == "migrated":
        baseline = load_evidence(ctx["service"], ctx["slug"], ctx["baseline"])
        mapping = fixture_map(ctx["ep"], ctx["baseline"]["fixture_set"], args.fixture_set)
        comparison = compare_states(ctx["norm"], mapping, baseline["pre_state"], pre)
    elif recovery["mode"] == "separate":
        pair = recovery["paired_set"]
        sql = snapshot_rows_sql(ctx["service"], ctx["slug"], ctx["ep"], recovery["paired_fixtures"])
        pair_rows = run_snapshot(cfg, args.db_env, sql)
        mapping = fixture_map(ctx["ep"], args.fixture_set, pair)
        comparison = compare_states(ctx["norm"], mapping, pre, pair_rows)
    if comparison and comparison.diffs:
        first = comparison.diffs[0]
        raise Blocked(f"fixture sets are not equivalent before the call ({len(comparison.diffs)} differences, "
                      f"first at {first['where']}: {first['why']})")
    check = {"ready": True, "service": readiness, "recovery": recovery,
             "equivalent": True if comparison else None, "normalizations": comparison.applied if comparison else []}
    return pre, check


def do_capture(ctx, args, cfg):
    service, slug, h = ctx["service"], ctx["slug"], ctx["hash"]
    try:
        zmlib.require_approval("endpoint_write", env=args.target, action_hash=h)
    except zmlib.ApprovalMissing as exc:
        raise Blocked("no granted endpoint_write approval for this exact plan (%s); run plan and ask the user" % exc,
                      state="blocked:approval-required", code=zmlib.EXIT_APPROVAL)
    pre, pre_check = check_capture_inputs(ctx, args, cfg)
    # point of no return: consume the single-use approval and mark the fixture set used BEFORE the call
    zmlib.require_approval("endpoint_write", env=args.target, action_hash=h, consume=True)
    man = zmlib.read_manifest(service, slug)
    man["endpoint_parity"]["fixture_sets"][args.fixture_set]["consumed"] = True
    zmlib.write_manifest(service, slug, man)
    req = ctx["request"]
    headers = dict(req["headers"])
    if req["body"] is not None:
        headers.setdefault("Content-Type", "application/json")
    auth = _ep_cfg(cfg).get("auth") or {}
    if auth.get("header") and auth.get("env_var") and os.environ.get(auth["env_var"]):
        headers[auth["header"]] = os.environ[auth["env_var"]]
    resp = http_call(req["method"], ctx["url"] + req["path"], headers, req["body"], args.timeout_s)
    try:
        post = run_snapshot(cfg, args.db_env, ctx["snapshot_sql"])
    except Blocked as exc:
        post, resp["post_snapshot_error"] = None, str(exc)
    changes = diff_rows(pre, post) if post is not None else []
    eff = effects_check(changes, ctx["sc"].get("effects"))
    if "headers" in resp:
        resp["headers"] = sanitize_headers(resp["headers"], cfg)
    record = {"tool": TOOL, "plan": ctx["plan"], "request": ctx["plan"]["request"], "response": resp,
              "pre_state": pre, "post_state": post, "changes": changes, "effects": eff, "pre_state_check": pre_check,
              "env": {"target": args.target, "db_env": args.db_env, "db_hash": ctx["db_hash"], "code_ref": args.code_ref,
                      "code_ref_note": "declared by the user: the commit the target server runs"},
              "captured_at": zmlib.iso()}
    ref, sha = save_evidence(service, slug, "endpoint-%s-%s" % (args.role, args.scenario), record)
    outcome = resp["outcome"]
    status_matches = resp.get("status") == ctx["plan"]["expected_status"]
    ok = outcome == "captured" and status_matches and eff["pass"] and post is not None
    man = zmlib.read_manifest(service, slug)
    pe = man["endpoint_parity"]
    cap = {"id": "cap-%d" % (len(pe.get("captures") or []) + 1), "scenario": args.scenario, "role": args.role,
           "fixture_set": args.fixture_set, "file": ref, "sha256": sha, "outcome": outcome,
           "status": resp.get("status"), "changes_count": len(changes), "target": args.target, "code_ref": args.code_ref, "norm_sha": ctx["norm_sha"],
           "snapshot_sha": ctx["ep"]["snapshot"]["sha256"], "effects_pass": eff["pass"], "verified": outcome == "captured" and post is not None,
           "definition": ctx["definition"], "db_env": args.db_env, "db_hash": ctx["db_hash"],
           "worktree": ctx["plan"]["worktree"], "ts": zmlib.iso()}
    pe.setdefault("captures", []).append(cap)
    pe["fixture_sets"][args.fixture_set]["pre_state"] = {"file": ref, "sha256": sha}
    zmlib.write_manifest(service, slug, man)
    kind = "endpoint-baseline" if (args.role == "baseline" and ok) else "check"
    claim = "endpoint %s scenario %s: %s HTTP %s (expected %s), %d db changes" % (
        args.role, args.scenario, ctx["plan"]["method"], resp.get("status", "-"),
        ctx["plan"]["expected_status"], len(changes))
    if not ok:
        claim += " [findings: %s]" % ", ".join(reason for applies, reason in (
            (outcome != "captured", outcome),
            (outcome == "captured" and not status_matches, "unexpected HTTP status"),
            (post is None, "post-snapshot unavailable"),
            (not eff["pass"], "database effects differ from expectation"),
        ) if applies)
    warn = gr.record_in_ledger(claim, kind, "%s#%s" % (ref, sha))
    ids = sorted({c["id"] for c in changes} | {str(v) for v in ctx["fs"]["fixtures"].values()})
    gmt._ledger("record-side-effect", "--env", args.db_env, "--what", "endpoint %s call %s (%s)" % (
        args.role, args.scenario, outcome), "--ids", ",".join(ids), "--cleanup",
        "plan %s (NOT executed)" % ctx["cleanup"]["file"])
    zmlib.append_event(actor="script", tool=TOOL, event="endpoint_capture", decision="allow",
                       endpoint="%s/%s" % (service, slug), detail="%s %s %s sha256=%s" % (
                           args.role, args.scenario, outcome, sha[:16]))
    out = {"capture": cap, "outcome": outcome, "status": resp.get("status"), "changes": len(changes),
           "effects": eff, "evidence": ref, "sha256": sha,
           "cleanup": "NOT executed - apply %s yourself" % ctx["cleanup"]["file"]}
    if warn:
        out["warning"] = warn
    line = "%s; evidence %s; cleanup NOT executed: apply %s yourself" % (claim, ref, ctx["cleanup"]["file"])
    return (zmlib.EXIT_OK if ok else zmlib.EXIT_FINDINGS), out, line


# ---------------------------------------------------------------- compare / verify-reset
def do_compare(args, cfg):
    service, slug, man = active_unit()
    ep = man.get("endpoint_parity") or {}
    caps = zmlib.parity_captures(man, args.scenario)
    bl = [c for c in caps if c["role"] == "baseline"]
    mg = [c for c in caps if c["role"] == "migrated"]
    if not bl or not mg:
        raise Blocked("scenario %s needs a captured baseline and a captured migrated response" % args.scenario,
                      code=zmlib.EXIT_USAGE)
    b_cap, m_cap = bl[-1], mg[-1]
    if b_cap["db_env"] != m_cap["db_env"] or b_cap["db_hash"] != m_cap["db_hash"]:
        raise Blocked("baseline and migrated captures used different database configurations")
    rules = json.loads(read_ref(service, slug, ep["normalization"], "normalization rules"))
    b, m = load_evidence(service, slug, b_cap), load_evidence(service, slug, m_cap)
    mapping = fixture_map(ep, b_cap["fixture_set"], m_cap["fixture_set"])
    pre = compare_states(rules, mapping, b["pre_state"], m["pre_state"])
    cmp_ = Comparer(rules, mapping)
    cmp_.diffs.extend(pre.diffs)
    cmp_.applied.extend(pre.applied)
    compare_changes(cmp_, b["changes"], m["changes"])
    br, mr = b["response"], m["response"]
    if br["status"] != mr["status"]:
        cmp_.diff("http.status", br["status"], mr["status"], "HTTP status differs")
    allow = [x.lower() for x in (_ep_cfg(cfg).get("header_allowlist") or DEFAULT_HEADER_ALLOWLIST)]
    for hname in allow:
        hb, hm = br["headers"].get(hname, MISSING), mr["headers"].get(hname, MISSING)
        if hb != hm:
            cmp_.diff("http.header.%s" % hname, hb, hm, "header differs")
    if br.get("body_kind") != mr.get("body_kind"):
        cmp_.diff("http.body", br.get("body_kind"), mr.get("body_kind"), "body kind differs (json/text/empty)")
    else:
        cmp_.compare(br.get("body"), mr.get("body"), "$")
    scenario = (ep.get("scenarios") or {}).get(args.scenario) or {}
    expected = zmlib.parity_expected_status(scenario)
    for name, rec in (("baseline", b), ("migrated", m)):
        if rec["response"]["status"] != expected:
            cmp_.diff("http.status.%s" % name, expected, rec["response"]["status"], "unexpected HTTP status")
        effects = effects_check(rec["changes"], scenario.get("effects"))
        if not effects["pass"]:
            cmp_.diff("effects.%s" % name, scenario.get("effects"), effects, "database effects differ from expectation")
    passed = not cmp_.diffs
    report = {"tool": TOOL, "scenario": args.scenario, "pass": passed,
              "baseline": {"capture": b_cap["id"], "file": b_cap["file"], "sha256": b_cap["sha256"]},
              "migrated": {"capture": m_cap["id"], "file": m_cap["file"], "sha256": m_cap["sha256"]},
              "status": {"expected": expected, "baseline": br["status"], "migrated": mr["status"]},
              "differences": cmp_.diffs, "normalizations_applied": cmp_.applied, "id_map": cmp_.id_map,
              "normalization_sha": b_cap["norm_sha"], "compared_at": zmlib.iso()}
    ref, sha = save_evidence(service, slug, "endpoint-parity-%s" % args.scenario, report)
    md = ["# Endpoint parity %s: %s" % (args.scenario, "PASS" if passed else "FAIL"),
          "baseline %s (%s) vs migrated %s (%s); HTTP %s vs %s" % (b_cap["id"], b_cap["sha256"][:12], m_cap["id"],
                                                                 m_cap["sha256"][:12], br["status"], mr["status"]),
          "", "## Differences (%d)" % len(cmp_.diffs)]
    md += ["- %s: %s (baseline %r, migrated %r)" % (d["where"], d["why"], d["baseline"], d["migrated"])
           for d in cmp_.diffs[:50]] or ["- none"]
    md += ["", "## Normalizations applied (%d)" % len(cmp_.applied)]
    md += ["- %s: %s %r -> %r" % (a["where"], a["kind"], a["baseline"], a["migrated"]) for a in cmp_.applied] or ["- none"]
    ev_dir = os.path.join(str(zmlib.endpoint_dir(service, slug)), "evidence")
    md_name = ref.split("/", 1)[1].replace(".json", ".md")
    with open(os.path.join(ev_dir, md_name), "w", encoding="utf-8") as fh:
        fh.write("\n".join(md) + "\n")
    man = zmlib.read_manifest(service, slug)
    man["endpoint_parity"].setdefault("comparisons", []).append(
        {"scenario": args.scenario, "baseline": b_cap["id"], "migrated": m_cap["id"], "pass": passed,
         "file": ref, "sha256": sha, "differences": len(cmp_.diffs), "normalizations": len(cmp_.applied),
         "code_ref": m_cap["code_ref"], "worktree": m_cap["worktree"], "ts": zmlib.iso()})
    zmlib.write_manifest(service, slug, man)
    claim = "endpoint parity %s scenario %s: %d differences, %d normalizations" % (
        "PASS" if passed else "FAIL", args.scenario, len(cmp_.diffs), len(cmp_.applied))
    warn = gr.record_in_ledger(claim, "endpoint-parity" if passed else "check", "%s#%s" % (ref, sha))
    zmlib.append_event(actor="script", tool=TOOL, event="endpoint_compare", decision="n/a",
                       endpoint="%s/%s" % (service, slug), detail="%s %s" % (args.scenario, "PASS" if passed else "FAIL"))
    out = {"pass": passed, "differences": cmp_.diffs[:20], "normalizations_applied": cmp_.applied,
           "evidence": ref, "report_md": "evidence/" + md_name, "sha256": sha}
    if warn:
        out["warning"] = warn
    return (zmlib.EXIT_OK if passed else zmlib.EXIT_FINDINGS), out, claim + "; report evidence/" + md_name


def do_verify_reset(args, cfg):
    service, slug, man = active_unit()
    ep = man.get("endpoint_parity") or {}
    fs = (ep.get("fixture_sets") or {}).get(args.fixture_set)
    if not fs:
        raise Blocked("unknown fixture set %s" % args.fixture_set, code=zmlib.EXIT_USAGE)
    if not fs.get("consumed") or not fs.get("pre_state"):
        raise Blocked("fixture set %s has not been used; nothing to verify" % args.fixture_set, code=zmlib.EXIT_USAGE)
    try:
        zmlib.require_approval("db_read", env=args.db_env)
    except zmlib.ApprovalMissing as exc:
        raise Blocked("verify-reset needs db_read: %s" % exc, state="blocked:approval-required", code=zmlib.EXIT_APPROVAL)
    rec = load_evidence(service, slug, fs["pre_state"])
    db_hash = rec["env"].get("db_hash")
    if db_hash is None:
        original = next((cap for cap in ep.get("captures") or [] if cap["file"] == fs["pre_state"]["file"]), {})
        db_hash = original.get("db_hash")
    if (rec["env"]["db_env"] != args.db_env or db_hash != database_fingerprint(cfg, args.db_env)
            or rec["plan"]["definition"] != zmlib.parity_definition(man, fs["scenario"])):
        raise Blocked("verify-reset requires the original database configuration and scenario definition")
    now = run_snapshot(cfg, args.db_env, snapshot_rows_sql(service, slug, ep, fs["fixtures"]))
    ident = {str(v): str(v) for v in fs["fixtures"].values()}
    cmp_ = compare_states({}, ident, rec["pre_state"], now)
    ok = not cmp_.diffs
    if ok:
        man = zmlib.read_manifest(service, slug)
        f = man["endpoint_parity"]["fixture_sets"][args.fixture_set]
        f["consumed"], f["resets"] = False, (f.get("resets") or 0) + 1
        zmlib.write_manifest(service, slug, man)
    claim = "fixture set %s reset %s (%d differences)" % (args.fixture_set, "verified" if ok else "NOT verified",
                                                         len(cmp_.diffs))
    gr.record_in_ledger(claim, "check", "endpoint_parity.py verify-reset")
    return (zmlib.EXIT_OK if ok else zmlib.EXIT_FINDINGS), {"verified": ok, "differences": cmp_.diffs[:20]}, claim


# ---------------------------------------------------------------- main
def main(argv=None):
    ap = argparse.ArgumentParser(prog="endpoint_parity.py", description=__doc__.splitlines()[0])
    sp = ap.add_subparsers(dest="cmd", required=True)
    for name in ("plan", "preflight", "capture"):
        p = sp.add_parser(name)
        p.add_argument("--scenario", required=True)
        p.add_argument("--role", required=True, choices=["baseline", "migrated"])
        p.add_argument("--fixture-set", required=True)
        p.add_argument("--paired-set", help="choose the planned migrated fixture set for a baseline")
        p.add_argument("--target", required=True)
        p.add_argument("--code-ref", required=True)
        p.add_argument("--db-env", default="dev")
        p.add_argument("--timeout-s", type=int, default=30)
        p.add_argument("--json", action="store_true")
    p = sp.add_parser("recovery-check", help="inspect the dev login's table grants and active RLS")
    p.add_argument("--json", action="store_true")
    p = sp.add_parser("compare")
    p.add_argument("--scenario", required=True)
    p.add_argument("--json", action="store_true")
    p = sp.add_parser("verify-reset")
    p.add_argument("--fixture-set", required=True)
    p.add_argument("--db-env", default="dev")
    p.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        cfg = zmlib.load_config()
    except (Exception, SystemExit) as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    try:
        if args.cmd == "recovery-check":
            out = recovery_permissions(cfg)
            code, line = zmlib.EXIT_OK, json.dumps(out, indent=2)
        elif args.cmd == "preflight":
            _, out = check_capture_inputs(prepare(args, cfg), args, cfg)
            code, line = zmlib.EXIT_OK, "preflight passed: " + out["service"]
        elif args.cmd == "plan":
            ctx = prepare(args, cfg)
            p = ctx["plan"]
            summary = ("ENDPOINT %s %s on %s (%s), %s scenario %s, fixture set %s, cleanup %s"
                       % (p["method"], p["request"]["path"], args.target, p["host"], args.role, args.scenario,
                          args.fixture_set, ctx["cleanup"]["sha256"][:10]))[:160]
            pend = zmlib.create_pending("endpoint_write", env=args.target, action_hash=ctx["hash"], summary=summary, dedupe=True)
            p["approval_id"] = pend["id"]
            zmlib.append_event(actor="script", tool=TOOL, event="endpoint_plan", decision="n/a",
                               endpoint=p["unit"], detail="approval=%s hash=%s" % (pend["id"], ctx["hash"][:12]))
            code, out, line = zmlib.EXIT_OK, p, "plan ready; the user approves exactly this with: approve %s" % pend["id"]
        else:
            # Serialize evidence operations so one fixture cannot be reserved by concurrent captures.
            with (zmlib.ledger_root(cfg) / "endpoint-parity.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                if args.cmd == "capture":
                    code, out, line = do_capture(prepare(args, cfg), args, cfg)
                elif args.cmd == "compare":
                    code, out, line = do_compare(args, cfg)
                else:
                    code, out, line = do_verify_reset(args, cfg)
    except Blocked as exc:
        try:
            zmlib.append_event(actor="script", tool=TOOL, event="endpoint_refused", decision="deny", detail=str(exc)[:200])
        except Exception:
            pass
        msg = {"verdict": "REFUSED", "reason": str(exc), "suggested_state": exc.state}
        print(json.dumps(msg, indent=1, default=str) if args.json else
              "REFUSED: %s\nsuggested: ledger.py set-phase %s --reason \"...\"" % (exc, exc.state))
        return exc.code
    except (OSError, ValueError, KeyError) as exc:
        print("usage error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    print(json.dumps(out, indent=1, default=str) if args.json else line)
    return code


if __name__ == "__main__":
    sys.exit(main())
