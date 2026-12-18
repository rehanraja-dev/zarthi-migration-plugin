"""Code checks on the migration diff, used by audit_diff.py (no CLI, no network, no writes).

Errors (fail the audit):
  unused-document  a .graphql document that no main Java code of its service uses
  unused-dto       a class under dto/graphql that only other unused DTOs (or nothing) use
  Both cover new files and old files whose last caller this diff removed, never files that were
  already unused at the base.
Warnings (reported, resolved in review; legacy parity can justify them):
  unguarded-get    an added `x.get()` with no isPresent()/isEmpty() check on x earlier in the method
  no-error-code    an added `new BusinessException(message)`: the one-argument form has a null code
  universal-view   added code reads a *_universal view, which skips RLS
An unused file can stay only through an approved deviation "unused file approved: <path>".
"""
import os
import re
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import check_variables  # noqa: E402
from inventory import METHOD_RE, mask_java, match_close, split_params  # noqa: E402

ERROR, WARNING = "error", "warning"
DEVIATION_PREFIX = "unused file approved:"
_MAIN_RE = re.compile(r"^(backend/services/[^/]+)/src/main/(java|resources/graphql-documents)/")
_HUNK_RE = re.compile(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", re.M)
_GET_RE = re.compile(r"([\w.]+(?:\([^()]*\))?(?:\s*\.\s*\w+\([^()]*\))*)\s*\.\s*get\s*\(\s*\)")
_EXC_RE = re.compile(r"\bnew\s+BusinessException\s*(\()")
_UNIVERSAL_RE = re.compile(r"\w*(?:_universal|[a-z0-9]Universal)\w*")
_NOT_OPTIONAL = r"(?:\w*Supplier|Atomic\w+|\w*ThreadLocal|\w*Provider|\w*Reference|\w*Future)"


def added_lines(diff_text):
    """Line numbers (new side) added by a `git diff -U0` output."""
    out = set()
    for start, count in _HUNK_RE.findall(diff_text or ""):
        out.update(range(int(start), int(start) + (int(count) if count else 1)))
    return out


def _finding(path, line, rule, level, message):
    return {"path": path, "line": line, "rule": rule, "level": level, "message": message}


def _approved_unused(manifest):
    out = set()
    for d in (manifest or {}).get("deviations") or []:
        summary = str(d.get("summary") or "").strip()
        if d.get("status") == "approved" and summary.lower().startswith(DEVIATION_PREFIX):
            rest = summary[len(DEVIATION_PREFIX):].split()
            if rest:
                out.add(rest[0].rstrip(".,;"))
    return out


def _unused_documents(java, docs):
    """Documents no Java file uses. java: {path: text}; docs: repo paths."""
    check_variables._NC_CACHE.clear()
    check_variables._JAVA_CACHE[""] = sorted(java.items())
    try:
        return {d for d in docs if not check_variables.call_sites("", os.path.splitext(os.path.basename(d))[0])}
    finally:
        check_variables._JAVA_CACHE.pop("", None)
        check_variables._NC_CACHE.clear()


def _unused_dtos(java):
    """dto/graphql classes that no file outside the unused set names (an import alone is not a use)."""
    words = {p: set(re.findall(r"\w+", re.sub(r"(?m)^\s*import\s[^;]*;", "", mask_java(t)))) for p, t in java.items()}
    unused = {p: os.path.splitext(os.path.basename(p))[0] for p in java if "/dto/graphql/" in p}
    live = [p for p in java if p not in unused]
    while live:
        seen = words[live.pop()]
        for p in [p for p, name in unused.items() if name in seen]:
            del unused[p]
            live.append(p)
    return set(unused)


def unused_files(repo, before, manifest=None):
    """Errors for documents and GraphQL DTOs left without a live caller by this diff: new files nobody
    uses, and old files whose last caller the migration removed. Files already unused at the base are
    not reported. before: {changed repo path: text at the base, or None when the file is new}."""
    approved = _approved_unused(manifest)
    out = []
    for service in sorted({m.group(1) for m in map(_MAIN_RE.match, before) if m}):
        now, docs = {}, set()
        for dirpath, _, names in os.walk(os.path.join(repo, service, "src", "main")):
            for name in names:
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, repo).replace(os.sep, "/")
                mo = _MAIN_RE.match(rel)
                if mo and rel.endswith(".graphql") and mo.group(2) != "java":
                    docs.add(rel)
                elif mo and rel.endswith(".java"):
                    with open(full, encoding="utf-8", errors="replace") as fh:
                        now[rel] = fh.read()
        base = dict(now)
        for p, text in before.items():
            if p.startswith(service + "/src/main/java/") and p.endswith(".java"):
                base.pop(p, None)
                if text is not None:
                    base[p] = text
        gone_docs = _unused_documents(now, docs)
        old_docs = _unused_documents(base, {d for d in gone_docs if before.get(d, "") is not None})
        gone_dtos = _unused_dtos(now)
        old_dtos = _unused_dtos(base) if gone_dtos else set()
        for p in sorted((gone_docs - old_docs) | (gone_dtos - old_dtos)):
            if p in approved:
                continue
            rule = "unused-document" if p.endswith(".graphql") else "unused-dto"
            why = "new file that no live code uses" if before.get(p, "") is None \
                else "this change removed its last live caller"
            out.append(_finding(p, 1, rule, ERROR, why + ": remove it or wire it in"))
    return out


