#!/usr/bin/env python3
"""Function-centric, invocation-path-aware discovery (read-only, local git only).

Start from any of: --function <sql_name> · --gql-field <graphqlField> · --document <doc-name> ·
--method [service:]Class#method · --endpoint "METHOD /path". Resolves every Java reference to the
database function / GraphQL field / document, then walks UP through callers, across services, to
the entry points, and reports each invocation path with:
  - hops (service, file:line, method, hop kind, confidence: exact | heuristic);
  - entry kind: rest-endpoint · service-to-service · internal-service · event-consumer ·
    scheduled-job · background-worker · direct-database-access · unknown (with the missing evidence);
  - database-access mechanism: postgraphile · postgraphile-raw · database-service · raw-sql;
  - services: db-access service, document owner, API service, caller services.
Summary: overall entry classification (multiple-entry-points when several), shared callers,
shared documents, and whether the function is partially migrated (mechanisms differ by path).

Status (v0.5.0) — where the logic lives, not only the transport. Per live path:
  legacy          database-service / raw-sql call
  function-backed PostGraphile call whose root field is a database FUNCTION field (the function's
                  own field when started with --function: exact; a field matching
                  `function_field_patterns`, default ^app[A-Z]: heuristic). Transport moved, logic
                  still in PostgreSQL. Never "migrated".
  migrated        PostGraphile call with only data/CRUD root fields (or unclassified ones: an
                  existing migrated path is never downgraded without evidence)
Overall: one category -> that name; several -> partial; no reference at all for a
function/field/document start -> not-referenced (reimplemented, or called only from SQL, triggers,
views, the frontend or a dynamic name: check, never assume); no live path -> unknown.
`start --function` accepts legacy, partial and function-backed; refuses migrated.

Static analysis (git grep + Java method boundaries): Spring injection by interface, reflection
and dynamic document names can hide callers. Links found by method name are "heuristic"; a path
that ends without an entry point is "unknown" with the reason. Nothing is invented.

Usage: trace_callers.py (--function F | --gql-field G | --document D | --method M | --endpoint E)
                        [--ref REF] [--max-depth 10] [--json]
Exit: 0 at least one path · 1 no reference found (reported as unknown) · 2 usage · 75 git error.
"""
import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zmlib  # noqa: E402

TOOL = "trace_callers"
JAVA_ALL = ":(glob)backend/services/*/src/main/java/**/*.java"
DOCS_ALL = ":(glob)backend/services/*/src/main/resources/graphql-documents/**/*.graphql"
API_IFACES = ":(glob)backend/shared/**/dto/api/*.java"
ENTRY_ANNOTATIONS = {"KafkaListener": "event-consumer", "RabbitListener": "event-consumer",
                     "EventListener": "event-consumer", "TransactionalEventListener": "event-consumer",
                     "JmsListener": "event-consumer", "Scheduled": "scheduled-job"}
MAX_FANOUT = 40
DEFAULT_FUNCTION_FIELD_PATTERNS = (r"^app[A-Z]",)  # Zarthi convention: database functions are app_*
# standard PostGraphile CRUD / lookup root fields: never treated as function fields
CRUD_FIELD = re.compile(r"^(all[A-Z]\w*|(create|update|delete)[A-Z]\w*|\w+By[A-Z]\w*|node|nodeId|query)$")
START_OK = ("legacy", "partial", "function-backed")


def start_decision(status):
    """Whether `start --function` may initialise a unit for this status: yes | no | ask."""
    if status in START_OK:
        return "yes"
    return "no" if status == "migrated" else "ask"


class GitError(Exception):
    pass


def to_camel(name):
    parts = name.split("_")
    return parts[0] + "".join(p[:1].upper() + p[1:] for p in parts[1:])


def to_snake(name):
    return re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower()


def service_of(path):
    m = re.match(r"backend/services/([^/]+)/", path)
    return m.group(1) if m else None


