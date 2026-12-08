#!/usr/bin/env python3
"""Check GraphQL documents against request DTOs, the live schema cache and known pitfalls.

(a) operation variables vs Lombok DTO fields (@JsonProperty aware); (b) variable types vs the
argument/input types they feed (schema cache from introspect.py); (c) filter-on-id lint
(suggest condition:); (d) mutation/subscription flag; (e) document-name collision and the
number of Java call sites using the document name.
"""
import argparse
import difflib
import json
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zmlib  # noqa: E402

TOOL = "check_variables"
MAX_TEXT_LINES = 150
DOCS_DIR = "src/main/resources/graphql-documents"
JAVA_DIR = "src/main/java"


class GraphQLSyntaxError(Exception):
    pass


# ================================================================ GraphQL lexer / parser
_TOKEN_RE = re.compile(r'''
    (?P<ws>[\s,﻿]+|\#[^\n]*)
  | (?P<block>"""(?:\\"""|[\s\S])*?""")
  | (?P<string>"(?:\\.|[^"\\\n])*")
  | (?P<spread>\.\.\.)
  | (?P<punct>[!$&()\:=@\[\]{|}])
  | (?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<name>[_A-Za-z][_0-9A-Za-z]*)
''', re.X)

EXECUTABLE = {"query", "mutation", "subscription", "fragment"}
TYPE_SYSTEM = {"scalar", "type", "input", "enum", "interface", "union", "directive", "schema", "extend"}


def tokenize(text):
    toks, pos = [], 0
    while pos < len(text):
        mo = _TOKEN_RE.match(text, pos)
        if not mo:
            raise GraphQLSyntaxError("unexpected character %r at offset %d" % (text[pos], pos))
        kind = mo.lastgroup
        if kind != "ws":
            toks.append((kind, mo.group(0), mo.start(), mo.end()))
        pos = mo.end()
    return toks


