#!/usr/bin/env python3
"""Level 1 static validation for GraphQL mutation (and query response) documents. No network, no DB.

Builds on check_variables (parser, schema cache, Java DTO reader). Checks, per operation:
  - operation type and name; mutation root fields exist on the schema's Mutation type;
  - PostGraphile V5 `input:` argument present; required input-object fields provided (literal object,
    or the request DTO's nested class when `input: $var`); DTO fields unknown to the input type
    (the server rejects unknown input fields);
  - variable types vs schema and request DTO names (reused from check_variables) plus nullability
    (non-null variable backed by a nullable Java type);
  - payload selection present and selecting a data field; response DTO vs selection (missing/extra
    fields, nested classes);
  - several root mutation fields in one request (transaction sharing is an ASSUMPTION);
  - maintenance/admin function denylist (config live_mutation_validation.denied_field_patterns).

Usage: check_mutation.py <doc.graphql> [--dto Req.java[:Inner]] [--response-dto Resp.java[:Inner]]
                         [--schema-env dev] [--json]
Exit: 0 clean (warnings allowed) · 1 errors · 2 usage.
"""
import argparse
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zmlib  # noqa: E402
import check_variables as cv  # noqa: E402

TOOL = "check_mutation.py"
DEFAULT_DENIED = [r"(?i)^zm", r"(?i)cleanup", r"(?i)^fn(regenerate|fix)", r"(?i)fixddl", r"(?i)^etl",
                  r"(?i)pipeline", r"(?i)refresh", r"(?i)truncate", r"(?i)drop", r"(?i)regenerate"]
BOXED = {"Long", "Integer", "Short", "Byte", "Double", "Float", "Boolean", "Character", "String",
         "BigDecimal", "BigInteger", "Object", "JsonNode", "UUID", "LocalDate", "LocalDateTime", "OffsetDateTime",
         "Instant", "Date"}
PRIMITIVE = {"long", "int", "short", "byte", "double", "float", "boolean", "char"}
PAYLOAD_META = {"clientMutationId", "query", "__typename"}


class RawIndex:
    """Input-object fields with their defaults (check_variables.Schema drops defaultValue)."""

    def __init__(self, raw):
        sch = raw.get("schema") or raw.get("__schema") or (raw.get("data") or {}).get("__schema") or raw
        self.inputs = {}
        self.kinds = {}
        for t in sch.get("types") or []:
            self.kinds[t["name"]] = t.get("kind")
            if t.get("inputFields") is not None:
                self.inputs[t["name"]] = {f["name"]: (cv._conv_typeref(f.get("type")), f.get("defaultValue") is not None)
                                          for f in t.get("inputFields") or []}

    def required(self, input_type):
        return sorted(n for n, (t, has_def) in (self.inputs.get(input_type) or {}).items()
                      if t and t["kind"] == "nonnull" and not has_def)


def load_raw(env):
    _, path = cv.load_schema(env)
    if not os.path.isfile(path):
        return None, None, path
    with open(path, encoding="utf-8") as fh:
        raw = json.load(fh)
    return cv.Schema(raw), RawIndex(raw), path


def denied_patterns(cfg):
    lm = (cfg or {}).get("live_mutation_validation") or {}
    return lm.get("denied_field_patterns") or DEFAULT_DENIED


def _java_simple(jtype):
    """List<Foo> / Set<Foo> / Foo[] / pkg.Outer.Foo -> Foo."""
    t = re.sub(r"\[\]$", "", jtype or "")
    mo = re.search(r"<([^<>]+)>$", t)
    if mo:
        t = mo.group(1).split(",")[-1]
    return t.strip().split(".")[-1]


def _read_class(spec):
    path, _, cls = spec.partition(":")
    cls = cls or os.path.splitext(os.path.basename(path))[0]
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    return path, cls, text