class Repo:
    def __init__(self, root, ref=None):
        self.root, self.ref, self._texts = str(root), ref, {}

    def grep(self, pattern, pathspecs, fixed=False, word=False, icase=False, files_only=False):
        args = ["git", "-C", self.root, "grep", "-I", "--no-color"]
        args += ["-l"] if files_only else ["-n"]
        args += ["-F"] if fixed else ["-E"]
        if word:
            args.append("-w")
        if icase:
            args.append("-i")
        if not self.ref:
            args.append("--untracked")
        args += ["-e", pattern]
        if self.ref:
            args.append(self.ref)
        args += ["--"] + list(pathspecs)
        try:
            p = subprocess.run(args, capture_output=True, text=True, timeout=120)
        except (OSError, subprocess.SubprocessError) as exc:
            raise GitError(str(exc))
        if p.returncode not in (0, 1):
            raise GitError(p.stderr.strip()[:300])
        out = []
        for line in p.stdout.splitlines():
            if self.ref and line.startswith(self.ref + ":"):
                line = line[len(self.ref) + 1:]
            if files_only:
                out.append((line, None, None))
                continue
            m = re.match(r"^(.*?):(\d+):(.*)$", line)
            if m:
                out.append((m.group(1), int(m.group(2)), m.group(3)))
        return out

    def text(self, path):
        if path not in self._texts:
            if self.ref:
                p = subprocess.run(["git", "-C", self.root, "show", "%s:%s" % (self.ref, path)],
                                   capture_output=True, text=True)
                self._texts[path] = p.stdout if p.returncode == 0 else ""
            else:
                try:
                    with open(os.path.join(self.root, path), encoding="utf-8", errors="replace") as fh:
                        self._texts[path] = fh.read()
                except OSError:
                    self._texts[path] = ""
        return self._texts[path]


# ---------------------------------------------------------------- Java structure
_IFACE_DECL = re.compile(r"(?m)^[ \t]*(?:default[ \t]+)?(?:[A-Z][\w.]*|void|long|int|boolean|double)"
                         r"(?:<[^;{}()]*>)?(?:\[\])?[ \t]+(\w+)[ \t]*\(([^;{}]*)\)[ \t]*(?:throws[^;{]*)?;")


def methods_of(text):
    try:
        methods, _, _ = zmlib.java_methods(text)
        out = sorted(methods.values(), key=lambda m: m["start"])
    except Exception:
        out = []
        for m in re.finditer(r"(public|protected|private)[^;{=()]*?\s(\w+)\s*\([^;{]*\)\s*(throws[^{;]*)?\{", text):
            out.append({"name": m.group(2), "start": m.start(), "end": m.end()})
    # interface / repository method declarations carry no modifier (e.g. `Object closeStep(Long id);`)
    if re.search(r"\binterface\s+\w+", text):
        known = {(m["name"], m["start"]) for m in out}
        try:
            code = zmlib.java_mask(text)[0]  # strings, text blocks and comments blanked, offsets kept
        except Exception:
            code = text
        for m in _IFACE_DECL.finditer(code):
            if m.group(1) in ("if", "for", "while", "switch", "catch", "return", "new"):
                continue
            if not any(abs(m.start(1) - s) < 200 and n == m.group(1) for n, s in known):
                out.append({"name": m.group(1), "start": m.start(1), "end": m.end()})
        out.sort(key=lambda m: m["start"])
    return out