class Parser:
    def __init__(self, text):
        self.text = text
        self.toks = tokenize(text)
        self.i = 0

    def peek(self, off=0):
        j = self.i + off
        return self.toks[j] if j < len(self.toks) else ("eof", "", len(self.text), len(self.text))

    def next(self):
        tok = self.peek()
        self.i += 1
        return tok

    def expect(self, value=None, kind=None):
        tok = self.next()
        if (value is not None and tok[1] != value) or (kind is not None and tok[0] != kind):
            raise GraphQLSyntaxError("expected %s, got %r at offset %d" % (value or kind, tok[1], tok[2]))
        return tok

    def at(self, value):
        tok = self.peek()
        return tok[0] in ("punct", "spread") and tok[1] == value

    # -- document
    def document(self):
        defs = []
        while self.peek()[0] != "eof":
            tok = self.peek()
            if tok[0] == "punct" and tok[1] == "{":
                start = tok[2]
                sels = self.selection_set()
                defs.append({"kind": "operation", "op": "query", "name": None, "vars": [],
                             "selections": sels, "start": start, "end": self.toks[self.i - 1][3]})
            elif tok[0] == "name" and tok[1] in ("query", "mutation", "subscription"):
                defs.append(self.operation())
            elif tok[0] == "name" and tok[1] == "fragment":
                defs.append(self.fragment())
            elif tok[0] == "name" and tok[1] in TYPE_SYSTEM:
                defs.append(self.skip_type_system())
            else:
                raise GraphQLSyntaxError("unexpected %r at offset %d" % (tok[1], tok[2]))
        return defs

    def operation(self):
        start_tok = self.next()
        name = None
        if self.peek()[0] == "name":
            name = self.next()[1]
        variables = []
        if self.at("("):
            self.next()
            while not self.at(")"):
                vtok = self.expect("$")
                vname = self.expect(kind="name")[1]
                self.expect(":")
                vtype = self.type_ref()
                default = None
                if self.at("="):
                    self.next()
                    default = self.value(const=True)
                self.directives()
                variables.append({"name": vname, "type": vtype, "default": default, "offset": vtok[2]})
            self.next()
        self.directives()
        sels = self.selection_set()
        return {"kind": "operation", "op": start_tok[1], "name": name, "vars": variables,
                "selections": sels, "start": start_tok[2], "end": self.toks[self.i - 1][3]}

    def fragment(self):
        start_tok = self.next()
        name = self.expect(kind="name")[1]
        on = self.expect(kind="name")
        if on[1] != "on":
            raise GraphQLSyntaxError("expected 'on' in fragment %s" % name)
        type_cond = self.expect(kind="name")[1]
        self.directives()
        sels = self.selection_set()
        return {"kind": "fragment", "name": name, "on": type_cond, "selections": sels,
                "start": start_tok[2], "end": self.toks[self.i - 1][3]}

    def skip_type_system(self):
        start = self.next()[2]
        depth = 0
        while self.peek()[0] != "eof":
            tok = self.peek()
            if depth == 0 and tok[0] == "name" and (tok[1] in EXECUTABLE or tok[1] in TYPE_SYSTEM) \
                    and self.i > 0 and self.toks[self.i - 1][1] not in ("on", ":", "|", "=", "@", "implements", "&"):
                break
            if depth == 0 and tok[0] == "punct" and tok[1] == "{" and self.toks[self.i - 1][0] == "name" \
                    and self.toks[self.i - 1][1] in TYPE_SYSTEM:
                break
            if tok[1] in ("{", "(", "["):
                depth += 1
            elif tok[1] in ("}", ")", "]"):
                depth -= 1
            self.next()
        return {"kind": "typesystem", "start": start, "end": self.toks[self.i - 1][3]}

    def type_ref(self):
        if self.at("["):
            self.next()
            inner = self.type_ref()
            self.expect("]")
            t = {"kind": "list", "of": inner}
        else:
            t = {"kind": "named", "name": self.expect(kind="name")[1]}
        if self.at("!"):
            self.next()
            t = {"kind": "nonnull", "of": t}
        return t

    def directives(self):
        out = []
        while self.at("@"):
            self.next()
            name = self.expect(kind="name")[1]
            args = self.arguments() if self.at("(") else []
            out.append({"name": name, "args": args})
        return out

    def arguments(self):
        self.expect("(")
        args = []
        while not self.at(")"):
            name = self.expect(kind="name")[1]
            self.expect(":")
            args.append((name, self.value()))
        self.next()
        return args

    def value(self, const=False):
        tok = self.next()
        kind, val = tok[0], tok[1]
        if kind == "punct" and val == "$" and not const:
            return {"kind": "var", "name": self.expect(kind="name")[1], "offset": tok[2]}
        if kind == "punct" and val == "[":
            items = []
            while not self.at("]"):
                items.append(self.value(const))
            self.next()
            return {"kind": "list", "items": items}
        if kind == "punct" and val == "{":
            fields = []
            while not self.at("}"):
                fname = self.expect(kind="name")[1]
                self.expect(":")
                fields.append((fname, self.value(const)))
            self.next()
            return {"kind": "object", "fields": fields}
        if kind in ("string", "block"):
            return {"kind": "scalar", "type": "string", "value": val}
        if kind == "number":
            return {"kind": "scalar", "type": "float" if re.search(r"[.eE]", val) else "int", "value": val}
        if kind == "name":
            t = {"true": "bool", "false": "bool", "null": "null"}.get(val, "enum")
            return {"kind": "scalar", "type": t, "value": val}
        raise GraphQLSyntaxError("unexpected %r in value at offset %d" % (val, tok[2]))

    def selection_set(self):
        self.expect("{")
        sels = []
        while not self.at("}"):
            if self.at("..."):
                self.next()
                if self.peek()[0] == "name" and self.peek()[1] != "on":
                    name = self.next()[1]
                    self.directives()
                    sels.append({"kind": "spread", "name": name})
                else:
                    on = None
                    if self.peek()[1] == "on":
                        self.next()
                        on = self.expect(kind="name")[1]
                    dirs = self.directives()
                    sels.append({"kind": "inline", "on": on, "directives": dirs,
                                 "selections": self.selection_set()})
                continue
            name = self.expect(kind="name")[1]
            alias = None
            if self.at(":"):
                self.next()
                alias, name = name, self.expect(kind="name")[1]
            args = self.arguments() if self.at("(") else []
            dirs = self.directives()
            subs = self.selection_set() if self.at("{") else []
            sels.append({"kind": "field", "alias": alias, "name": name, "args": args,
                         "directives": dirs, "selections": subs})
        self.next()
        return sels


