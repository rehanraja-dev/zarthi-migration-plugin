#!/usr/bin/env python3
"""Migration backlog computed from controller routing (read-only git).

For each in-scope service: controller @Override method -> route from the shared generated
interface (@RequestMapping) -> bean called in the body -> legacy / migrated / proxied-elsewhere.
Then scans scan_refs, task branches and open PR heads for endpoints already moving off legacy.
"""
import argparse
import fnmatch
import json
import os
import re
import shutil
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import zmlib  # noqa: E402

TOOL = "inventory"
MAX_TEXT_LINES = 150
DB_URL_CALL = "getDatabaseServiceUrl"
OTHER_URL_RE = re.compile(r"\bget(\w+?)ServiceUrl\s*\(")
JAVA_KEYWORDS = {
    "if", "for", "while", "switch", "catch", "return", "new", "throw", "synchronized", "else",
    "try", "do", "case", "super", "this", "assert", "class", "interface", "enum", "record",
}


class GitError(Exception):
    pass


# ---------------------------------------------------------------- git (read-only only)
class Git:
    """Read-only git access: rev-parse, ls-tree, show, for-each-ref. Blob texts are cached."""

    def __init__(self, repo):
        self.repo = repo
        self._blobs = {}
        self._trees = {}

    def run(self, *args):
        proc = subprocess.run(["git", "-C", self.repo, *args], capture_output=True, text=True)
        if proc.returncode != 0:
            raise GitError((proc.stderr or "").strip()[:300] or "git %s failed" % args[0])
        return proc.stdout

    def commit_of(self, ref):
        try:
            return self.run("rev-parse", "--verify", "--quiet", ref + "^{commit}").strip() or None
        except GitError:
            return None

    def ls_tree(self, ref, paths):
        key = (ref, tuple(paths))
        if key not in self._trees:
            out = self.run("ls-tree", "-r", ref, "--", *paths)
            tree = {}
            for line in out.splitlines():
                meta, _, path = line.partition("\t")
                parts = meta.split()
                if len(parts) == 3 and parts[1] == "blob":
                    tree[path] = parts[2]
            self._trees[key] = tree
        return self._trees[key]

    def blob(self, sha):
        if sha not in self._blobs:
            self._blobs[sha] = self.run("show", sha)
        return self._blobs[sha]

    def refs(self):
        out = self.run("for-each-ref", "--format=%(refname:short)", "refs/remotes", "refs/heads")
        return [r for r in out.splitlines() if r and not r.endswith("/HEAD")]


# ---------------------------------------------------------------- Java helpers (shared)
_LEX_RE = re.compile(
    r'//[^\n]*|/\*[\s\S]*?(?:\*/|\Z)|"""[\s\S]*?(?:"""|\Z)|"(?:\\.|[^"\\\n])*"?|\'(?:\\.|[^\'\\\n])*\'?')


def mask_java(text, keep_strings=False):
    """Return text of equal length with comments (and string/char literal contents unless
    keep_strings) replaced by spaces, so structure regexes and brace matching are safe."""
    def repl(mo):
        tok = mo.group(0)
        if tok.startswith("//") or tok.startswith("/*"):
            return re.sub(r"[^\n]", " ", tok)
        if keep_strings:
            return tok
        q = 3 if tok.startswith('"""') else 1
        inner = tok[q:-q] if len(tok) >= 2 * q and tok.endswith(tok[0] * q) else tok[q:]
        return tok[:q] + re.sub(r"[^\n]", " ", inner) + tok[q + len(inner):]
    return _LEX_RE.sub(repl, text)


def match_close(masked, open_idx, open_ch="(", close_ch=")"):
    depth = 0
    for i in range(open_idx, len(masked)):
        ch = masked[i]
        if ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return i
    return -1


METHOD_RE = re.compile(r"\b(?:public|protected|private)\b[^;{}=()]*?\b(\w+)\s*\(")
FIELD_RE = re.compile(
    r"(?:^|[;{}]|\n)\s*(?:@\w+(?:\([^)]*\))?\s*)*(?:(?:private|protected|public|static|final|transient|volatile)\s+)*"
    r"([A-Z][\w.]*(?:<[^;{}()=]*>)?)\s+([a-z_]\w*)\s*(?:[;=,)])")