def root_fields(doc_text):
    """Root fields selected by the operations in a GraphQL document (aliases resolved). Type-system
    definitions (`extend type Mutation {...}`, `input`, `type`, ...) and fragments are ignored."""
    text = re.sub(r"#[^\n]*", "", doc_text)
    text = re.sub(r'"""[\s\S]*?"""|"(?:\\.|[^"\\])*"', '""', text)
    out, i, n = [], 0, len(text)
    while i < n:
        m = re.compile(r"\s*(query|mutation|subscription|extend|type|input|enum|scalar|interface|union|"
                       r"schema|directive|fragment)?[^{]*\{").match(text, i)
        if not m:
            break
        is_op = m.group(1) in ("query", "mutation", "subscription") or (
            m.group(1) is None and not text[i:m.end()].strip().strip("{").strip())
        j, depth, paren, body_start = m.end(), 1, 0, m.end()
        while j < n and depth:
            c = text[j]
            if c == "(":
                paren += 1
            elif c == ")":
                paren -= 1
            elif paren == 0 and c == "{":
                depth += 1
            elif paren == 0 and c == "}":
                depth -= 1
            elif is_op and depth == 1 and paren == 0 and (c.isalpha() or c == "_") and \
                    (j == body_start or not (text[j - 1].isalnum() or text[j - 1] in "_.@")):
                if text[:j].rstrip().endswith("..."):
                    w = re.compile(r"on\s+\w+|\w+").match(text, j)  # inline fragment / spread: not a field
                else:
                    w = re.compile(r"(\w+)(\s*:\s*(\w+))?").match(text, j)
                    out.append(w.group(3) or w.group(1))
                j = w.end()
                continue
            j += 1
        i = j
    return [f for f in dict.fromkeys(out) if f != "__typename"]


def line_offset(text, line):
    off = 0
    for _ in range(line - 1):
        off = text.find("\n", off) + 1
        if off == 0:
            return len(text)
    return off


def line_of(text, off):
    return text.count("\n", 0, off) + 1


def enclosing_method(text, line):
    """The method containing `line`; for a line inside an annotation above a method (e.g. a native
    @Query on a repository method), the next declared method."""
    off = line_offset(text, line)
    eol = text.find("\n", off)
    eol = len(text) if eol < 0 else eol
    best = None
    methods = methods_of(text)
    for m in methods:
        if m["start"] <= eol and off <= m["end"] and (best is None or m["start"] >= best["start"]):
            best = m
    if best is None:
        after = [m for m in methods if m["start"] > off]
        if after:
            between = text[off:after[0]["start"]]
            if between.count(";") <= 1 and between.lstrip().startswith(("@", '"', "+", ")", "\"\"\"")) \
                    or "@" in text[max(0, off - 400):off + 1]:
                best = after[0]
    return best


def annotations_before(text, start):
    window = text[max(0, start - 800):start]
    cut = max(window.rfind(";"), window.rfind("}"), window.rfind("{"))
    return re.findall(r"@(\w+)", window[cut + 1:])


def is_controller(path):
    return "/api/" in path and path.endswith("Controller.java")