def parse_document(text):
    return Parser(text).document()


def executable_text(text, defs=None):
    """Document text without type-system definitions (like ExecutableOnlyDocumentSource)."""
    defs = defs if defs is not None else parse_document(text)
    return "\n".join(text[d["start"]:d["end"]] for d in defs if d["kind"] in ("operation", "fragment"))


def type_str(t):
    if t["kind"] == "nonnull":
        return type_str(t["of"]) + "!"
    if t["kind"] == "list":
        return "[" + type_str(t["of"]) + "]"
    return t["name"]


def named_type(t):
    while t["kind"] != "named":
        t = t["of"]
    return t["name"]


def var_compatible(vtype, ltype, has_default=False):
    """GraphQL 'variables in allowed position' rule."""
    if ltype["kind"] == "nonnull":
        if vtype["kind"] != "nonnull":
            return has_default and var_compatible(vtype, ltype["of"])
        return var_compatible(vtype["of"], ltype["of"])
    if vtype["kind"] == "nonnull":
        return var_compatible(vtype["of"], ltype)
    if ltype["kind"] == "list":
        return vtype["kind"] == "list" and var_compatible(vtype["of"], ltype["of"])
    if vtype["kind"] == "list":
        return False
    return vtype["name"] == ltype["name"]


# ================================================================ schema cache
def _conv_typeref(t):
    if t is None:
        return None
    if t.get("kind") == "NON_NULL":
        return {"kind": "nonnull", "of": _conv_typeref(t.get("ofType"))}
    if t.get("kind") == "LIST":
        return {"kind": "list", "of": _conv_typeref(t.get("ofType"))}
    return {"kind": "named", "name": t.get("name")}


class Schema:
    def __init__(self, raw):
        sch = raw.get("schema") or raw.get("__schema") or (raw.get("data") or {}).get("__schema") or raw
        self.roots = {
            "query": (sch.get("queryType") or {}).get("name"),
            "mutation": (sch.get("mutationType") or {}).get("name"),
            "subscription": (sch.get("subscriptionType") or {}).get("name"),
        }
        self.types = {}
        for t in sch.get("types") or []:
            fields = {}
            for f in t.get("fields") or []:
                fields[f["name"]] = {"type": _conv_typeref(f.get("type")),
                                     "args": {a["name"]: _conv_typeref(a.get("type")) for a in f.get("args") or []}}
            inputs = {f["name"]: _conv_typeref(f.get("type")) for f in t.get("inputFields") or []}
            self.types[t["name"]] = {"kind": t.get("kind"), "fields": fields, "inputs": inputs}

    def field(self, type_name, field_name):
        return (self.types.get(type_name) or {}).get("fields", {}).get(field_name)

    def input_field(self, type_name, field_name):
        return (self.types.get(type_name) or {}).get("inputs", {}).get(field_name)


def load_schema(env):
    path = os.path.join(str(zmlib.ledger_root()), "cache", "schema-%s.json" % env)
    if not os.path.isfile(path):
        return None, path
    with open(path, encoding="utf-8") as fh:
        return Schema(json.load(fh)), path