def check_response_mapping(res, op, frags, schema, resp_spec):
    """Selection tree vs response DTO classes (nested static classes in the same file)."""
    try:
        path, cls, text = _read_class(resp_spec)
    except OSError as exc:
        res["errors"].append("response dto unreadable: %s" % exc)
        return

    def walk(sels, class_name, where, parent_type):
        fields, _ = cv.dto_fields(text, class_name)
        if fields is None:
            res["info"].append("response class %s not in %s: nested check skipped at %s"
                               % (class_name, os.path.basename(path), where or "<root>"))
            return
        selected = set()
        for s in _expand(sels, frags):
            key = s["alias"] or s["name"]
            if key == "__typename":
                continue
            selected.add(key)
            here = (where + "." if where else "") + key
            if key not in fields:
                res["errors"].append("response: %s is selected but %s has no field %s (value dropped)"
                                     % (here, class_name, key))
                continue
            fdef = schema.field(parent_type, s["name"]) if (schema and parent_type) else None
            if s["selections"]:
                child_type = cv.named_type(fdef["type"]) if fdef else None
                walk(s["selections"], _java_simple(fields[key]), here, child_type)
        for extra in sorted(set(fields) - selected):
            res["info"].append("response: %s.%s is not selected (always null)" % (class_name, extra))

    root = schema.roots.get(op["op"]) if schema else None
    walk(op["selections"], cls, "", root)
    res["response_dto"] = {"path": path, "class": cls}


def _expand(sels, frags, seen=frozenset()):
    out = []
    for s in sels:
        if s["kind"] == "field":
            out.append(s)
        elif s["kind"] == "inline":
            out.extend(_expand(s["selections"], frags, seen))
        elif s["kind"] == "spread" and s["name"] in frags and s["name"] not in seen:
            out.extend(_expand(frags[s["name"]]["selections"], frags, seen | {s["name"]}))
    return out


def check_input_dto(res, op, var_name, input_type, rindex, dto_spec):
    """`input: $var` -> the request DTO field for $var must be a class covering the input type."""
    try:
        path, cls, text = _read_class(dto_spec)
    except OSError as exc:
        res["errors"].append("dto unreadable: %s" % exc)
        return
    fields, _ = cv.dto_fields(text, cls)
    if not fields or var_name not in fields:
        return  # missing variable field is reported by check_variables' DTO check
    inner = _java_simple(fields[var_name])
    inner_fields, _ = cv.dto_fields(text, inner)
    if inner_fields is None:
        res["info"].append("$%s DTO type %s not in %s: input-field check skipped" % (var_name, inner, os.path.basename(path)))
        return
    known = rindex.inputs.get(input_type) or {}
    for req in rindex.required(input_type):
        if req not in inner_fields:
            res["errors"].append("$%s (%s): required input field %s missing in DTO %s" % (var_name, input_type, req, inner))
    for extra in sorted(set(inner_fields) - set(known)):
        res["errors"].append("$%s (%s): DTO %s field %s is not an input field (server rejects unknown fields)"
                             % (var_name, input_type, inner, extra))


def check_nullability(res, op, dto_spec):
    try:
        _, cls, text = _read_class(dto_spec)
    except OSError:
        return
    fields, _ = cv.dto_fields(text, cls)
    for v in op["vars"]:
        jt = (fields or {}).get(v["name"])
        if not jt:
            continue
        simple = _java_simple(jt)
        if v["type"]["kind"] == "nonnull" and (simple in BOXED or simple[:1].isupper()) and v["default"] is None:
            res["warnings"].append("$%s is %s but DTO field is %s (nullable): a null value fails the request; "
                                   "set it on every path" % (v["name"], cv.type_str(v["type"]), jt))
        elif v["type"]["kind"] != "nonnull" and simple in PRIMITIVE:
            res["info"].append("$%s is nullable but DTO field is primitive %s: null can never be sent" % (v["name"], jt))