# ---------------------------------------------------------------- tracer
class Tracer:
    def __init__(self, repo, max_depth=10, function_field_patterns=None):
        self.repo, self.max_depth = repo, max_depth
        self.notes, self.route_cache = [], {}
        self.start_function_field = None  # set by resolve() for a --function start (exact evidence)
        pats = function_field_patterns if function_field_patterns is not None else DEFAULT_FUNCTION_FIELD_PATTERNS
        self.function_patterns = [re.compile(p) for p in pats]

    def field_kind(self, field):
        """(kind, confidence): function exact|heuristic, or data (CRUD/unclassified, never downgraded)."""
        if field and field == self.start_function_field:
            return "function", "exact"
        if field and not CRUD_FIELD.match(field) and any(p.search(field) for p in self.function_patterns):
            return "function", "heuristic"
        return "data", None

    def doc_roots(self, doc):
        hits = self.repo.grep(".", [":(glob)backend/services/*/src/main/resources/graphql-documents/**/%s.graphql" % doc],
                              files_only=True)
        roots = []
        for path, _, _ in hits:
            roots += [f for f in root_fields(self.repo.text(path)) if f not in roots]
        return roots

    def function_tag(self, fields):
        """Node extras marking a PostGraphile call as function-backed (logic still in PostgreSQL)."""
        fn = [(f, c) for f, (k, c) in ((f, self.field_kind(f)) for f in fields) if k == "function"]
        return {"root_fields": list(fields), "function_fields": [f for f, _ in fn],
                "function_backed": bool(fn),
                "function_confidence": ("exact" if any(c == "exact" for _, c in fn) else "heuristic") if fn else None}

    def node(self, path, line, kind, confidence, mechanism=None, extra=None):
        text = self.repo.text(path)
        m = enclosing_method(text, line) if line else None
        n = {"service": service_of(path), "file": path, "line": line, "kind": kind, "confidence": confidence,
             "method": (m or {}).get("name"), "class": os.path.splitext(os.path.basename(path))[0]}
        if m:
            n["method_line"] = line_of(text, m["start"])
            n["annotations"] = annotations_before(text, m["start"])
        if mechanism:
            n["mechanism"] = mechanism
        if extra:
            n.update(extra)
        return n

    # ---- seeds
    def documents_using(self, field):
        return sorted({os.path.splitext(os.path.basename(p))[0]
                       for p, _, _ in self.repo.grep(field, [DOCS_ALL], fixed=True, word=True, files_only=True)})

    def doc_call_nodes(self, doc):
        nodes = []
        extra = dict(self.function_tag(self.doc_roots(doc)), document=doc)
        for path, line, txt in self.repo.grep('"%s"' % doc, [JAVA_ALL], fixed=True):
            const = re.search(r"static\s+final\s+String\s+(\w+)\s*=", txt)
            if const:
                for p2, l2, t2 in self.repo.grep(const.group(1), [path], fixed=True, word=True):
                    if l2 != line:
                        nodes.append(self.node(p2, l2, "postgraphile-call", "exact", "postgraphile", dict(extra)))
            else:
                nodes.append(self.node(path, line, "postgraphile-call", "exact", "postgraphile", dict(extra)))
        return [n for n in nodes if n["method"]]

    def sql_nodes(self, fn):
        nodes = []
        for path, line, txt in self.repo.grep(fn, [JAVA_ALL], fixed=True, word=True, icase=True):
            if txt.lstrip().startswith(("//", "*", "/*")):
                continue  # a mention in a comment is not a call
            svc = service_of(path)
            mech = "database-service" if svc == "database" else "raw-sql"
            n = self.node(path, line, "sql", "exact", mech, {"function": fn})
            if n["method"]:
                nodes.append(n)
        return nodes

    def raw_gql_nodes(self, field):
        nodes = []
        for path, line, txt in self.repo.grep(field + "(", [JAVA_ALL], fixed=True):
            n = self.node(path, line, "postgraphile-raw-call", "exact", "postgraphile-raw",
                          dict(self.function_tag([field]), field=field))
            if n["method"]:
                nodes.append(n)
        return nodes

    def external_graphql_nodes(self, field):
        extensions = ("py", "js", "jsx", "mjs", "cjs", "ts", "tsx", "html", "vue")
        specs = [f":(glob)**/*.{ext}" for ext in extensions]
        delimiters = ('"' * 3, "'" * 3, chr(96))
        blocks = re.compile(r"(?P<quote>" + "|".join(re.escape(d) for d in delimiters) +
                            r")(?P<document>.*?)(?P=quote)", re.S)
        nodes = []
        for path, _, _ in self.repo.grep(field, specs, fixed=True, word=True, files_only=True):
            source = self.repo.text(path)
            for block in blocks.finditer(source):
                doc = block["document"]
                if not re.search(r"\b(?:query|mutation|subscription)\b[^{}]*\{", doc) or field not in root_fields(doc):
                    continue
                match = re.search(r"\b" + re.escape(field) + r"\b", doc)
                line = line_of(source, block.start("document") + match.start())
                owner = service_of(path) or "/".join(path.split("/")[:2])
                nodes.append({"service": owner, "file": path, "line": line, "method_line": line,
                              "kind": "external-graphql", "confidence": "heuristic", "method": None,
                              "class": os.path.basename(path), "mechanism": "postgraphile-raw",
                              **self.function_tag([field])})
        return nodes

    # ---- routes and cross-service links
    def route_of(self, method_name):
        """Generated interface: (http_method, path, constant, interface_file) for a controller method."""
        if method_name in self.route_cache:
            return self.route_cache[method_name]
        res = None
        for path, line, txt in self.repo.grep(r"[[:space:]]%s\(" % re.escape(method_name), [API_IFACES]):
            if "default " not in txt and "ResponseEntity" not in txt:
                continue
            text = self.repo.text(path)
            off = line_offset(text, line)
            head = text[max(0, off - 1200):off]
            block = head[head.rfind("@RequestMapping"):] if "@RequestMapping" in head else ""
            verb = re.search(r"RequestMethod\.(\w+)", block)
            const = re.search(r"value\s*=\s*(?:\w+\.)?(PATH_\w+)", block)
            if not const:
                continue
            lit = re.search(r"String\s+%s\s*=\s*\"([^\"]+)\"" % const.group(1), text)
            res = {"http": verb.group(1) if verb else "?", "path": lit.group(1) if lit else None,
                   "constant": const.group(1), "interface": path}
            break
        self.route_cache[method_name] = res
        return res

    def http_callers(self, route, own_service):
        nodes = []
        for path, line, txt in self.repo.grep(route["constant"], [JAVA_ALL], fixed=True, word=True):
            if service_of(path) == own_service:
                continue
            n = self.node(path, line, "http-call", "exact", extra={"calls": "%s %s" % (route["http"], route["path"])})
            if n["method"]:
                nodes.append(n)
        return nodes

    def in_service_callers(self, n):
        svc, method, cls = n["service"], n["method"], n["class"]
        if not svc or not method:
            return []
        pat = r"(^|[^A-Za-z0-9_])%s[[:space:]]*\(" % re.escape(method)
        out, seen = [], set()
        for path, line, txt in self.repo.grep(pat, ["backend/services/%s/src/main/java" % svc]):
            if path == n["file"] and line == n.get("method_line"):
                continue
            text = self.repo.text(path)
            if path != n["file"] and not re.search(r"\b%s\b" % re.escape(cls), text):
                continue  # caller file must reference the class (field/type) - heuristic filter
            qual = re.search(r"(\w+)\s*\.\s*%s\s*\(" % re.escape(method), txt)
            if qual and qual.group(1) not in ("this", "super"):
                q = qual.group(1)
                decl = re.search(r"\b([A-Z]\w*)(?:<[^;>]*>)?\s+%s\s*[;=,)]" % re.escape(q), text)
                qtype = q if q[:1].isupper() else (decl.group(1) if decl else None)
                if qtype and qtype != cls:
                    continue  # the call goes to another bean with a same-named method (e.g. legacy vs GraphQL service)
            c = self.node(path, line, "call", "heuristic")
            if not c["method"] or (c["file"] == n["file"] and c["method"] == method):
                continue
            if c["method"] == method and path == n["file"]:
                continue
            if re.search(r"(public|protected|private)[^=;(]*\b%s\s*\(" % re.escape(method), txt) \
                    and c["method"] == method:
                continue  # a same-named method's own declaration, not a call
            if (c["file"], c["method"]) in seen:
                continue
            seen.add((c["file"], c["method"]))
            out.append(c)
            if len(out) >= MAX_FANOUT:
                self.notes.append("fan-out limit reached at %s#%s" % (cls, method))
                break
        return out

    # ---- upward walk
    def walk(self, start):
        paths = []

        def rec(n, trail, depth):
            key = (n["file"], n["method"])
            if key in {(t["file"], t["method"]) for t in trail}:
                return
            trail = trail + [n]
            ann = n.get("annotations") or []
            for a in ann:
                if a in ENTRY_ANNOTATIONS:
                    paths.append(self.finish(trail, ENTRY_ANNOTATIONS[a], "@%s" % a))
                    return
            if depth >= self.max_depth:
                paths.append(self.finish(trail, "unknown", "max depth reached"))
                return
            if is_controller(n["file"]):
                route = self.route_of(n["method"])
                n["route"] = route and "%s %s" % (route["http"], route["path"])
                callers = self.http_callers(route, n["service"]) if route else []
                if n["service"] != "database":
                    paths.append(self.finish(trail, "rest-endpoint", n["route"] or "controller (route not resolved)"))
                for c in callers:
                    rec(c, trail, depth + 1)
                if not callers and n["service"] == "database":
                    paths.append(self.finish(trail, "unknown", "database-service route %s has no caller in the repo"
                                             % (n.get("route") or n["method"])))
                return
            callers = self.in_service_callers(n)
            if "Async" in ann:
                n["background"] = True
            if not callers:
                kind = "background-worker" if "Async" in ann else "unknown"
                paths.append(self.finish(trail, kind, "no caller found for %s#%s (dynamic call, reflection, "
                                                      "framework callback or dead code?)" % (n["class"], n["method"])))
                return
            for c in callers:
                rec(c, trail, depth + 1)

        if start["kind"] == "external-graphql":
            return [self.finish([start], "direct-graphql-client", "inline GraphQL operation in a non-Java client")]
        rec(start, [], 0)
        return paths

    def finish(self, trail, entry_kind, detail):
        services = [t["service"] for t in trail]
        crossed = len(set(s for s in services if s)) > 1
        kind = entry_kind
        if entry_kind == "unknown" and crossed and trail[-1]["service"] != "database":
            # the chain crossed services and starts in another service's internal code
            kind = "service-to-service"
            detail = "origin is internal code of %s (%s)" % (trail[-1]["service"], detail)
        seed = trail[0]
        api = next((t["service"] for t in trail if is_controller(t["file"]) and t["service"] != "database"), None)
        return {"hops": trail, "entry": {"kind": kind, "detail": detail, "service": trail[-1]["service"],
                                         "location": "%s:%s" % (trail[-1]["file"], trail[-1].get("method_line"))},
                "mechanism": seed.get("mechanism"), "confidence": min_conf(trail),
                "function_backed": bool(seed.get("function_backed")),
                "function_fields": seed.get("function_fields") or [],
                "function_confidence": seed.get("function_confidence"),
                "status": path_status(seed.get("mechanism"), seed.get("function_backed")),
                "services": {"db_access": seed["service"], "document_owner": seed["service"] if seed.get("document") else None,
                             "api": api, "callers": sorted(set(s for s in services[1:] if s and s != seed["service"]))}}