# ================================================================ variable usage walk
def collect_usages(defs, op, schema=None):
    """Return (usages, lint). usage = {var, type (location TypeRef or None), where}."""
    frags = {d["name"]: d for d in defs if d["kind"] == "fragment"}
    usages, lint = [], []

    def walk_value(val, ltype, where):
        if val["kind"] == "var":
            usages.append({"var": val["name"], "type": ltype, "where": where})
        elif val["kind"] == "list":
            item_t = None
            if ltype is not None:
                inner = ltype["of"] if ltype["kind"] == "nonnull" else ltype
                item_t = inner["of"] if inner["kind"] == "list" else inner
            for it in val["items"]:
                walk_value(it, item_t, where + "[]")
        elif val["kind"] == "object":
            tname = named_type(ltype) if ltype else None
            for fname, fval in val["fields"]:
                ftype = schema.input_field(tname, fname) if (schema and tname) else None
                walk_value(fval, ftype, where + "." + fname)

    def walk_dirs(dirs, where):
        for d in dirs or []:
            for aname, aval in d["args"]:
                lt = {"kind": "nonnull", "of": {"kind": "named", "name": "Boolean"}} \
                    if d["name"] in ("include", "skip") and aname == "if" else None
                walk_value(aval, lt, "%s@%s.%s" % (where, d["name"], aname))

    def walk(sels, parent, path, seen_frags):
        for s in sels:
            if s["kind"] == "spread":
                fr = frags.get(s["name"])
                if fr and s["name"] not in seen_frags:
                    walk(fr["selections"], fr["on"], path, seen_frags | {s["name"]})
                continue
            if s["kind"] == "inline":
                walk_dirs(s.get("directives"), path)
                walk(s["selections"], s["on"] or parent, path, seen_frags)
                continue
            fpath = (path + "." if path else "") + s["name"]
            fdef = schema.field(parent, s["name"]) if (schema and parent) else None
            for aname, aval in s["args"]:
                atype = fdef["args"].get(aname) if fdef else None
                walk_value(aval, atype, fpath + "(" + aname + ")")
                if aname == "filter" and aval["kind"] == "object":
                    lint.extend(_filter_lint(aval, fdef, schema, fpath))
            walk_dirs(s.get("directives"), fpath)
            child = named_type(fdef["type"]) if fdef else None
            walk(s["selections"], child, fpath, seen_frags)

    root = schema.roots.get(op["op"]) if schema else None
    walk(op["selections"], root, "", frozenset())
    return usages, lint


_ID_FIELD_RE = re.compile(r"(?:^inRecordId$|RecordId$|InRecordId$)")


def _filter_lint(filter_val, fdef, schema, fpath):
    out = []
    cond_type = None
    if fdef and "condition" in fdef["args"]:
        cond_type = named_type(fdef["args"]["condition"])
    for fname, fval in filter_val["fields"]:
        if not _ID_FIELD_RE.search(fname) or fval["kind"] != "object":
            continue
        ops = [k for k, _ in fval["fields"] if k in ("equalTo", "in")]
        if not ops:
            continue
        msg = "%s: filter.%s.%s on an id column (text-cast, slow)" % (fpath, fname, ops[0])
        if schema is None:
            out.append(msg + "; consider condition: (unverified, no schema cache)")
        elif cond_type and schema.input_field(cond_type, fname) is not None and ops[0] == "equalTo":
            out.append(msg + "; use condition: { %s: ... } (%s has it)" % (fname, cond_type))
        elif cond_type and ops[0] == "in" and schema.input_field(cond_type, fname + "In") is not None:
            out.append(msg + "; use condition: { %sIn: [...] } (%s has it)" % (fname, cond_type))
        elif ops[0] == "equalTo" and fdef is not None:
            out.append(msg + "; condition type lacks %s, keep filter" % fname)
    return out


