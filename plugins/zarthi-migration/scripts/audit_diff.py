#!/usr/bin/env python3
"""Audit changed paths in the app repo against the endpoint manifest and the path tiers.

Changed = `git diff --name-only <base>...HEAD` + `git status --porcelain`. Each path is classified
with zmlib.classify_path (SPEC 4.1 tiers); service classes get a method-level check (base vs
working tree) and the controller gets the controller-switch check. code_checks.py then looks at the
changed code: documents/DTOs the diff leaves unused are violations, its warnings are listed for review. Exit 1 on
any violation.
"""
import argparse
import difflib
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import code_checks  # noqa: E402
import zmlib  # noqa: E402
from inventory import extract_methods, mask_java  # noqa: E402

TOOL = "audit_diff"
MAX_TEXT_LINES = 150
CONTROLLER_FORBIDDEN = ("ResponseEntity.status", "HttpStatus.", "throw new", "@ExceptionHandler",
                        "if (", "try {", "catch (")


class GitError(Exception):
    pass


def git(repo, *args, check=True):
    proc = subprocess.run(["git", "-C", repo, *args], capture_output=True, text=True)
    if check and proc.returncode != 0:
        raise GitError((proc.stderr or "").strip()[:300] or "git %s failed" % args[0])
    return proc.stdout if proc.returncode == 0 else None


def changed_paths(repo, base):
    if git(repo, "rev-parse", "--verify", "--quiet", base + "^{commit}", check=False) is None:
        raise GitError("ref missing: %s" % base)
    paths = {}
    for p in git(repo, "diff", "--name-only", "%s...HEAD" % base).splitlines():
        if p.strip():
            paths[p.strip()] = "committed"
    for line in git(repo, "status", "--porcelain", "--untracked-files=all").splitlines():
        if len(line) < 4:
            continue
        p = line[3:]
        if " -> " in p:
            p = p.split(" -> ", 1)[1]
        p = p.strip().strip('"')
        paths[p] = "uncommitted" if p not in paths else paths[p] + "+uncommitted"
    return paths


def file_at(repo, ref, path):
    return git(repo, "show", "%s:%s" % (ref, path), check=False)


def worktree(repo, path):
    try:
        with open(os.path.join(repo, path), encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return None


_TOK_RE = re.compile(r'"""[\s\S]*?"""|"(?:\\.|[^"\\\n])*"|\'(?:\\.|[^\'\\\n])*\'|\w+|[^\w\s]')


def _norm(body):
    """Token-level normal form: comments dropped, whitespace between tokens ignored."""
    return " ".join(_TOK_RE.findall(mask_java(body, keep_strings=True)))


def method_check(before, after, rule):
    """Violations for a service class: changed method not allowed, removed method, new method."""
    allowed = set(rule.get("allowed_methods") or [])
    allow_new = bool(rule.get("allow_new_methods"))
    if after is None:
        return ["file deleted"]
    try:
        a = {m["key"]: m for m in extract_methods(after)}
        b = {m["key"]: m for m in extract_methods(before)} if before is not None else {}
    except Exception as exc:  # unparseable -> ask
        return ["unparseable: %s" % exc]
    out = []
    names_after = {m["name"] for m in a.values()}
    for key, m in b.items():
        if key not in a:
            if m["header"].startswith("public") and m["name"] not in names_after:
                out.append("public method removed or renamed: %s" % key)
            elif m["name"] not in allowed:
                out.append("method signature changed: %s" % key)
        elif _norm(m["body"]) != _norm(a[key]["body"]) or m["header"] != a[key]["header"]:
            if m["name"] not in allowed:
                out.append("changed method not in allowed_methods: %s" % key)
    for key in a:
        if key not in b and not allow_new and a[key]["name"] not in allowed:
            out.append("new method not allowed: %s" % key)
    return out


def _sig_lines(text):
    lines = set()
    for line in mask_java(text, keep_strings=True).splitlines():
        s = line.strip()
        if s.startswith("@") or re.match(r"(public|protected|private)\b.*\(", s) or re.match(r".*\bclass\b", s):
            lines.add(re.sub(r"\s+", " ", s))
    return lines


def controller_check(before, after):
    if before is None or after is None:
        return ["controller added or deleted"]
    out = []
    if _sig_lines(before) != _sig_lines(after):
        out.append("annotation/signature lines changed")
    diff = list(difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=0))
    changed = [l for l in diff if l[:1] in "+-" and not l.startswith(("+++", "---"))]
    added = [l[1:] for l in changed if l.startswith("+")]
    if len(changed) > 5:
        out.append("%d changed lines (max 5)" % len(changed))
    for tok in CONTROLLER_FORBIDDEN:
        if any(tok in l for l in added):
            out.append("added line contains '%s'" % tok)
    return out