def split_params(params):
    parts, depth, cur = [], 0, []
    for ch in params:
        if ch in "<([":
            depth += 1
        elif ch in ">)]":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        parts.append("".join(cur))
    return parts


def param_types(params):
    types = []
    for p in split_params(params):
        p = re.sub(r"@\w+(?:\.\w+)*(?:\([^)]*\))?", " ", p)
        p = re.sub(r"\bfinal\b", " ", p)
        toks = p.split()
        if len(toks) >= 2:
            types.append(re.sub(r"\s+", "", " ".join(toks[:-1])))
        elif toks:
            types.append(toks[0])
    return types


def extract_methods(text):
    """Methods with an explicit access modifier. Returns dicts: name, params (type list), key,
    start (annotation zone start), sig_start, body_start, body_end, body, header, annotations."""
    masked = mask_java(text)
    methods = []
    pos = 0
    while True:
        mo = METHOD_RE.search(masked, pos)
        if not mo:
            break
        name = mo.group(1)
        prefix = masked[mo.start():mo.start(1)]
        paren = mo.end() - 1
        pos = mo.end()
        if name in JAVA_KEYWORDS or re.search(r"\b(class|interface|enum|record|new|return)\b", prefix):
            continue
        close = match_close(masked, paren)
        if close < 0:
            continue
        tail = re.match(r"\s*(?:throws\s+[\w.,\s<>]+?)?\s*([{;])", masked[close + 1:])
        if not tail or tail.group(1) != "{":
            continue
        body_start = close + 1 + tail.end(1) - 1
        body_end = match_close(masked, body_start, "{", "}")
        if body_end < 0:
            continue
        zone_start = max(masked.rfind(";", 0, mo.start()), masked.rfind("}", 0, mo.start()),
                         masked.rfind("{", 0, mo.start())) + 1
        annotations = masked[zone_start:mo.start()]
        params = param_types(text[paren + 1:close])
        methods.append({
            "name": name,
            "params": params,
            "key": "%s(%s)" % (name, ",".join(params)),
            "start": zone_start,
            "sig_start": mo.start(),
            "body_start": body_start,
            "body_end": body_end,
            "header": re.sub(r"\s+", " ", text[mo.start():body_start]).strip(),
            "annotations": re.sub(r"\s+", " ", annotations).strip(),
            "body": text[body_start:body_end + 1],
            "mbody": masked[body_start:body_end + 1],
        })
        pos = body_end + 1
    return methods


def field_types(text):
    """name -> simple type (generic args dropped) for fields, constructor params and locals."""
    masked = mask_java(text)
    out = {}
    for mo in FIELD_RE.finditer(masked):
        typ, name = mo.group(1), mo.group(2)
        out.setdefault(name, re.sub(r"<.*", "", typ).split(".")[-1])
    return out


def decap(name):
    return name[:1].lower() + name[1:] if name else name


# ---------------------------------------------------------------- shared Api interface
def parse_api_interface(text):
    """Return {method_name: "VERB /path"} from @RequestMapping blocks of a generated interface."""
    masked = mask_java(text)
    constants = {}
    for mo in re.finditer(r"\bString\s+(\w+)\s*=\s*\"([^\"]*)\"\s*;", text):
        constants[mo.group(1)] = mo.group(2)
    routes = {}
    for mo in re.finditer(r"@RequestMapping\s*\(", masked):
        open_idx = mo.end() - 1
        close = match_close(masked, open_idx)
        if close < 0:
            continue
        ann = text[open_idx + 1:close]
        verb = re.search(r"method\s*=\s*\{?\s*(?:RequestMethod\.)?([A-Z]+)", ann)
        val = re.search(r"(?:value|path)\s*=\s*\{?\s*(?:\"([^\"]*)\"|([\w.]+))", ann)
        if not val:
            val = re.match(r"\s*\{?\s*\"([^\"]*)\"", ann)
            path = val.group(1) if val else None
        else:
            path = val.group(1) if val.group(1) is not None else constants.get(val.group(2).split(".")[-1])
        name = _next_method_name(masked, close + 1)
        if not name or not verb or path is None:
            continue
        routes.setdefault(name, "%s %s" % (verb.group(1), path))
    return routes