# ================================================================ Java side
def mask_java_comments(text):
    return re.sub(r"//[^\n]*|/\*[\s\S]*?\*/", lambda m: re.sub(r"[^\n]", " ", m.group(0)), text)


def _class_body(text, class_name):
    """(open_brace_idx, close_brace_idx, masked_text, declaration_text) or Nones."""
    masked = re.sub(r'"(?:\\.|[^"\\\n])*"', lambda m: '"' + " " * (len(m.group(0)) - 2) + '"',
                    mask_java_comments(text))
    mo = re.search(r"\b(?:class|record)\s+" + re.escape(class_name) + r"\b[^{]*\{", masked)
    if not mo:
        return None, None, None, None
    start = mo.end() - 1
    depth = 0
    for i in range(start, len(masked)):
        if masked[i] == "{":
            depth += 1
        elif masked[i] == "}":
            depth -= 1
            if depth == 0:
                return start, i, masked, mo.group(0)
    return None, None, None, None


def dto_fields(text, class_name):
    """{json_name: java_type} for non-static fields declared directly in class_name."""
    start, end, masked, decl = _class_body(text, class_name)
    if start is None:
        return None, None
    ext = re.search(r"\bextends\s+([\w.]+)", decl)
    # depth-1 text: nested blocks blanked (their braces become ';'), strings kept for @JsonProperty
    keep = list(mask_java_comments(text)[start + 1:end])
    depth = 0
    for i, ch in enumerate(masked[start + 1:end]):
        if ch == "{":
            depth += 1
            keep[i] = ";" if depth == 1 else " "
        elif ch == "}":
            depth -= 1
            keep[i] = ";" if depth == 0 else " "
        elif depth > 0 and keep[i] != "\n":
            keep[i] = " "
    body = "".join(keep)
    fields = {}
    for stmt in body.split(";"):
        st = stmt.strip()
        if not st or re.search(r"\bstatic\b", st) or "(" in re.sub(r"@\w+(?:\([^)]*\))?", "", st).split("=")[0]:
            continue
        jp = re.search(r"@JsonProperty\s*\(\s*(?:value\s*=\s*)?\"([^\"]+)\"", st)
        decl = re.sub(r"@[\w.]+(?:\s*\([^)]*\))?", " ", st).split("=")[0]
        mo = re.search(r"([\w.<>\[\], ?]+?)\s+(\w+)\s*$", decl.strip())
        if not mo:
            continue
        jtype = re.sub(r"\b(private|protected|public|final|transient|volatile)\b", "", mo.group(1)).strip()
        fields[jp.group(1) if jp else mo.group(2)] = re.sub(r"\s+", "", jtype)
    return fields, (ext.group(1) if ext else None)


def find_java_class(java_root, qualified):
    """'Outer.Inner' or 'Name' -> (path, class_name) searching java_root."""
    parts = qualified.split(".")
    outer, inner = parts[0], parts[-1]
    for dirpath, _, files in os.walk(java_root):
        if outer + ".java" in files:
            return os.path.join(dirpath, outer + ".java"), inner
    return None, inner


_JAVA_CACHE = {}


def java_texts(java_root):
    """[(path, text)] of .java files under java_root (cached per run)."""
    if java_root not in _JAVA_CACHE:
        out = []
        for dirpath, _, files in os.walk(java_root):
            for f in sorted(files):
                if f.endswith(".java"):
                    p = os.path.join(dirpath, f)
                    try:
                        with open(p, encoding="utf-8", errors="replace") as fh:
                            out.append((p, fh.read()))
                    except OSError:
                        pass
        _JAVA_CACHE[java_root] = out
    return _JAVA_CACHE[java_root]


_NC_CACHE = {}


def _nocomment(path, text):
    if path not in _NC_CACHE:
        _NC_CACHE[path] = mask_java_comments(text)
    return _NC_CACHE[path]


