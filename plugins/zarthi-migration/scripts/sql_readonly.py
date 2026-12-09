#!/usr/bin/env python3
"""Run ONE read-only SELECT against an env database (approval db_read) and print JSON rows.

The statement is checked by a strict parser (single SELECT / WITH ... SELECT, no write or
session keywords, allowlisted functions only, no psql meta-commands or variables), then run in
a READ ONLY transaction that is rolled back. The app key is set via a psql variable inside the
stdin script: never in argv, never printed, scrubbed from errors.
"""
import argparse
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zmlib  # noqa: E402

TOOL = "sql_readonly"
MAX_TEXT_LINES = 150

FORBIDDEN = {
    "insert", "update", "delete", "merge", "copy", "do", "call", "create", "alter", "drop", "grant",
    "revoke", "truncate", "vacuum", "lock", "set", "reset", "listen", "notify",
    # extra: statements that write, change session state or execute code
    "into", "execute", "prepare", "deallocate", "discard", "refresh", "cluster", "reindex", "comment",
    "import", "load", "checkpoint", "begin", "commit", "rollback", "savepoint", "release", "abort",
    "analyze", "explain", "security", "unlisten", "share",
}
ALLOWED_FUNCS = {
    "count", "sum", "avg", "min", "max", "coalesce", "nullif", "lower", "upper", "trim", "length",
    "substring", "to_char", "to_timestamp", "date_trunc", "extract", "now", "abs", "round", "floor",
    "ceil", "trunc", "string_agg", "array_agg", "json_agg", "jsonb_agg", "row_number", "rank",
    "dense_rank", "lag", "lead", "greatest", "least", "concat", "concat_ws", "split_part", "position",
    "replace", "cast",
    # read-only catalog functions (v0.3.0, db_objects.py: functions, triggers, policies)
    "pg_get_functiondef", "pg_get_triggerdef", "pg_get_function_arguments", "pg_get_function_result",
    "pg_get_function_identity_arguments", "format_type", "pg_get_expr", "pg_get_viewdef", "obj_description",
    "array_to_string", "has_table_privilege", "row_security_active",
}
# keywords that may legitimately be followed by "("
PAREN_KEYWORDS = {
    "in", "exists", "any", "all", "some", "as", "values", "over", "filter", "group", "array", "row",
    "on", "and", "or", "not", "where", "select", "from", "join", "using", "by", "when", "then", "else",
    "case", "lateral", "is", "between", "like", "ilike", "distinct", "limit", "offset", "having",
    "union", "intersect", "except", "with", "sets", "rollup", "cube", "end", "order", "partition",
    "asc", "desc", "materialized", "similar", "escape", "fetch", "first", "next", "only", "recursive",
}
TYPE_MODIFIERS = {"numeric", "decimal", "varchar", "char", "character", "varying", "bit", "varbit",
                  "timestamp", "timestamptz", "time", "timetz", "interval", "float"}


class SqlRejected(Exception):
    pass


class DbUnavailable(Exception):
    pass


class QueryFailed(Exception):
    pass