def path_status(mechanism, function_backed):
    """legacy | function-backed | migrated | unclassified (no database-access seed, e.g. endpoint start)."""
    if mechanism in ("database-service", "raw-sql"):
        return "legacy"
    if mechanism in ("postgraphile", "postgraphile-raw"):
        return "function-backed" if function_backed else "migrated"
    return "unclassified"


def min_conf(trail):
    return "heuristic" if any(t["confidence"] == "heuristic" for t in trail) else "exact"


# ---------------------------------------------------------------- seeds from start inputs
def resolve(tracer, args):
    repo = tracer.repo
    seeds, meta = [], {}
    if args.function or args.gql_field or args.document:
        if args.function:
            fn = args.function.split("(")[0].split(".")[-1]
            field = to_camel(fn)
            tracer.start_function_field = field  # the function's own GraphQL field: exact evidence
        elif args.gql_field:
            field, fn = args.gql_field, to_snake(args.gql_field)
        else:
            field, fn = None, None
        docs = set([args.document] if args.document else []) | (set(tracer.documents_using(field)) if field else set())
        meta.update(function=fn, gql_field=field, documents=sorted(docs))
        for d in sorted(docs):
            seeds += tracer.doc_call_nodes(d)
        if fn:
            seeds += tracer.sql_nodes(fn)
        if field:
            seeds += [n for n in tracer.raw_gql_nodes(field) if not any(
                s["file"] == n["file"] and s["method"] == n["method"] for s in seeds)]
            seeds += tracer.external_graphql_nodes(field)
    elif args.method:
        svc, _, cm = args.method.rpartition(":")
        cls, _, meth = cm.partition("#")
        spec = ["backend/services/%s/src/main/java" % svc] if svc else [JAVA_ALL]
        hits = repo.grep(r"(class|interface)[[:space:]]+%s([^A-Za-z0-9_]|$)" % re.escape(cls), spec)
        for path, _, _ in hits[:1]:
            text = repo.text(path)
            for m in methods_of(text):
                if m["name"] == meth:
                    seeds.append(tracer.node(path, line_of(text, m["start"]), "method", "exact"))
                    break
        meta.update(method=args.method)
    elif args.endpoint:
        verb, _, route = args.endpoint.strip().partition(" ")
        for path, line, txt in repo.grep('"%s"' % route.strip(), [API_IFACES], fixed=True):
            const = re.search(r"String\s+(PATH_\w+)\s*=", txt)
            if not const:
                continue
            iface_text = repo.text(path)
            m = re.search(r"value\s*=\s*(?:\w+\.)?%s[\s\S]*?default\s+[\w<>?,\s]+\s(\w+)\(" % const.group(1), iface_text)
            if m:
                for p3, l3, t3 in repo.grep(r"[[:space:]]%s\(" % re.escape(m.group(1)), [JAVA_ALL]):
                    if is_controller(p3):
                        seeds.append(tracer.node(p3, l3, "controller", "exact"))
        meta.update(endpoint=args.endpoint)
    unique, seen = [], set()
    for s in seeds:
        k = (s["file"], s["method"] or s["line"], s.get("mechanism"))
        if k not in seen:
            seen.add(k)
            unique.append(s)
    return unique, meta