def call_sites(java_root, doc_name):
    """[(path, line, snippet)] of uses of the document name: the literal itself, a constant holding
    it (same file), or Class.CONSTANT from other files."""
    lit = '"%s"' % doc_name
    hits = {}
    qualified = []
    texts = java_texts(java_root)
    for path, text in texts:
        if lit not in text:
            continue
        nc = _nocomment(path, text)
        consts, decls = [], []
        for m in re.finditer(re.escape(lit), nc):
            dm = re.search(r"(\w+)\s*=\s*$", nc[max(0, m.start() - 200):m.start()])
            after = re.match(r"\s*;", nc[m.end():])
            if dm and after:
                consts.append(dm.group(1))
                decls.append((m.start() - len(dm.group(0)), m.end() + after.end()))
            else:
                hits.setdefault(path, set()).add(m.start())
        cls = os.path.splitext(os.path.basename(path))[0]
        for c in consts:
            qualified.append("%s.%s" % (cls, c))
            for m in re.finditer(r"(?<![\w.])%s\b" % re.escape(c), nc):
                if not any(a <= m.start() < b for a, b in decls):
                    hits.setdefault(path, set()).add(m.start())
    for q in qualified:
        for path, text in texts:
            if q not in text:
                continue
            nc = _nocomment(path, text)
            for m in re.finditer(r"\b%s\b" % re.escape(q), nc):
                hits.setdefault(path, set()).add(m.start())
    sites = []
    for path in sorted(hits):
        text = dict(texts)[path] if path not in _NC_CACHE else _NC_CACHE[path]
        for pos in sorted(hits[path]):
            end = text.find(";", pos)
            sites.append((path, text.count("\n", 0, pos) + 1, text[pos:end if end > 0 else pos + 400]))
    return sites


def infer_dto(snippet):
    for mo in re.finditer(r"\b([A-Z]\w*(?:\.[A-Z]\w*)?)\s*\.\s*builder\s*\(|\bnew\s+([A-Z]\w*(?:\.[A-Z]\w*)?)\s*\(",
                          snippet):
        name = mo.group(1) or mo.group(2)
        if name.split(".")[-1] not in ("HashMap", "LinkedHashMap", "ArrayList", "Object"):
            return name
    return None


# ================================================================ checks
def check_document(doc_path, service_root=None, dto_spec=None, schema=None):
    res = {"doc": doc_path, "name": os.path.splitext(os.path.basename(doc_path))[0],
           "errors": [], "warnings": [], "info": [], "operations": []}
    try:
        with open(doc_path, encoding="utf-8") as fh:
            text = fh.read()
        defs = parse_document(text)
    except (OSError, GraphQLSyntaxError) as exc:
        res["errors"].append("parse: %s" % exc)
        return res
    ops = [d for d in defs if d["kind"] == "operation"]
    if not ops:
        res["errors"].append("no operation in document")
        return res
    if len(ops) > 1:
        res["warnings"].append("%d operations in one document" % len(ops))
    for op in ops:
        res["operations"].append({"op": op["op"], "name": op["name"],
                                  "variables": {v["name"]: type_str(v["type"]) for v in op["vars"]}})
        if op["op"] in ("mutation", "subscription"):
            res["info"].append("%s operation %s: write path, not replayable" % (op["op"], op["name"]))
        declared = {v["name"]: v for v in op["vars"]}
        usages, lint = collect_usages(defs, op, schema)
        used = {u["var"] for u in usages}
        for u in sorted(used - set(declared)):
            res["errors"].append("$%s used but not declared" % u)
        for v in sorted(set(declared) - used):
            res["warnings"].append("$%s declared but never used" % v)
        if schema is not None:
            for u in usages:
                v = declared.get(u["var"])
                if not v:
                    continue
                if u["type"] is None:
                    res["warnings"].append("$%s at %s: location type unknown in schema" % (u["var"], u["where"]))
                elif not var_compatible(v["type"], u["type"], v["default"] is not None):
                    res["errors"].append("$%s: %s feeds %s (%s)" % (u["var"], type_str(v["type"]), u["where"],
                                                                      type_str(u["type"])))
        res["warnings"].extend("lint: " + l for l in lint)
    _check_dto(res, ops[0], service_root, dto_spec)
    if service_root:
        _check_collisions(res, doc_path, service_root, ops[0])
    return res