# ---------------------------------------------------------------- validation
def _lex(sql):
    """Tokens (kind, value, start, end); comments become ('ws'). Raises SqlRejected."""
    toks = []
    i, n = 0, len(sql)
    while i < n:
        c = sql[i]
        if c.isspace():
            j = i
            while j < n and sql[j].isspace():
                j += 1
            toks.append(("ws", " ", i, j))
            i = j
        elif sql.startswith("--", i):
            j = sql.find("\n", i)
            j = n if j < 0 else j
            toks.append(("ws", " ", i, j))
            i = j
        elif sql.startswith("/*", i):
            depth, j = 1, i + 2
            while j < n and depth:
                if sql.startswith("/*", j):
                    depth, j = depth + 1, j + 2
                elif sql.startswith("*/", j):
                    depth, j = depth - 1, j + 2
                else:
                    j += 1
            if depth:
                raise SqlRejected("unterminated comment")
            toks.append(("ws", " ", i, j))
            i = j
        elif c == "'":
            escape = bool(toks) and toks[-1][0] == "ident" and toks[-1][1].lower() == "e" and toks[-1][3] == i
            j = i + 1
            while True:
                if j >= n:
                    raise SqlRejected("unterminated string literal")
                if escape and sql[j] == "\\":
                    j += 2
                    continue
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            toks.append(("str", sql[i:j + 1], i, j + 1))
            i = j + 1
        elif c == '"':
            j = i + 1
            while True:
                if j >= n:
                    raise SqlRejected("unterminated quoted identifier")
                if sql[j] == '"':
                    if j + 1 < n and sql[j + 1] == '"':
                        j += 2
                        continue
                    break
                j += 1
            toks.append(("qident", sql[i:j + 1], i, j + 1))
            i = j + 1
        elif c == "$":
            raise SqlRejected("dollar quoting / positional parameters are not allowed")
        elif c == "\\":
            raise SqlRejected("backslash outside a string (psql meta-command) is not allowed")
        elif c.isalpha() or c == "_":
            j = i
            while j < n and (sql[j].isalnum() or sql[j] in "_$"):
                j += 1
            toks.append(("ident", sql[i:j], i, j))
            i = j
        elif c.isdigit() or (c == "." and i + 1 < n and sql[i + 1].isdigit()):
            j = i
            while j < n and (sql[j].isalnum() or sql[j] == "."):
                j += 1
            toks.append(("num", sql[i:j], i, j))
            i = j
        elif sql.startswith("::", i):
            toks.append(("op", "::", i, i + 2))
            i += 2
        elif c == ":":
            raise SqlRejected("':' outside '::' (psql variable interpolation) is not allowed")
        else:
            toks.append(("op", c, i, i + 1))
            i += 1
    return toks


def validate_sql(sql):
    """Return the statement with comments removed and no trailing ';'. Raises SqlRejected."""
    if "\\" in sql:
        raise SqlRejected("backslashes are not allowed (psql meta-commands)")
    toks = _lex(sql)
    sig = [t for t in toks if t[0] != "ws"]
    if not sig:
        raise SqlRejected("empty statement")
    if sig[-1][0] == "op" and sig[-1][1] == ";":
        sig = sig[:-1]
        if not sig:
            raise SqlRejected("empty statement")
    if any(t[0] == "op" and t[1] == ";" for t in sig):
        raise SqlRejected("exactly one statement allowed (';' inside)")
    first = sig[0][1].lower() if sig[0][0] == "ident" else sig[0][1]
    if first not in ("select", "with"):
        raise SqlRejected("statement must start with SELECT or WITH")
    words = [t[1].lower() for t in sig if t[0] == "ident"]
    if "select" not in words:
        raise SqlRejected("no SELECT found")
    for t in sig:
        if t[0] == "ident" and t[1].lower() in FORBIDDEN:
            raise SqlRejected("forbidden keyword: %s" % t[1].upper())
    for k, t in enumerate(sig):
        if not (t[0] == "op" and t[1] == "(") or k == 0:
            continue
        prev = sig[k - 1]
        if prev[0] == "qident":
            raise SqlRejected("call of quoted identifier %s( not allowed" % prev[1])
        if prev[0] != "ident":
            continue
        name = prev[1].lower()
        before = sig[k - 2] if k >= 2 else None
        if before is not None and before[0] == "op" and before[1] == ".":
            schema = sig[k - 3][1].lower() if k >= 3 else ""
            if schema == "pg_catalog" and name in ALLOWED_FUNCS:
                continue
            raise SqlRejected("schema-qualified function not allowed: %s" % name)
        if name in ALLOWED_FUNCS or name in PAREN_KEYWORDS:
            continue
        if name in TYPE_MODIFIERS and before is not None and (
                (before[0] == "op" and before[1] == "::") or
                (before[0] == "ident" and before[1].lower() in ("as", "character", "with", "without"))):
            continue
        raise SqlRejected("function not in allowlist (or column list not supported): %s(" % prev[1])
    end = sig[-1][3]
    out = []
    for t in toks:
        if t[2] >= end:
            break
        out.append(" " if t[0] == "ws" else sql[t[2]:t[3]])
    return re.sub(r"\s+", " ", "".join(out)).strip()