def summarize(paths, meta, notes):
    for p in paths:
        # a path that ends at code nobody calls is likely kept legacy code (parallel style), not live usage
        p["possibly_dead"] = "no caller found" in p["entry"]["detail"]
    live = [p for p in paths if not p["possibly_dead"]]
    basis = live or paths
    entries = {(p["entry"]["kind"], p["entry"]["location"]) for p in basis}
    kinds = sorted({k for k, _ in entries})
    if not paths:
        overall = "unknown"
    elif len(entries) > 1:
        overall = "multiple-entry-points"
    else:
        overall = kinds[0]
    mechs = sorted({p["mechanism"] for p in live if p["mechanism"]})
    legacy = {"database-service", "raw-sql"}
    partial = bool(set(mechs) & {"postgraphile", "postgraphile-raw"}) and bool(set(mechs) & legacy)
    doc_sites = {}
    for p in paths:
        d = p["hops"][0].get("document")
        if d:
            doc_sites.setdefault(d, set()).add((p["hops"][0]["file"], p["hops"][0]["method"]))
    services = sorted({h["service"] for p in paths for h in p["hops"] if h["service"]})
    for i, p in enumerate(paths, 1):
        p["id"] = "P%d" % i
        p.setdefault("status", path_status(p.get("mechanism"), p.get("function_backed")))
    cats = {p["status"] for p in live} - {"unclassified"}
    if not paths:
        status = "not-referenced" if (meta.get("function") or meta.get("gql_field") or meta.get("documents")) \
            else "unknown"
    elif not live or not cats:
        status = "unknown"
    elif len(cats) > 1:
        status = "partial"
    else:
        status = cats.pop()
    fb = [p for p in live if p["status"] == "function-backed"]
    return {"start": meta, "overall_entry": overall, "entry_kinds": kinds, "entry_points": len(entries),
            "paths": paths, "mechanisms": mechs, "partially_migrated": partial,
            "possibly_dead_paths": [p["id"] for p in paths if p["possibly_dead"]],
            "status": status, "start_allowed": start_decision(status),
            "function_backed_paths": [p["id"] for p in fb],
            "function_fields": sorted({f for p in fb for f in p["function_fields"]}),
            "logic_in_database": any(p["status"] in ("legacy", "function-backed") for p in live),
            "shared_documents": {d: len(s) for d, s in doc_sites.items() if len(s) > 1},
            "services": services, "multi_service": len(services) > 1, "notes": notes,
            "missing_evidence": ([] if paths else [
                "no Java or supported inline GraphQL reference was found; it may already be "
                "reimplemented in Java/CRUD (confirm in the ledger or git history), or be called only "
                "from other SQL functions, triggers or views (check db_objects.py function/triggers), from the "
                "frontend through PostGraphile directly, or by a dynamic name"])}