def _next_method_name(masked, i):
    n = len(masked)
    while i < n:
        while i < n and masked[i].isspace():
            i += 1
        if i < n and masked[i] == "@":
            mo = re.match(r"@[\w.]+\s*", masked[i:])
            i += mo.end()
            if i < n and masked[i] == "(":
                close = match_close(masked, i)
                if close < 0:
                    return None
                i = close + 1
            continue
        break
    paren = masked.find("(", i)
    if paren < 0:
        return None
    sig = masked[i:paren]
    if re.search(r"[;{}]|\b(class|interface|enum)\b", sig):
        return None
    mo = re.search(r"(\w+)\s*$", sig)
    return mo.group(1) if mo else None


# ---------------------------------------------------------------- routing scan
def service_java_prefix(service):
    return "backend/services/%s/src/main/java" % service


class Scanner:
    def __init__(self, git, cfg):
        self.git = git
        self.cfg = cfg
        self._parsed = {}

    def _cached(self, kind, sha, fn):
        key = (kind, sha)
        if key not in self._parsed:
            self._parsed[key] = fn(self.git.blob(sha))
        return self._parsed[key]

    def scan(self, ref, service):
        """Return {route_key: entry} for one service at one ref."""
        scfg = self.cfg.get("services", {}).get(service, {})
        legacy_beans = set(scfg.get("legacy_beans", []))
        prefix = service_java_prefix(service)
        tree = self.git.ls_tree(ref, [prefix, "backend/shared"])
        svc_files = {p: s for p, s in tree.items() if p.startswith(prefix + "/")}
        api_files = {p: s for p, s in tree.items()
                     if p.startswith("backend/shared/") and re.search(r"/dto/api/[^/]*Api\.java$", p)}
        by_basename = {}
        for p in svc_files:
            by_basename.setdefault(os.path.basename(p)[:-5] if p.endswith(".java") else None, []).append(p)
        entries = {}
        controllers = sorted(p for p in svc_files if re.search(r"/api/[^/]*Controller\.java$", p))
        for cpath in controllers:
            ctext = self.git.blob(svc_files[cpath])
            routes = {}
            for iface in self._interfaces(ctext):
                ipath = self._find_api(iface, ctext, api_files)
                if ipath:
                    for k, v in self._cached("api", api_files[ipath], parse_api_interface).items():
                        routes.setdefault(k, v)
            fields = self._cached("fields", svc_files[cpath], field_types)
            for m in self._cached("methods", svc_files[cpath], extract_methods):
                if "@Override" not in m["annotations"] or m["name"] not in routes:
                    continue
                route = routes[m["name"]]
                entry = {"service": service, "method": m["name"], "route": route,
                         "controller": cpath}
                ckey = ("classify", svc_files[cpath], m["key"],
                        tuple(svc_files.get(p) for p in self._bean_paths(m["body"], fields, by_basename)))
                if ckey not in self._parsed:
                    self._parsed[ckey] = self._classify(m["body"], fields, svc_files, by_basename, legacy_beans)
                entry.update(self._parsed[ckey])
                entries[route] = entry
        return entries

    @staticmethod
    def _interfaces(ctext):
        mo = re.search(r"\bclass\s+\w+[^{]*?\bimplements\s+([^{]+)\{", mask_java(ctext))
        if not mo:
            return []
        return [re.sub(r"<.*", "", x).strip().split(".")[-1] for x in mo.group(1).split(",") if x.strip()]

    @staticmethod
    def _find_api(iface, ctext, api_files):
        cands = [p for p in api_files if os.path.basename(p) == iface + ".java"]
        if len(cands) > 1:
            imp = re.search(r"import\s+([\w.]+)\." + re.escape(iface) + r"\s*;", ctext)
            if imp:
                suffix = imp.group(1).replace(".", "/") + "/" + iface + ".java"
                cands = [p for p in cands if p.endswith(suffix)] or cands
        return sorted(cands)[0] if cands else None

    @staticmethod
    def _bean_paths(body, fields, by_basename):
        paths = []
        for name in set(re.findall(r"(?<![\w.])(?:this\.)?([a-z_]\w*)\.\w+\s*\(", body)):
            typ = fields.get(name)
            if typ:
                paths += by_basename.get(typ, []) + by_basename.get(typ + "Impl", [])
        return sorted(paths)

    def _classify(self, body, fields, svc_files, by_basename, legacy_beans):
        bean = called = btype = None
        masked = mask_java(body)
        for mo in re.finditer(r"(?<![\w.])(?:this\.)?([a-z_]\w*)\.(\w+)\s*\(", masked):
            name = mo.group(1)
            typ = fields.get(name)
            if not typ:
                continue
            if name in legacy_beans or decap(typ) in legacy_beans or typ in by_basename:
                bean, called, btype = name, mo.group(2), typ
                break
        if not bean:
            if DB_URL_CALL in body:
                return {"status": "legacy", "where": "controller body", "bean": None}
            return {"status": "migrated", "where": "no bean call", "bean": None}
        where = "%s.%s" % (bean, called)
        legacy_bean = bean in legacy_beans or decap(btype) in legacy_beans
        info = {"bean": bean, "bean_method": called}
        cpaths = by_basename.get(btype, []) + by_basename.get(btype + "Impl", [])
        analysis = None
        for cp in cpaths:
            analysis = self._analyze_method(svc_files[cp], called, legacy_beans)
            if analysis["resolved"]:
                break
        if analysis and analysis["resolved"]:
            if analysis["db"]:
                info.update(status="legacy", where=where)
            elif analysis["via_legacy"]:
                info.update(status="legacy", where="%s via %s" % (where, analysis["via_legacy"]))
            elif analysis["other"]:
                info.update(status="proxied-elsewhere",
                            where="%s -> %s" % (where, ",".join(sorted(analysis["other"]))))
            elif legacy_bean:
                info.update(status="legacy", where=where + " (legacy bean)")
            else:
                info.update(status="migrated", where=where)
        else:
            status = "legacy" if legacy_bean else "migrated"
            info.update(status=status, where=where + " (method not resolved)")
        return info

    def _analyze_method(self, sha, name, legacy_beans, depth_limit=5):
        key = ("analysis", sha, name, tuple(sorted(legacy_beans)))
        if key not in self._parsed:
            self._parsed[key] = self._analyze_uncached(sha, name, legacy_beans, depth_limit)
        return self._parsed[key]

    def _analyze_uncached(self, sha, name, legacy_beans, depth_limit):
        methods = self._cached("methods", sha, extract_methods)
        fields = self._cached("fields", sha, field_types)
        by_name = {}
        for m in methods:
            by_name.setdefault(m["name"], []).append(m)
        res = {"resolved": name in by_name, "db": False, "other": set(), "via_legacy": None}
        if not res["resolved"]:
            return res
        seen, frontier = set(), [name]
        for _ in range(depth_limit):
            nxt = []
            for nm in frontier:
                if nm in seen:
                    continue
                seen.add(nm)
                for m in by_name.get(nm, []):
                    mbody = m["mbody"]
                    if DB_URL_CALL in mbody:
                        res["db"] = True
                    for o in OTHER_URL_RE.findall(mbody):
                        if o != "Database":
                            res["other"].add(o.lower())
                    for mo in re.finditer(r"(?<![\w.])(?:this\.)?([a-z_]\w*)\.(\w+)\s*\(", mbody):
                        ftype = fields.get(mo.group(1))
                        if ftype and not res["via_legacy"] and (
                                mo.group(1) in legacy_beans or decap(ftype) in legacy_beans):
                            res["via_legacy"] = mo.group(1)
                    for mo in re.finditer(r"(?<![\w.])(?:this\.)?(\w+)\s*\(", mbody):
                        if mo.group(1) in by_name and mo.group(1) not in seen:
                            nxt.append(mo.group(1))
            frontier = nxt
            if not frontier:
                break
        return res