def _check_dto(res, op, service_root, dto_spec):
    java_root = os.path.join(service_root, JAVA_DIR) if service_root else None
    path = cls = None
    if dto_spec:
        path, _, cls = dto_spec.partition(":")
        cls = cls or os.path.splitext(os.path.basename(path))[0]
    elif java_root and os.path.isdir(java_root):
        for _, _, snippet in call_sites(java_root, res["name"]):
            name = infer_dto(snippet)
            if name:
                path, cls = find_java_class(java_root, name)
                if path:
                    res["info"].append("dto inferred from call site: %s" % name)
                    break
    if not path:
        res["info"].append("no request DTO given or inferred: variable/DTO check skipped")
        return
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except OSError as exc:
        res["errors"].append("dto unreadable: %s" % exc)
        return
    fields, parent = dto_fields(text, cls)
    if fields is None:
        res["errors"].append("class %s not found in %s" % (cls, path))
        return
    res["dto"] = {"path": path, "class": cls, "fields": fields}
    if parent:
        res["warnings"].append("%s extends %s: inherited fields not checked" % (cls, parent))
    declared = {v["name"]: v for v in op["vars"]}
    extras = sorted(set(fields) - set(declared))
    for name in sorted(set(declared) - set(fields)):
        vt = type_str(declared[name]["type"])
        close = difflib.get_close_matches(name, extras, n=1, cutoff=0.75)
        if declared[name]["type"]["kind"] == "nonnull":
            res["errors"].append("$%s (%s) has no DTO field: never sent, server rejects" % (name, vt))
        elif close:
            res["errors"].append("$%s (%s) has no DTO field but DTO has %s: name mismatch? (value never sent)"
                                 % (name, vt, close[0]))
        else:
            res["warnings"].append("$%s (%s) has no DTO field: never sent (absent)" % (name, vt))
    for name in extras:
        res["info"].append("DTO field %s is not an operation variable (ignored by server)" % name)


def _check_collisions(res, doc_path, service_root, op):
    docs_root = os.path.join(service_root, DOCS_DIR)
    same_stem, same_op = [], []
    for dirpath, _, files in os.walk(docs_root):
        for f in files:
            p = os.path.join(dirpath, f)
            if not f.endswith(".graphql") or os.path.realpath(p) == os.path.realpath(doc_path):
                continue
            if os.path.splitext(f)[0] == res["name"]:
                same_stem.append(p)
            elif op["name"]:
                try:
                    with open(p, encoding="utf-8") as fh:
                        if re.search(r"\b(?:query|mutation|subscription)\s+%s\b" % re.escape(op["name"]), fh.read()):
                            same_op.append(os.path.basename(p))
                except OSError:
                    pass
    for p in same_stem:
        res["errors"].append("document-name collision with %s" % p)
    for p in same_op:
        res["warnings"].append("operation name %s also used in %s" % (op["name"], p))
    java_root = os.path.join(service_root, JAVA_DIR)
    sites = call_sites(java_root, res["name"]) if os.path.isdir(java_root) else []
    res["call_sites"] = [{"file": zmlib_rel(p), "line": ln} for p, ln, _ in sites]
    if len(sites) > 1:
        res["warnings"].append("shared document: %d Java call sites; changing variables affects all "
                               "(add a new document instead of renaming)" % len(sites))
    elif not sites:
        res["info"].append("no Java call site found for document name")


def zmlib_rel(path):
    try:
        return zmlib.repo_rel(path)
    except Exception:
        return path