def render(res):
    s = res["start"]
    lines = ["start: %s" % ", ".join("%s=%s" % (k, v) for k, v in s.items() if v),
             "overall entry: %s · paths: %d · status: %s · mechanisms: %s · services: %s · start: %s"
             % (res["overall_entry"], len(res["paths"]), res["status"], ",".join(res["mechanisms"]) or "-",
                ",".join(res["services"]) or "-", res.get("start_allowed", "-"))]
    if res.get("function_backed_paths"):
        lines.append("function-backed: %s call database function field(s) %s through PostGraphile - transport "
                     "moved, logic still in PostgreSQL (not migrated; strategy is the user's decision)"
                     % (",".join(res["function_backed_paths"]), ",".join(res["function_fields"])))
    for p in res["paths"]:
        lines.append("%s%s [%s, %s, %s, %s] entry %s (%s)" % (p["id"], " POSSIBLY DEAD" if p.get("possibly_dead") else "",
                                                           p.get("status", "-"), p["mechanism"], p["confidence"],
                                                         "callers " + ",".join(p["services"]["callers"]) if p["services"]["callers"] else "single service",
                                                         p["entry"]["kind"], p["entry"]["detail"]))
        for h in p["hops"]:
            lines.append("    %-9s %-20s %s#%s  %s:%s%s" % (h["service"], h["kind"], h["class"], h["method"], h["file"],
                                                            h.get("method_line") or h["line"],
                                                            ("  " + h["route"]) if h.get("route") else ""))
    if res["shared_documents"]:
        lines.append("shared documents: " + ", ".join("%s (%d call sites)" % kv for kv in res["shared_documents"].items()))
    for m in res["missing_evidence"]:
        lines.append("unknown: " + m)
    for n in res["notes"][:5]:
        lines.append("note: " + n)
    return "\n".join(lines[:150])