def code_findings(repo, base, paths, manifest):
    files = {}
    for p in paths:
        if not p.endswith((".java", ".graphql")):
            continue
        before, text = file_at(repo, base, p), worktree(repo, p)
        if text is None:  # deleted
            added = set()
        elif before is None:
            added = set(range(1, text.count("\n") + 2))
        else:
            added = code_checks.added_lines(
                git(repo, "diff", "--no-ext-diff", "--no-color", "-U0", base, "--", p))
        files[p] = {"before": before, "text": text, "added": added}
    return code_checks.check(repo, files, manifest)


def audit(repo, base, manifest):
    paths = changed_paths(repo, base)
    service_classes = (manifest or {}).get("service_classes") or {}
    ctrl = ((manifest or {}).get("controller") or {}).get("file")
    ctrl_switch = bool((manifest or {}).get("controller_switch"))
    results, violations = [], 0
    for p in sorted(paths):
        entry = {"path": p, "state": paths[p]}
        if p == zmlib.local_test_pom_path(manifest):
            staged = git(repo, "diff", "--cached", "--name-only", "--", p)
            allowed = paths[p] == "uncommitted" and not staged.strip() and zmlib.local_test_pom_change(
                file_at(repo, "HEAD", p), worktree(repo, p))
            problems = [] if allowed else ["local test POM must be unstaged and only add the test-scoped starter"]
            entry.update(tier="allow" if allowed else "ask", rule="local_test_pom", problems=problems)
        elif zmlib.local_test_source(p, manifest):
            staged = git(repo, "diff", "--cached", "--name-only", "--", p)
            allowed = paths[p] == "uncommitted" and not staged.strip() and not zmlib.is_secret_path(p)
            problems = [] if allowed else ["local-only tests must stay unstaged and uncommitted"]
            entry.update(tier="allow" if allowed else "ask", rule="local_test_source", problems=problems)
        elif p in service_classes:
            v = method_check(file_at(repo, base, p), worktree(repo, p), service_classes[p])
            entry.update(tier="allow" if not v else "ask", rule="service_class", problems=v)
        elif ctrl and p == ctrl and ctrl_switch:
            v = controller_check(file_at(repo, base, p), worktree(repo, p))
            entry.update(tier="allow" if not v else "ask", rule="controller_switch", problems=v)
        else:
            tier, rule = zmlib.classify_path(p, manifest)
            entry.update(tier=tier, rule=rule, problems=[] if str(tier).lower() == "allow" else [rule])
        entry["violation"] = str(entry["tier"]).lower() != "allow"
        violations += entry["violation"]
        results.append(entry)
    findings = code_findings(repo, base, paths, manifest)
    violations += sum(f["level"] == code_checks.ERROR for f in findings)
    return {"base": base, "changed": len(results), "violations": violations, "paths": results,
            "code_findings": findings,
            "warnings": sum(f["level"] == code_checks.WARNING for f in findings)}