def _line(text, pos):
    return text.count("\n", 0, pos) + 1


def java_findings(path, text, added):
    """Warnings for added lines of a main Java file."""
    masked = mask_java(text)
    out = []
    starts = [m.start() for m in METHOD_RE.finditer(masked)]
    for m in _GET_RE.finditer(masked):
        line = _line(masked, m.end())
        if line not in added:
            continue
        recv = re.sub(r"\s+", "", m.group(1))
        if re.search(r"\b%s(?:\s*<[^;{}()=]*>)?\s+%s\b" % (_NOT_OPTIONAL, re.escape(recv)), masked):
            continue
        begin = max([s for s in starts if s <= m.start()] or [0])
        before = re.sub(r"\s+", "", masked[begin:m.start()])
        if re.search(r"(?<![\w.])%s\.(?:isPresent|isEmpty)\(\)" % re.escape(recv), before):
            continue
        out.append(_finding(path, line, "unguarded-get", WARNING,
                            "%s.get() has no isPresent() check before it: a missing field throws" % recv))
    for m in _EXC_RE.finditer(masked):
        close = match_close(masked, m.start(1))
        if close < 0 or not added.intersection(range(_line(masked, m.start()), _line(masked, close) + 1)):
            continue
        if len([a for a in split_params(masked[m.end(1):close]) if a.strip()]) == 1:
            out.append(_finding(path, _line(masked, m.start()), "no-error-code", WARNING,
                                "BusinessException with only a message returns a null error code: "
                                "pass the code legacy returned"))
    return out + _universal(path, mask_java(text, keep_strings=True), added)


def _universal(path, code, added):
    out, seen = [], set()
    for n, line in enumerate(code.splitlines(), 1):
        for name in _UNIVERSAL_RE.findall(line) if n in added else ():
            if name not in seen:
                seen.add(name)
                out.append(_finding(path, n, "universal-view", WARNING,
                                    "%s is a view that skips RLS: use it only if legacy read the view, "
                                    "else read the base table" % name))
    return out


def document_findings(path, text, added):
    return _universal(path, re.sub(r"#[^\n]*", "", text), added)


def check(repo, files, manifest=None):
    """files: {changed repo path: {"before": base text or None, "text": text now or None, "added": set of
    line numbers}}. Errors first."""
    out = unused_files(repo, {p: f["before"] for p, f in files.items()}, manifest)
    for p, f in sorted(files.items()):
        mo = _MAIN_RE.match(p) if f["text"] is not None else None
        if mo and p.endswith(".java"):
            out += java_findings(p, f["text"], f["added"])
        elif mo and p.endswith(".graphql"):
            out += document_findings(p, f["text"], f["added"])
    return out