# ---------------------------------------------------------------- execution
def build_script(clean_sql, app_key, max_rows, timeout_s):
    if any(ch in app_key for ch in "'\\\n\r"):
        raise DbUnavailable("app key contains characters that cannot be passed safely")
    return (
        "\\set appkey '%s'\n"
        "BEGIN READ ONLY;\n"
        "SET LOCAL statement_timeout = %d;\n"
        "SELECT CASE WHEN set_config('app.CURRENT_APP_ID', :'appkey', true) IS NULL THEN 'unset' ELSE 'ok' END;\n"
        "\\unset appkey\n"
        # The row alias must not collide with a column of the user's query: json_agg(<name>)
        # resolves a same-named column before the row alias (pilot bug: a column called "t").
        "SELECT coalesce(json_agg(\"__zmig_row__\"), '[]') FROM "
        "(SELECT * FROM (\n%s\n) \"__zmig_q__\" LIMIT %d) \"__zmig_row__\";\n"
        "ROLLBACK;\n" % (app_key, int(timeout_s * 1000), clean_sql, int(max_rows) + 1))


_CONNECT_MARKERS = ("could not connect", "connection to server", "could not translate host name",
                    "timeout expired", "connection refused", "no route to host", "network is unreachable",
                    "server closed the connection", "no password supplied", "password authentication failed",
                    "no pg_hba.conf entry")


def run_query(db, sql, app_key, max_rows=1000, timeout_s=60):
    """Validate and run. Returns (rows, truncated). Raises SqlRejected / DbUnavailable / QueryFailed."""
    clean = validate_sql(sql)
    for k in ("host", "dbname", "user"):
        if not db.get(k):
            raise DbUnavailable("envs.<env>.db.%s missing in config" % k)
    if not shutil.which("psql"):
        raise DbUnavailable("psql not found on PATH")
    script = build_script(clean, app_key or "", max_rows, timeout_s)
    argv = ["psql", "-X", "-q", "-A", "-t", "-w", "-v", "ON_ERROR_STOP=1",
            "-h", str(db["host"]), "-p", str(db.get("port") or 5432), "-d", str(db["dbname"]),
            "-U", str(db["user"]), "-f", "-"]
    env = dict(os.environ, PGCONNECT_TIMEOUT="10", PGAPPNAME="zarthi-migration-readonly")
    try:
        proc = subprocess.run(argv, input=script, capture_output=True, text=True,
                              timeout=timeout_s + 30, env=env)
    except subprocess.TimeoutExpired:
        raise DbUnavailable("psql did not finish within %ss" % (timeout_s + 30))
    except OSError as exc:
        raise DbUnavailable("psql could not start: %s" % exc)
    err = zscrub(proc.stderr or "", app_key)
    out = zscrub(proc.stdout or "", app_key)
    if proc.returncode != 0:
        low = err.lower()
        if proc.returncode == 2 or any(m in low for m in _CONNECT_MARKERS):
            raise DbUnavailable(err.strip()[:400] or "psql connection failed")
        raise QueryFailed(err.strip()[:600] or "psql exit %d" % proc.returncode)
    lines = out.splitlines()
    try:
        idx = next(i for i, l in enumerate(lines) if l.strip() in ("ok", "unset"))
    except StopIteration:
        raise QueryFailed("unexpected psql output")
    if lines[idx].strip() != "ok":
        raise QueryFailed("could not set app key")
    payload = "\n".join(lines[idx + 1:]).strip()
    try:
        rows = json.loads(payload or "[]")
    except ValueError:
        raise QueryFailed("psql output is not JSON")
    truncated = len(rows) > max_rows
    return rows[:max_rows], truncated