def main(argv=None):
    ap = argparse.ArgumentParser(prog="trace_callers.py", description=__doc__.splitlines()[0])
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--function")
    g.add_argument("--gql-field")
    g.add_argument("--document")
    g.add_argument("--method", help="[service:]Class#method")
    g.add_argument("--endpoint", help='"METHOD /path"')
    ap.add_argument("--ref", help="git ref (default: working tree)")
    ap.add_argument("--max-depth", type=int, default=10)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        cfg = zmlib.load_config()
    except (Exception, SystemExit) as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    tracer = Tracer(Repo(zmlib.app_repo(cfg), args.ref), args.max_depth, cfg.get("function_field_patterns"))
    try:
        seeds, meta = resolve(tracer, args)
        paths = []
        for s in seeds:
            paths += tracer.walk(s)
    except GitError as exc:
        print("environment unavailable: git: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_ENV
    res = summarize(paths, meta, tracer.notes)
    try:
        zmlib.append_event(actor="script", tool=TOOL, event="trace_callers", decision="n/a",
                           detail="paths=%d overall=%s status=%s" % (len(paths), res["overall_entry"], res["status"]))
    except Exception:
        pass
    print(json.dumps(res, indent=1, default=str) if args.json else render(res))
    return zmlib.EXIT_OK if paths else zmlib.EXIT_FINDINGS


if __name__ == "__main__":
    sys.exit(main())
