#!/usr/bin/env python3
"""Read-only PostgreSQL catalog inspection for write-path analysis (approval db_read).

Subcommands (all single SELECTs through sql_readonly: read-only transaction, app key via stdin):
  functions [--like PAT] [--writes-only]   name, volatility, args, result, writes detected in the body,
                                           GraphQL exposure (from the introspection cache)
  function <name> [--max-lines N]          definition with secrets redacted
  triggers <table>                         timing, events (incl. UPDATE OF columns), function, enabled
  policies <table>                         RLS policies (expressions redacted)

Function bodies can contain secrets (e.g. a hard-coded app key in set_config): source is never
printed unredacted, and `functions` never prints bodies at all.
Exit: 0 ok · 1 findings/usage of unknown object · 2 usage · 75 DB unavailable · 77 approval missing.
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zmlib  # noqa: E402
import check_variables as cv  # noqa: E402
import introspect  # noqa: E402
import sql_readonly  # noqa: E402

TOOL = "db_objects"
IDENT = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
WRITE_RE = re.compile(r"\b(insert\s+into|update\s+[\w.\"]+\s+set|delete\s+from|merge\s+into|truncate\b)", re.I)
VOLATILITY = {"v": "VOLATILE", "s": "STABLE", "i": "IMMUTABLE"}
_SECRET_PATTERNS = [
    # set_config('app.current_app_id', '<value>', ...) -> keep the setting name, hide the value
    (re.compile(r"(set_config\s*\(\s*'[^']*'\s*,\s*)'[^']*'", re.I), r"\1'<redacted>'"),
    # key/password/token/secret = '<value>'  or  := '<value>'
    (re.compile(r"((?:key|password|passwd|secret|token|credential)\w*\s*(?:=|:=)\s*)'[^']*'", re.I),
     r"\1'<redacted>'"),
    # long opaque literals (hex / base64 / uuid-like keys)
    (re.compile(r"'[A-Za-z0-9+/=_\-]{24,}'"), "'<redacted>'"),
]


def redact(text):
    out = text or ""
    for rx, repl in _SECRET_PATTERNS:
        out = rx.sub(repl, out)
    return out


def to_camel(name):
    parts = name.split("_")
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


def exposure(schema, fn_name):
    if schema is None:
        return "unknown (no schema cache)"
    camel = to_camel(fn_name)
    for op in ("mutation", "query"):
        root = schema.roots.get(op)
        if root and schema.field(root, camel):
            return "%s field %s" % (op, camel)
    return "not exposed"


def parse_trigger(defn):
    d = defn or ""
    timing = (re.search(r"\b(BEFORE|AFTER|INSTEAD OF)\b", d) or [None, "?"])[1]
    ev_part = re.search(r"\b(?:BEFORE|AFTER|INSTEAD OF)\s+(.*?)\s+ON\s", d, re.S)
    events = []
    if ev_part:
        for chunk in re.split(r"\s+OR\s+", ev_part.group(1)):
            m = re.match(r"UPDATE\s+OF\s+(.+)", chunk.strip())
            events.append({"event": "UPDATE", "columns": [c.strip() for c in m.group(1).split(",")]} if m
                          else {"event": chunk.strip(), "columns": []})
    level = "ROW" if re.search(r"FOR\s+EACH\s+ROW", d) else "STATEMENT"
    return {"timing": timing, "events": events, "level": level}


def q(db, key, sql):
    sql_readonly.validate_sql(sql)
    rows, _ = sql_readonly.run_query(db, sql, key, max_rows=5000)
    return rows


def cmd_functions(db, key, args, schema):
    where = "n.nspname = 'public' and p.prokind = 'f'"
    if args.like:
        if not re.match(r"^[a-z0-9_%]+$", args.like):
            raise ValueError("--like accepts [a-z0-9_%] only")
        where += " and p.proname like '%s'" % args.like
    rows = q(db, key, "select p.proname as name, p.provolatile as volatility, "
                      "pg_get_function_arguments(p.oid) as args, pg_get_function_result(p.oid) as returns, "
                      "p.prosrc as src from pg_proc p join pg_namespace n on n.oid = p.pronamespace "
                      "where %s order by p.proname" % where)
    out = []
    for r in rows:
        src = r.pop("src", "") or ""
        writes = sorted({m.group(1).split()[0].upper() for m in WRITE_RE.finditer(src)})
        r["volatility"] = VOLATILITY.get(r.get("volatility"), r.get("volatility"))
        r["writes"] = writes
        r["graphql"] = exposure(schema, r["name"])
        if args.writes_only and not writes and r["volatility"] != "VOLATILE":
            continue
        out.append(r)
    return out


def cmd_function(db, key, args, schema):
    rows = q(db, key, "select p.proname as name, pg_get_functiondef(p.oid) as def from pg_proc p "
                      "join pg_namespace n on n.oid = p.pronamespace where n.nspname = 'public' "
                      "and p.proname = '%s'" % args.name)
    if not rows:
        return None
    out = []
    for r in rows:
        lines = redact(r["def"]).splitlines()
        cut = len(lines) > args.max_lines
        out.append({"name": r["name"], "definition": "\n".join(lines[:args.max_lines]) +
                    ("\n... (%d more lines)" % (len(lines) - args.max_lines) if cut else ""),
                    "writes": sorted({m.group(1).split()[0].upper() for m in WRITE_RE.finditer(r["def"] or "")}),
                    "graphql": exposure(schema, r["name"])})
    return out


def cmd_triggers(db, key, args, schema):
    rows = q(db, key, "select t.tgname as name, pg_get_triggerdef(t.oid) as def, t.tgenabled as enabled, "
                      "p.proname as function from pg_trigger t join pg_proc p on p.oid = t.tgfoid "
                      "where t.tgrelid = '%s'::regclass and not t.tgisinternal order by t.tgname" % args.table)
    for r in rows:
        r.update(parse_trigger(r.get("def")))
        r["def"] = redact(r.get("def"))
    return rows


def cmd_policies(db, key, args, schema):
    rows = q(db, key, "select policyname, cmd, permissive, roles, qual, with_check from pg_policies "
                      "where schemaname = 'public' and tablename = '%s' order by policyname" % args.table)
    for r in rows:
        for k in ("qual", "with_check"):
            r[k] = redact(r.get(k) or "")
    return rows


def render(cmd, data):
    lines = []
    if cmd == "functions":
        for r in data:
            lines.append("%-48s %-9s writes=%-20s %s" % (r["name"], r["volatility"], ",".join(r["writes"]) or "-",
                                                         r["graphql"]))
        lines.append("%d function(s)" % len(data))
    elif cmd == "function":
        for r in data:
            lines += ["-- %s (writes: %s; %s)" % (r["name"], ",".join(r["writes"]) or "none", r["graphql"]),
                      r["definition"]]
    elif cmd == "triggers":
        for r in data:
            ev = "; ".join(e["event"] + (" OF " + ",".join(e["columns"]) if e["columns"] else "") for e in r["events"])
            lines.append("%-40s %-9s %-30s %-9s fn=%s enabled=%s" % (r["name"], r["timing"], ev, r["level"],
                                                                     r["function"], r["enabled"]))
        lines.append("%d trigger(s)" % len(data))
    else:
        for r in data:
            lines.append("%s %s %s roles=%s using=%s check=%s" % (r["policyname"], r["cmd"], r["permissive"],
                                                                  r["roles"], r["qual"][:120], r["with_check"][:120]))
        lines.append("%d polic(y/ies)" % len(data))
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="db_objects.py", description=__doc__.splitlines()[0])
    ap.add_argument("--env", required=True)
    ap.add_argument("--json", action="store_true")
    sp = ap.add_subparsers(dest="cmd", required=True)
    p = sp.add_parser("functions")
    p.add_argument("--like")
    p.add_argument("--writes-only", action="store_true")
    p = sp.add_parser("function")
    p.add_argument("name")
    p.add_argument("--max-lines", type=int, default=200)
    p = sp.add_parser("triggers")
    p.add_argument("table")
    p = sp.add_parser("policies")
    p.add_argument("table")
    args = ap.parse_args(argv)
    for attr in ("name", "table"):
        v = getattr(args, attr, None)
        if v is not None and not IDENT.match(v):
            print("usage error: %s must be a lower-case SQL identifier" % attr, file=sys.stderr)
            return zmlib.EXIT_USAGE
    try:
        cfg = zmlib.load_config()
        zmlib.require_approval("db_read", env=args.env)
    except zmlib.ApprovalMissing as exc:
        print("needs approval db_read: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_APPROVAL
    except (Exception, SystemExit) as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    db = ((cfg.get("envs") or {}).get(args.env) or {}).get("db") or {}
    schema, _ = cv.load_schema(args.env)
    key = None
    try:
        _, key = introspect.env_headers(cfg, args.env)
        handler = {"functions": cmd_functions, "function": cmd_function, "triggers": cmd_triggers,
                   "policies": cmd_policies}[args.cmd]
        data = handler(db, key, args, schema)
    except sql_readonly.DbUnavailable as exc:
        print("environment unavailable: %s" % introspect.scrub(exc, key), file=sys.stderr)
        return zmlib.EXIT_ENV
    except (sql_readonly.QueryFailed, sql_readonly.SqlRejected, ValueError) as exc:
        print("query failed: %s" % introspect.scrub(exc, key), file=sys.stderr)
        return zmlib.EXIT_FINDINGS
    zmlib.append_event(actor="script", tool=TOOL, event="db_objects", decision="n/a",
                       detail="%s env=%s rows=%s" % (args.cmd, args.env, len(data or [])))
    if data is None:
        print("not found: %s" % args.name, file=sys.stderr)
        return zmlib.EXIT_FINDINGS
    print(json.dumps(data, indent=1, default=str) if args.json else render(args.cmd, data))
    return zmlib.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
