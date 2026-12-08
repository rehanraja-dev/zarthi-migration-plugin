#!/usr/bin/env python3
"""Introspect the live PostGraphile schema of an env (approval net_read) and print chosen types.

The committed postgraphile-v5/schema.graphql is stale; this caches the live schema to
ledger cache/schema-<env>.json. With a fresh cache no network call is made.
"""
import argparse
import datetime
import json
import os
import socket
import sys
import urllib.error
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zmlib  # noqa: E402

TOOL = "introspect"
MAX_TEXT_LINES = 150

_TYPEREF = "kind name ofType { kind name ofType { kind name ofType { kind name ofType { kind name " \
           "ofType { kind name ofType { kind name ofType { kind name } } } } } } }"
INTROSPECTION_QUERY = (
    "query IntrospectionQuery { __schema { queryType { name } mutationType { name } "
    "subscriptionType { name } types { kind name "
    "fields(includeDeprecated: true) { name args { name type { %s } defaultValue } type { %s } } "
    "inputFields { name type { %s } defaultValue } enumValues(includeDeprecated: true) { name } "
    "possibleTypes { name } } } }" % (_TYPEREF, _TYPEREF, _TYPEREF))


class NetworkUnavailable(Exception):
    pass


class GraphQLRequestError(Exception):
    pass


def scrub(text, *secrets):
    text = str(text)
    for s in secrets:
        if s:
            text = text.replace(s, "<redacted>")
    return text


def env_headers(cfg, env):
    """(headers, secret) for an env: x-app-id from the service yaml (never printed), x-user-id."""
    ecfg = (cfg.get("envs") or {}).get(env)
    if not ecfg:
        raise KeyError("env %s not in config" % env)
    src = ecfg.get("app_key_source") or {}
    key = zmlib.read_secret(src.get("service"), src.get("property"))
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["x-app-id"] = key
    uuid_src = ecfg.get("user_uuid_source") or ""
    uuid = cfg.get(uuid_src.split(":", 1)[1]) if uuid_src.startswith("config:") else None
    if uuid:
        headers["x-user-id"] = uuid
    else:  # mirrors the shared PostGraphile client when no user id is known
        headers["x-skip-permission"] = "true"
    return headers, key


def post_graphql(url, query, variables, headers, timeout=60, secrets=()):
    """POST a GraphQL request; returns the decoded JSON body. Raises NetworkUnavailable for
    transport failures (exit 75) and GraphQLRequestError for HTTP 4xx / undecodable bodies."""
    body = json.dumps({"query": query, "variables": variables or {}}).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        detail = scrub(exc.read()[:300].decode("utf-8", "replace") if hasattr(exc, "read") else "", *secrets)
        if exc.code >= 500:
            raise NetworkUnavailable("HTTP %s from server: %s" % (exc.code, detail))
        raise GraphQLRequestError("HTTP %s: %s" % (exc.code, detail))
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as exc:
        raise NetworkUnavailable(scrub(getattr(exc, "reason", exc), *secrets))
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        raise GraphQLRequestError("response is not JSON")


def cache_path(env):
    return os.path.join(str(zmlib.ledger_root()), "cache", "schema-%s.json" % env)


def fetch_schema(cfg, env, timeout=60):
    url = ((cfg.get("envs") or {}).get(env) or {}).get("graphql_url")
    if not url:
        raise KeyError("envs.%s.graphql_url missing" % env)
    headers, key = env_headers(cfg, env)
    resp = post_graphql(url, INTROSPECTION_QUERY, None, headers, timeout, secrets=(key,))
    if resp.get("errors") or not (resp.get("data") or {}).get("__schema"):
        msg = "; ".join(str(e.get("message", e)) for e in resp.get("errors") or [])[:300]
        raise GraphQLRequestError(scrub(msg or "no __schema in response", key))
    data = {"env": env, "url": url,
            "fetched_at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds"),
            "schema": resp["data"]["__schema"]}
    path = cache_path(env)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)
    return data


def load_or_fetch(cfg, env, refresh=False):
    """(cache_dict, fetched_bool). Fetch requires a granted net_read approval for env."""
    path = cache_path(env)
    if not refresh and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return json.load(fh), False
    zmlib.require_approval("net_read", env=env)
    return fetch_schema(cfg, env), True


def _tref(t):
    if not t:
        return "?"
    if t.get("kind") == "NON_NULL":
        return _tref(t.get("ofType")) + "!"
    if t.get("kind") == "LIST":
        return "[" + _tref(t.get("ofType")) + "]"
    return t.get("name") or "?"


CONNECTION_ARGS = {"first", "last", "offset", "before", "after", "condition", "filter", "orderBy"}


def describe_types(schema, names, full=False):
    """Fields of the named types. Compact by default (pilot fix 6): standard connection arguments are
    shown as `(…)`, and many-to-many shortcut connections are counted, not listed. --full prints all."""
    by_name = {t["name"]: t for t in schema.get("types") or []}
    lines = []
    for n in names:
        t = by_name.get(n)
        if not t:
            close = sorted(k for k in by_name if n.lower() in k.lower())[:8]
            lines.append("%s: not in schema%s" % (n, (" (similar: %s)" % ", ".join(close)) if close else ""))
            continue
        lines.append("%s %s" % (t.get("kind", "").lower(), n))
        hidden_m2m = 0
        for f in t.get("fields") or []:
            ftype = _tref(f.get("type"))
            fargs = f.get("args") or []
            if not full and ftype.rstrip("!").endswith("ManyToManyConnection"):
                hidden_m2m += 1
                continue
            if not full and fargs and {a["name"] for a in fargs} <= CONNECTION_ARGS:
                args = "…"
            else:
                args = ", ".join("%s: %s" % (a["name"], _tref(a.get("type"))) for a in fargs)
            lines.append("  %s%s: %s" % (f["name"], "(%s)" % args if args else "", ftype))
        if hidden_m2m:
            lines.append("  (+%d many-to-many shortcut connections; --full to list)" % hidden_m2m)
        for f in t.get("inputFields") or []:
            lines.append("  %s: %s" % (f["name"], _tref(f.get("type"))))
        if t.get("enumValues"):
            lines.append("  values: " + ", ".join(v["name"] for v in t["enumValues"]))
    return lines