def summarize(results, limit=MAX_TEXT_LINES):
    lines = []
    clean = 0
    for r in sorted(results, key=lambda x: (not x["errors"], x["name"])):
        if not (r["errors"] or r["warnings"]) and len(results) > 1:
            clean += 1
            continue
        ops = ", ".join("%s %s" % (o["op"], o["name"] or "<anon>") for o in r["operations"])
        lines.append("%s [%s] call_sites=%s" % (r["name"], ops, len(r.get("call_sites", [])) if "call_sites" in r else "-"))
        lines += ["  ERROR " + e for e in r["errors"]]
        lines += ["  warn  " + w for w in r["warnings"]]
        if len(results) == 1:
            lines += ["  info  " + i for i in r["info"]]
    n_err = sum(1 for r in results if r["errors"])
    lines.append("checked %d document(s): %d with errors, %d clean" % (len(results), n_err, clean))
    if len(lines) > limit:
        lines = lines[:limit - 1] + ["... %d more lines (use --json)" % (len(lines) - limit + 1), lines[-1]]
    return "\n".join(lines)


def _event(**fields):
    try:
        zmlib.append_event(**dict({"actor": "script", "tool": TOOL, "decision": "n/a"}, **fields))
    except Exception as exc:
        print("warning: could not append event: %s" % exc, file=sys.stderr)


def _service_root_for(doc_path, cfg):
    mo = re.search(r"^(.*?/backend/services/[^/]+)/", os.path.abspath(doc_path))
    if mo:
        return mo.group(1)
    return None


def main(argv=None):
    ap = argparse.ArgumentParser(prog="check_variables.py", description=__doc__.splitlines()[0])
    ap.add_argument("doc", nargs="?", help=".graphql document path")
    ap.add_argument("--dto", help="request DTO .java (optionally path:InnerClass)")
    ap.add_argument("--service", help="check every document of this service")
    ap.add_argument("--schema-env", help="env whose schema cache (introspect.py) to use for type checks")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    if bool(args.doc) == bool(args.service):
        ap.print_usage(sys.stderr)
        print("give exactly one of <doc.graphql> or --service S", file=sys.stderr)
        return zmlib.EXIT_USAGE
    try:
        cfg = zmlib.load_config()
    except (Exception, SystemExit) as exc:  # zmlib.ConfigMissing is a SystemExit
        print("config error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    schema = None
    notes = []
    if args.schema_env:
        schema, spath = load_schema(args.schema_env)
        if schema is None:
            notes.append("no schema cache at %s: type checks skipped (run introspect.py --env %s)"
                         % (spath, args.schema_env))
    if args.service:
        root = os.path.join(cfg.get("app_repo", ""), "backend", "services", args.service)
        docs_root = os.path.join(root, DOCS_DIR)
        if not os.path.isdir(docs_root):
            print("no documents dir: %s" % docs_root, file=sys.stderr)
            return zmlib.EXIT_USAGE
        docs = sorted(os.path.join(d, f) for d, _, fs in os.walk(docs_root) for f in fs if f.endswith(".graphql"))
        results = [check_document(p, root, None, schema) for p in docs]
    else:
        if not os.path.isfile(args.doc):
            print("document not found: %s" % args.doc, file=sys.stderr)
            return zmlib.EXIT_USAGE
        results = [check_document(args.doc, _service_root_for(args.doc, cfg), args.dto, schema)]
    failed = any(r["errors"] for r in results)
    _event(event="check_variables", endpoint=None,
           detail="docs=%d errors=%d" % (len(results), sum(len(r["errors"]) for r in results)))
    if args.json:
        print(json.dumps({"results": results, "notes": notes}, indent=1, default=str))
    else:
        for n in notes:
            print("note: " + n)
        print(summarize(results))
    return zmlib.EXIT_FINDINGS if failed else zmlib.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