def _event(**fields):
    try:
        zmlib.append_event(**dict({"actor": "script", "tool": TOOL, "decision": "n/a"}, **fields))
    except Exception as exc:
        print("warning: could not append event: %s" % exc, file=sys.stderr)


def audit_base(repo, manifest, cfg):
    branch = (git(repo, "branch", "--show-current", check=False) or "").strip()
    parent, separator, _ = branch.partition("--")
    if separator and branch.startswith(("modernization/", "feature/")):
        merge_base = git(repo, "merge-base", "HEAD", f"refs/remotes/origin/{parent}", check=False)
        if merge_base:
            return merge_base.strip()
    return (manifest or {}).get("base_sha") or cfg.get("base_ref") or "origin/production-baseline"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="audit_diff.py", description=__doc__.splitlines()[0])
    ap.add_argument("--endpoint", help="<service>/<slug> (default: active endpoint)")
    ap.add_argument("--base", help="base ref (default: manifest base_sha, else config base_ref)")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        cfg = zmlib.load_config()
    except (Exception, SystemExit) as exc:  # zmlib.ConfigMissing is a SystemExit
        print("config error: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_USAGE
    repo = cfg.get("app_repo")
    if not repo or not os.path.isdir(repo):
        print("app_repo not found: %s" % repo, file=sys.stderr)
        return zmlib.EXIT_USAGE
    endpoint = None
    if args.endpoint:
        if "/" not in args.endpoint:
            print("--endpoint must be <service>/<slug>", file=sys.stderr)
            return zmlib.EXIT_USAGE
        endpoint = tuple(args.endpoint.split("/", 1))
    else:
        endpoint = zmlib.active_endpoint()
    manifest = None
    if endpoint:
        try:
            manifest = zmlib.read_manifest(*endpoint)
        except Exception as exc:
            print("cannot read manifest for %s/%s: %s" % (endpoint[0], endpoint[1], exc), file=sys.stderr)
            return zmlib.EXIT_USAGE
    base = args.base or audit_base(repo, manifest, cfg)
    try:
        rep = audit(repo, base, manifest)
    except GitError as exc:
        print("environment unavailable: %s" % exc, file=sys.stderr)
        return zmlib.EXIT_ENV
    ep = "%s/%s" % endpoint if endpoint else None
    rep["endpoint"] = ep
    _event(event="audit_diff", endpoint=ep, decision="deny" if rep["violations"] else "allow",
           detail="changed=%d violations=%d warnings=%d" % (rep["changed"], rep["violations"],
                                                              rep["warnings"]))
    if args.json:
        print(json.dumps(rep, indent=1))
    else:
        lines = []
        # ok paths first, violations and the summary last (callers such as ledger.py show the tail)
        for e in sorted(rep["paths"], key=lambda x: x["violation"]):
            mark = "VIOLATION" if e["violation"] else "ok"
            lines.append("%-9s %-5s %s (%s)" % (mark, e["tier"], e["path"], e["rule"]))
            lines += ["          - %s" % p for p in e["problems"][:5] if e["violation"]]
        for f in sorted(rep["code_findings"], key=lambda x: x["level"] == code_checks.ERROR):
            mark = "VIOLATION" if f["level"] == code_checks.ERROR else "warning"
            lines.append("%-9s %s:%d (%s) %s" % (mark, f["path"], f["line"], f["rule"], f["message"]))
        if len(lines) > MAX_TEXT_LINES - 1:
            lines = ["... %d earlier lines omitted (use --json)" % (len(lines) - MAX_TEXT_LINES + 2)] \
                + lines[-(MAX_TEXT_LINES - 2):]
        lines.append("audit %s vs %s: %d changed, %d violation(s), %d warning(s)" % (
            ep or "<no endpoint>", base, rep["changed"], rep["violations"], rep["warnings"]))
        print("\n".join(lines))
    return zmlib.EXIT_FINDINGS if rep["violations"] else zmlib.EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