def zscrub(text, *secrets):
    for s in secrets:
        if s:
            text = text.replace(s, "<redacted>")
    return text


def _event(**fields):
    try:
        zmlib.append_event(**dict({"actor": "script", "tool": TOOL, "decision": "n/a"}, **fields))
    except Exception as exc:
        print("warning: could not append event: %s" % exc, file=sys.stderr)


def app_key_for(cfg, env):
    src = ((cfg.get("envs") or {}).get(env) or {}).get("app_key_source") or {}
    return zmlib.read_secret(src.get("service"), src.get("property"))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="sql_readonly.py", description=__doc__.splitlines()[0])
    ap.add_argument("--env", required=True)
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--file", help="file with one SELECT")
    g.add_argument("--query", help="one SELECT statement")
    ap.add_argument("--max-rows", type=int, default=1000)
    ap.add_argument("--timeout-s", type=int, default=60)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--check-only", action="store_true", help="validate the statement, do not connect")
    args = ap.parse_args(argv)
    if args.max_rows < 1 or args.timeout_s < 1:
        print("--max-rows and --timeout-s must be positive", file=sys.stderr)
        return zmlib.EXIT_USAGE
    try:
        sql = open(args.file, encoding="utf-8").read() if args.file else args.query
    except OSError as exc:
        print("cannot read --file: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    try:
        validate_sql(sql)
    except SqlRejected as exc:
        _event(event="sql_readonly", decision="deny", detail="rejected: %s" % str(exc)[:120])
        print("rejected: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_FINDINGS
    if args.check_only:
        print("ok: statement accepted")
        return zmlib.EXIT_OK
    try:
        cfg = zmlib.load_config()
        db = ((cfg.get("envs") or {}).get(args.env) or {}).get("db")
        if db is None:
            raise KeyError("envs.%s.db missing" % args.env)
    except (Exception, SystemExit) as exc:  # zmlib.ConfigMissing is a SystemExit
        print("config error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    try:
        zmlib.require_approval("db_read", env=args.env)
    except zmlib.ApprovalMissing as exc:
        _event(event="sql_readonly", decision="deny", detail="approval missing")
        print("needs approval db_read: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_APPROVAL
    key = None
    try:
        key = app_key_for(cfg, args.env)
        rows, truncated = run_query(db, sql, key, args.max_rows, args.timeout_s)
    except DbUnavailable as exc:
        _event(event="sql_readonly", detail="db unavailable env=%s" % args.env)
        print("environment unavailable: %s" % zscrub(str(exc), key), file=sys.stderr)
        return zmlib.EXIT_ENV
    except QueryFailed as exc:
        _event(event="sql_readonly", detail="query failed env=%s" % args.env)
        print("query failed: %s" % zscrub(str(exc), key), file=sys.stderr)
        return zmlib.EXIT_FINDINGS
    except Exception as exc:  # e.g. zmlib.SecretUnavailable; never echo the key
        print("config error: %s" % zscrub(str(exc), key), file=sys.stderr)
        return zmlib.EXIT_USAGE
    _event(event="sql_readonly", detail="env=%s rows=%d truncated=%s" % (args.env, len(rows), truncated))
    if args.json:
        print(json.dumps({"env": args.env, "count": len(rows), "truncated": truncated, "rows": rows}))
        return zmlib.EXIT_OK
    print("rows: %d%s" % (len(rows), " (truncated at --max-rows)" if truncated else ""))
    for r in rows[:MAX_TEXT_LINES - 2]:
        line = json.dumps(r, ensure_ascii=False, default=str)
        print(line if len(line) <= 400 else line[:397] + "...")
    if len(rows) > MAX_TEXT_LINES - 2:
        print("... %d more rows (use --json)" % (len(rows) - MAX_TEXT_LINES + 2))
    return zmlib.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