# ---------------------------------------------------------------- refs and PRs
def task_refs(git, globs):
    if not globs:
        return []
    return sorted(r for r in git.refs() if any(fnmatch.fnmatchcase(r, g) for g in globs))


def open_pr_refs(repo, git, warnings=None):
    """[(ref, label)] for open PR heads that exist locally as origin/<head>. Skipped silently when
    gh is not installed; a gh failure adds one warning line (e.g. not authenticated)."""
    if not shutil.which("gh"):
        return []
    try:
        proc = subprocess.run(
            ["gh", "pr", "list", "--state", "open", "--limit", "200",
             "--json", "headRefName,number,author"],
            cwd=repo, capture_output=True, text=True, timeout=30)
        if proc.returncode != 0:
            if warnings is not None:
                first = ((proc.stderr or "").strip().splitlines() or ["exit %d" % proc.returncode])[0]
                warnings.append("open-PR scan skipped: gh: %s" % first[:160])
            return []
        prs = json.loads(proc.stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        if warnings is not None:
            warnings.append("open-PR scan skipped: %s" % str(exc)[:160])
        return []
    out = []
    for pr in prs:
        head = pr.get("headRefName")
        if not head:
            continue
        ref = "origin/" + head
        if git.commit_of(ref):
            author = (pr.get("author") or {}).get("login") or "?"
            out.append((ref, "PR#%s/%s" % (pr.get("number"), author)))
    return out


# ---------------------------------------------------------------- main
def build_inventory(cfg, ref=None, only_service=None, include_prs=True):
    repo = cfg.get("app_repo")
    if not repo or not os.path.isdir(repo):
        raise GitError("app_repo not found: %s" % repo)
    git = Git(repo)
    base = ref or cfg.get("base_ref") or "origin/production-baseline"
    base_commit = git.commit_of(base)
    if not base_commit:
        raise GitError("ref missing: %s" % base)
    excluded = set(cfg.get("excluded_services", []))
    services = [s for s in cfg.get("in_scope_services", []) if s not in excluded]
    if only_service:
        services = [s for s in services if s == only_service] or [only_service]
    scanner = Scanner(git, cfg)
    warnings = []

    labels = {}  # commit -> (ref, [labels])
    candidates = [(r, r) for r in cfg.get("scan_refs", [])]
    candidates += [(r, r) for r in task_refs(git, cfg.get("task_branch_globs", []))]
    if include_prs:
        candidates += open_pr_refs(repo, git, warnings)
    for r, label in candidates:
        c = git.commit_of(r)
        if not c:
            warnings.append("ref missing, skipped: %s" % r)
            continue
        if c == base_commit:
            continue
        labels.setdefault(c, [r, []])
        if label not in labels[c][1]:
            labels[c][1].append(label)

    rows = []
    for svc in services:
        try:
            base_entries = scanner.scan(base, svc)
        except GitError as exc:
            warnings.append("%s: %s" % (svc, exc))
            continue
        inflight = {}
        for commit, (r, labs) in labels.items():
            try:
                ref_entries = scanner.scan(commit, svc)
            except GitError as exc:
                warnings.append("%s@%s: %s" % (svc, r, exc))
                continue
            for route, e in base_entries.items():
                re_ = ref_entries.get(route)
                if e["status"] == "legacy" and re_ and re_["status"] == "migrated":
                    inflight.setdefault(route, []).extend(labs)
        for route in sorted(base_entries, key=lambda k: (k.split(" ", 1)[-1], k)):
            e = dict(base_entries[route])
            if route in inflight:
                labs = sorted(set(inflight[route]), key=lambda l: (not l.startswith("PR#"), l))
                e["status"] = "in-progress"
                e["in_flight"] = labs
                e["where"] = ", ".join(labs[:3]) + (" (+%d more)" % (len(labs) - 3) if len(labs) > 3 else "")
            rows.append(e)
    counts = {}
    for r in rows:
        counts.setdefault(r["service"], {}).setdefault(r["status"], 0)
        counts[r["service"]][r["status"]] += 1
    return {"base_ref": base, "base_commit": base_commit, "services": services,
            "refs_scanned": sorted({l for _, labs in labels.values() for l in labs}),
            "counts": counts, "rows": rows, "warnings": warnings}


CLOSED_LABEL = "PostgreSQL-backed (approved exception)"


def ledger_function_phases(cfg):
    """function name -> terminal phase (done | closed:no-change) of its ledger unit (v0.7.0)."""
    out = {}
    try:
        root = zmlib.ledger_root(cfg) / "endpoints"
        for p in sorted(root.glob("*/*/manifest.json")) if root.is_dir() else []:
            m = zmlib.read_json(p, {})
            name = (m.get("function") or {}).get("name")
            if name and m.get("phase") in ("done", "closed:no-change"):
                out[name] = m["phase"]
    except Exception:
        pass
    return out


def function_totals(rows):
    """Completion metrics. A closed:no-change (PostgreSQL-backed exception) is never Java-migrated,
    and a function-backed function is never migrated."""
    t = {"java_migrated": 0, "postgresql_backed_exception": 0, "function_backed_open": 0,
         "legacy_or_partial": 0, "needs_check": 0}
    for r in rows:
        if r.get("closure"):
            t["postgresql_backed_exception"] += 1
        elif r.get("ledger_phase") == "done" or r["status"] == "migrated":
            t["java_migrated"] += 1
        elif r["status"] == "function-backed":
            t["function_backed_open"] += 1
        elif r["status"] in ("legacy", "partial"):
            t["legacy_or_partial"] += 1
        else:
            t["needs_check"] += 1
    return t


def function_backlog(args):
    """v0.4.0: backlog per database function (status from its invocation map), endpoint-independent."""
    import csv
    import trace_callers as tc
    names = list(args.function or [])
    if args.functions_csv:
        try:
            with open(args.functions_csv, newline="", encoding="utf-8") as fh:
                for r in csv.DictReader(fh):
                    r = {k.strip().lower(): (v or "").strip() for k, v in r.items() if k}
                    if r.get("function"):
                        names.append(r["function"])
        except OSError as exc:
            print("usage error: %s" % exc, file=sys.stderr)
            return zmlib.EXIT_USAGE
    try:
        cfg = zmlib.load_config()
    except (Exception, SystemExit) as exc:
        print("config error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    rows = []
    phases = ledger_function_phases(cfg)
    for name in names:
        tracer = tc.Tracer(tc.Repo(zmlib.app_repo(cfg), args.ref), function_field_patterns=cfg.get("function_field_patterns"))
        ns = argparse.Namespace(function=name, gql_field=None, document=None, method=None, endpoint=None)
        try:
            seeds, meta = tc.resolve(tracer, ns)
            paths = [p for s in seeds for p in tracer.walk(s)]
        except tc.GitError as exc:
            print("environment unavailable: %s" % exc, file=sys.stderr)
            return zmlib.EXIT_ENV
        res = tc.summarize(paths, meta, tracer.notes)
        lph = phases.get(name.split("(")[0].split(".")[-1])
        closure = lph == "closed:no-change"
        rows.append({"function": name, "status": res["status"],
                     "start": "no (closed: %s)" % CLOSED_LABEL if closure else
                              ("no (done in the ledger)" if lph == "done" else res["start_allowed"]),
                     "closure": CLOSED_LABEL if closure else None, "ledger_phase": lph,
                     "function_backed_paths": res["function_backed_paths"],
                     "overall_entry": res["overall_entry"],
                     "paths": len(paths), "possibly_dead": len(res["possibly_dead_paths"]),
                     "services": res["services"], "rest_endpoints": sorted({p["entry"]["detail"] for p in paths
                                                                          if p["entry"]["kind"] == "rest-endpoint"})})
    totals = function_totals(rows)
    _event(event="inventory_functions", detail="functions=%d" % len(rows))
    if args.json:
        print(json.dumps({"functions": rows, "totals": totals}, indent=1))
    else:
        print("function | status | start | entry | paths (dead) | services | rest endpoints (optional)")
        for r in rows:
            print("%s | %s%s | %s | %s | %d (%d) | %s | %s" % (
                r["function"], r["status"], " — %s" % r["closure"] if r["closure"] else "", r["start"],
                r["overall_entry"], r["paths"], r["possibly_dead"], ",".join(r["services"]) or "-",
                "; ".join(r["rest_endpoints"]) or "-"))
        print("totals: java-migrated %(java_migrated)d · %(label)s %(postgresql_backed_exception)d (not Java-migrated) · "
              "function-backed open %(function_backed_open)d · legacy/partial %(legacy_or_partial)d · "
              "needs check %(needs_check)d" % dict(totals, label=CLOSED_LABEL))
        if any(r["status"] == "function-backed" or r["function_backed_paths"] for r in rows):
            print("function-backed = called through a PostGraphile function field: transport moved, logic still in "
                  "PostgreSQL (not migrated; keep-function vs reimplement-java is the user's decision)")
        if any(r["start"] == "ask" for r in rows):
            print("start ask = not-referenced/unknown: check the catalog (db_objects.py, needs db_read) and the "
                  "ledger before starting; never assume it is reimplemented or dead")
    return zmlib.EXIT_OK


def allow_replays(inv):
    """Pilot/replay mode: endpoints already migrated on another ref become pickable `legacy` rows
    marked `replay`, so a pilot can rerun a shipped migration. Never use for real work."""
    for r in inv["rows"]:
        if r["status"] == "in-progress":
            r["status"] = "legacy"
            r["replay"] = True
            r["where"] = "replay; migrated on: " + r["where"]
    counts = {}
    for r in inv["rows"]:
        counts.setdefault(r["service"], {}).setdefault(r["status"], 0)
        counts[r["service"]][r["status"]] += 1
    inv["counts"] = counts
    inv["replay_mode"] = True
    return inv


def render_text(inv, verbose=False):
    lines = ["inventory @ %s (%s)" % (inv["base_ref"], inv["base_commit"][:10]),
             "refs scanned for in-flight work: %d" % len(inv["refs_scanned"])]
    for svc in inv["services"]:
        c = inv["counts"].get(svc, {})
        lines.append("  %-16s %s" % (svc, " ".join("%s=%d" % kv for kv in sorted(c.items())) or "no routes"))
    shown = [r for r in inv["rows"] if verbose or r["status"] != "migrated"]
    lines.append("")
    lines.append("service | method | route | status | where" + ("" if verbose else "   (migrated hidden; --verbose)"))
    for r in shown:
        lines.append("%s | %s | %s | %s | %s" % (r["service"], r["method"], r["route"], r["status"], r["where"]))
    for w in inv["warnings"][:10]:
        lines.append("warning: " + w)
    if len(lines) > MAX_TEXT_LINES and not verbose:
        extra = len(lines) - MAX_TEXT_LINES
        lines = lines[:MAX_TEXT_LINES] + ["... %d more lines (use --json or --verbose)" % extra]
    return "\n".join(lines)


def _event(**fields):
    try:
        zmlib.append_event(**dict({"actor": "script", "tool": TOOL, "decision": "n/a"}, **fields))
    except Exception as exc:  # audit failure must be visible but not fatal
        print("warning: could not append event: %s" % exc, file=sys.stderr)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="inventory.py", description=__doc__.splitlines()[0])
    ap.add_argument("--ref", help="base ref (default: config base_ref)")
    ap.add_argument("--service", help="only this service")
    ap.add_argument("--json", action="store_true", help="machine output")
    ap.add_argument("--verbose", action="store_true", help="show migrated rows too")
    ap.add_argument("--no-prs", action="store_true", help="skip open-PR scan via gh")
    ap.add_argument("--allow-in-progress", action="store_true",
                    help="pilot/replay: list endpoints migrated on other refs as legacy (replay) instead of "
                         "in-progress, keeping where they were migrated")
    ap.add_argument("--function", action="append", help="function-centric backlog: trace this DB function "
                                                         "(repeatable)")
    ap.add_argument("--functions-csv", help="function-centric backlog from a task CSV (column 'function')")
    args = ap.parse_args(argv)
    if args.function or args.functions_csv:
        return function_backlog(args)
    try:
        cfg = zmlib.load_config()
    except (Exception, SystemExit) as exc:  # zmlib.ConfigMissing is a SystemExit
        print("config error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    try:
        inv = build_inventory(cfg, args.ref, args.service, include_prs=not args.no_prs)
    except GitError as exc:
        print("environment unavailable: %s" % exc, file=sys.stderr)
        _event(event="inventory", detail="git error")
        return zmlib.EXIT_ENV
    if args.allow_in_progress:
        allow_replays(inv)
    _event(event="inventory", detail=json.dumps(inv["counts"], sort_keys=True)[:400])
    print(json.dumps(inv, indent=1) if args.json else render_text(inv, args.verbose))
    return zmlib.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