def diff_schemas(a, b, env_a, env_b):
    ta = {t["name"]: t for t in a.get("types") or [] if not t["name"].startswith("__")}
    tb = {t["name"]: t for t in b.get("types") or [] if not t["name"].startswith("__")}
    out = {"only_%s" % env_a: sorted(set(ta) - set(tb)), "only_%s" % env_b: sorted(set(tb) - set(ta)),
           "fields": {}}
    for n in sorted(set(ta) & set(tb)):
        fa = {f["name"]: _tref(f.get("type")) for f in (ta[n].get("fields") or []) + (ta[n].get("inputFields") or [])}
        fb = {f["name"]: _tref(f.get("type")) for f in (tb[n].get("fields") or []) + (tb[n].get("inputFields") or [])}
        d = {}
        for f in sorted(set(fa) | set(fb)):
            if fa.get(f) != fb.get(f):
                d[f] = {env_a: fa.get(f), env_b: fb.get(f)}
        if d:
            out["fields"][n] = d
    return out


def _event(**fields):
    try:
        zmlib.append_event(**dict({"actor": "script", "tool": TOOL, "decision": "n/a"}, **fields))
    except Exception as exc:
        print("warning: could not append event: %s" % exc, file=sys.stderr)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="introspect.py", description=__doc__.splitlines()[0])
    ap.add_argument("--env", required=True)
    ap.add_argument("--types", help="comma-separated type names to print")
    ap.add_argument("--refresh", action="store_true", help="re-fetch even if cached")
    ap.add_argument("--diff-env", help="list types/fields present in one env only")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--full", action="store_true", help="print every argument and many-to-many connection")
    args = ap.parse_args(argv)
    try:
        cfg = zmlib.load_config()
    except (Exception, SystemExit) as exc:  # zmlib.ConfigMissing is a SystemExit
        print("config error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    envs = [args.env] + ([args.diff_env] if args.diff_env else [])
    caches = {}
    try:
        for env in envs:
            caches[env], fetched = load_or_fetch(cfg, env, args.refresh)
            _event(event="introspect", detail="env=%s fetched=%s" % (env, fetched))
    except zmlib.ApprovalMissing as exc:
        _event(event="introspect", decision="deny", detail="approval missing")
        print("needs approval net_read: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_APPROVAL
    except KeyError as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    except NetworkUnavailable as exc:
        _event(event="introspect", detail="network unavailable")
        print("environment unavailable: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_ENV
    except GraphQLRequestError as exc:
        print("introspection failed: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_FINDINGS
    except Exception as exc:  # secret lookup etc. (e.g. zmlib.SecretUnavailable); message never holds the key
        print("config error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    main_schema = caches[args.env]["schema"]
    if args.diff_env:
        d = diff_schemas(main_schema, caches[args.diff_env]["schema"], args.env, args.diff_env)
        if args.json:
            print(json.dumps(d, indent=1))
        else:
            lines = []
            for k in ("only_%s" % args.env, "only_%s" % args.diff_env):
                lines.append("%s: %d types%s" % (k, len(d[k]), (": " + ", ".join(d[k][:40])) if d[k] else ""))
            for t, fs in d["fields"].items():
                for f, v in fs.items():
                    lines.append("  %s.%s  %s=%s  %s=%s" % (t, f, args.env, v[args.env], args.diff_env, v[args.diff_env]))
            if len(lines) > MAX_TEXT_LINES:
                lines = lines[:MAX_TEXT_LINES] + ["... %d more (use --json)" % (len(lines) - MAX_TEXT_LINES)]
            print("\n".join(lines))
        return zmlib.EXIT_FINDINGS if (d["fields"] or any(d[k] for k in d if k.startswith("only_"))) else zmlib.EXIT_OK
    names = [n.strip() for n in (args.types or "").split(",") if n.strip()]
    if args.json:
        by_name = {t["name"]: t for t in main_schema.get("types") or []}
        print(json.dumps({n: by_name.get(n) for n in names} if names else
                         {"env": args.env, "fetched_at": caches[args.env].get("fetched_at"),
                          "types": len(main_schema.get("types") or [])}, indent=1))
        return zmlib.EXIT_OK
    lines = ["schema %s (fetched %s): %d types" % (args.env, caches[args.env].get("fetched_at"),
                                                   len(main_schema.get("types") or []))]
    lines += describe_types(main_schema, names, full=args.full) if names else ["(use --types T1,T2 to print fields)"]
    if len(lines) > MAX_TEXT_LINES:
        lines = lines[:MAX_TEXT_LINES] + ["... %d more (use --json)" % (len(lines) - MAX_TEXT_LINES)]
    print("\n".join(lines))
    return zmlib.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