def check_mutation_op(res, op, frags, schema, rindex, cfg, dto_spec):
    roots = _expand(op["selections"], frags)
    if not roots:
        res["errors"].append("mutation %s selects no root field" % op["name"])
        return
    if len(roots) > 1:
        res["warnings"].append("%d root mutation fields in one request (%s): they run in order; whether they "
                               "share one transaction is an ASSUMPTION - verify or split"
                               % (len(roots), ", ".join(r["name"] for r in roots)))
    pats = denied_patterns(cfg)
    mroot = schema.roots.get("mutation") if schema else None
    declared = {v["name"]: v for v in op["vars"]}
    for r in roots:
        for p in pats:
            if re.search(p, r["name"]):
                res["errors"].append("%s matches the maintenance/admin denylist (%s): not a migration target "
                                     "without explicit user approval" % (r["name"], p))
                break
        fdef = schema.field(mroot, r["name"]) if mroot else None
        output = schema.types.get(cv.named_type(fdef["type"]), {}) if fdef else {}
        leaf = output.get("kind") in ("SCALAR", "ENUM")
        if leaf and r["selections"]:
            res["errors"].append("%s: scalar or enum result cannot have a selection set" % r["name"])
        elif not leaf and r["selections"]:
            data_fields = [s for s in _expand(r["selections"], frags) if s["name"] not in PAYLOAD_META]
            if not data_fields:
                res["warnings"].append("%s: payload selects no data field (void function, or result not read?)"
                                       % r["name"])
        elif not leaf and not r["selections"]:
            if fdef:
                res["errors"].append("%s: payload needs a selection set" % r["name"])
            elif schema is None:
                res["warnings"].append("%s: use the live schema to verify the scalar or object result" % r["name"])
        if schema is None:
            continue
        if fdef is None:
            res["errors"].append("%s is not a field of %s in the live schema" % (r["name"], mroot or "Mutation"))
            continue
        args = dict(r["args"])
        for aname, atype in fdef["args"].items():
            if atype and atype["kind"] == "nonnull" and aname not in args:
                res["errors"].append("%s: required argument %s missing" % (r["name"], aname))
        for aname in args:
            if aname not in fdef["args"]:
                res["errors"].append("%s: unknown argument %s" % (r["name"], aname))
        inp = args.get("input")
        itype = cv.named_type(fdef["args"]["input"]) if "input" in fdef["args"] else None
        if inp is not None and itype and rindex:
            if inp["kind"] == "object":
                given = {n for n, _ in inp["fields"]}
                for req in rindex.required(itype):
                    if req not in given:
                        res["errors"].append("%s: required input field %s missing" % (r["name"], req))
            elif inp["kind"] == "var" and dto_spec and inp["name"] in declared:
                check_input_dto(res, op, inp["name"], itype, rindex, dto_spec)


def check(doc_path, schema=None, rindex=None, cfg=None, dto_spec=None, resp_spec=None):
    res = cv.check_document(doc_path, cv._service_root_for(doc_path, cfg), dto_spec, schema)
    res.setdefault("mutation", {})
    if any(e.startswith("parse:") for e in res["errors"]):
        return res
    with open(doc_path, encoding="utf-8") as fh:
        defs = cv.parse_document(fh.read())
    ops = [d for d in defs if d["kind"] == "operation"]
    frags = {d["name"]: d for d in defs if d["kind"] == "fragment"}
    if not ops:
        return res
    op = ops[0]
    res["info"] = [i for i in res["info"] if "not replayable" not in i]
    if op["op"] == "subscription":
        res["errors"].append("subscription operations are not supported by the migration workflow")
    if op["op"] == "mutation":
        if not op["name"]:
            res["errors"].append("anonymous mutation: name the operation (PascalCase of the document name)")
        check_mutation_op(res, op, frags, schema, rindex, cfg, dto_spec)
        res["mutation"] = {"root_fields": [r["name"] for r in _expand(op["selections"], frags)]}
    if dto_spec:
        check_nullability(res, op, dto_spec)
    if resp_spec:
        check_response_mapping(res, op, frags, schema, resp_spec)
    if schema is None:
        res["warnings"].append("no schema cache: field, argument and input checks skipped (run introspect.py)")
    return res


def main(argv=None):
    ap = argparse.ArgumentParser(prog=TOOL, description=__doc__.splitlines()[0])
    ap.add_argument("doc")
    ap.add_argument("--dto", help="request DTO .java[:Inner]")
    ap.add_argument("--response-dto", help="response DTO .java[:Inner]")
    ap.add_argument("--schema-env", help="schema cache env (introspect.py)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if not os.path.isfile(args.doc):
        print("document not found: %s" % args.doc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    try:
        cfg = zmlib.load_config()
    except (Exception, SystemExit):
        cfg = {}
    schema = rindex = None
    if args.schema_env:
        schema, rindex, path = load_raw(args.schema_env)
        if schema is None:
            print("note: no schema cache at %s (run introspect.py --env %s)" % (path, args.schema_env), file=sys.stderr)
    res = check(args.doc, schema, rindex, cfg, args.dto, args.response_dto)
    try:
        zmlib.append_event(actor="script", tool=TOOL, decision="n/a", event="check_mutation",
                           detail="%s errors=%d" % (res["name"], len(res["errors"])))
    except Exception:
        pass
    if args.json:
        print(json.dumps(res, indent=1, default=str))
    else:
        print(cv.summarize([res]))
    return zmlib.EXIT_FINDINGS if res["errors"] else zmlib.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
