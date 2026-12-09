"""Shared guard engine for the zarthi-migration hooks (stdlib only).

Design: config, ledger, approvals, events and path tiers have ONE implementation, in
scripts/zmlib.py, imported here by sys.path insertion (SPEC section 1 allows this). This module
adds hook I/O, activation, and the Bash command classifier (SPEC 4.4).
"""
import glob as _glob
import json
import os
import re
import shlex
import sys
import traceback

_HERE = os.path.dirname(os.path.abspath(__file__))
_SCRIPTS = os.path.normpath(os.path.join(_HERE, "..", "..", "scripts"))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import zmlib  # noqa: E402

MAX_REASON_WORDS = 60


# ----------------------------------------------------------------------------- hook I/O

def read_input(stream=None):
    raw = (stream or sys.stdin).read()
    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError:
        data = {}
    return data if isinstance(data, dict) else {}


def clip_words(text, n=MAX_REASON_WORDS):
    words = str(text).split()
    return " ".join(words[:n]) + (" ..." if len(words) > n else "")


def pretool_output(decision, reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision,
                                   "permissionDecisionReason": clip_words(reason)}}


def emit(obj):
    if obj is not None:
        sys.stdout.write(json.dumps(obj) + "\n")
        sys.stdout.flush()


def run_hook(main, fail_decision, stream=None):
    """Run a PreToolUse guard; on crash fail closed (deny) or open-with-ask per SPEC 4."""
    try:
        emit(main(read_input(stream)))
    except Exception as e:  # pragma: no cover - exercised via tests with forced errors
        if os.environ.get("ZMIG_DEBUG"):
            traceback.print_exc()
        emit(pretool_output(fail_decision, f"zarthi-migration guard error ({e.__class__.__name__}); "
                                           f"{'denied to stay safe' if fail_decision == 'deny' else 'please review'}"))
    return 0


# ----------------------------------------------------------------------------- context

def load_cfg():
    return zmlib.load_config(required=False)


def abs_in_cwd(path, cwd):
    p = os.path.expanduser(str(path))
    if not os.path.isabs(p):
        p = os.path.join(cwd or os.getcwd(), p)
    return os.path.normpath(p)


def is_active(cfg, cwd, targets=()):
    if not cfg:
        return False
    root = str(zmlib.app_repo(cfg))
    if cwd and zmlib.is_within(cwd, root):
        return True
    return any(t and zmlib.is_within(t, root) for t in targets)


def log(inp, cfg, **fields):
    zmlib.append_event(cfg=cfg, actor="hook", session_id=inp.get("session_id"),
                       agent_type=inp.get("agent_type"), **fields)


# ----------------------------------------------------------------------------- secret / protected path checks

SECRET_SAMPLES = ["application.yaml", "application.yml", "application-dev.yml", "application.properties",
                  ".env", ".env.local", ".pgpass", "key.pem", "client-secret.json", "id_rsa"]
UNSAFE_RG_TYPES = {"yaml", "yml", "config", "properties", "all", "env", "pem"}
WALK_PRUNE = {".git", "node_modules"}
WALK_CAP = 200000


def read_secret_rule(abs_path):
    """Rule name if a path must not be read (secret files, application config); else None."""
    real = os.path.realpath(abs_path)
    for p in (abs_path, real):
        if zmlib.is_secret_path(p):
            return "secret_path"
        if zmlib.is_secret_path(p, include_config=True):
            return "application_config"
    return None


def ledger_rule(abs_path):
    real = os.path.realpath(abs_path)
    if zmlib.in_drafts(real):
        return None
    for root in (str(zmlib.data_dir()), str(zmlib.home_state_dir())):
        if zmlib.is_within(real, root):
            return "ledger_dir"
    return None


def write_protected_rule(abs_path):
    r = ledger_rule(abs_path)
    if r:
        return r
    real = os.path.realpath(abs_path)
    if zmlib.is_within(real, str(zmlib.plugin_root())):
        return "plugin_root"
    if zmlib.glob_match(real.replace(os.sep, "/"), "**/.claude/settings*"):
        return "claude_settings"
    return None


def filter_may_match_secret(pattern):
    pat = pattern.lstrip("!")
    if pattern.startswith("!"):
        return False
    base = pat.rsplit("/", 1)[-1]
    for s in SECRET_SAMPLES:
        if _fnmatch(s, base) or zmlib.glob_match("x/" + s, pat if pat.startswith("**/") else "**/" + pat):
            return True
    return False


def _fnmatch(name, pat):
    import fnmatch
    return fnmatch.fnmatchcase(name, pat)


def dir_covers_secret(path):
    """True if a recursive search under path could read a secret/config file (fail closed on cap)."""
    if not os.path.isdir(path):
        return bool(read_secret_rule(path))
    if ledger_rule(path):
        return True
    seen = 0
    for dirpath, dirnames, files in os.walk(path):
        dirnames[:] = [d for d in dirnames if d not in WALK_PRUNE]
        for fn in files:
            seen += 1
            if seen > WALK_CAP:
                return True
            if read_secret_rule(os.path.join(dirpath, fn)):
                return True
    return False


# ----------------------------------------------------------------------------- Bash classifier

META_REASON = "one plain command per call; use the plugin scripts"
LOCAL_SCRIPTS = {"inventory.py", "check_variables.py", "check_mutation.py", "audit_diff.py", "config_get.py",
                 "ledger.py", "trace_callers.py"}
GATED_SCRIPTS = {"introspect.py": "net_read", "gql_replay.py": "net_read", "sql_readonly.py": "db_read",
                 "db_objects.py": "db_read"}
MUTATION_SCRIPT = "gql_mutation_test.py"
PARITY_SCRIPT = "endpoint_parity.py"
GIT_ALLOW = {"status", "diff", "log", "show", "rev-parse", "ls-files", "grep", "fetch", "blame", "merge-base"}
GIT_DENY = {"push", "reset", "clean", "rebase", "checkout", "switch", "restore", "stash", "commit", "add",
            "rm", "mv", "config", "apply", "am", "cherry-pick", "merge", "revert", "pull", "tag", "update-ref",
            "filter-branch", "gc", "prune", "worktree", "submodule", "notes", "replace", "symbolic-ref"}
READ_CMDS = {"grep", "rg", "ls", "wc", "head", "tail", "cat", "find"}
DENY_PROGS = {
    "mvn": "use run_tests.sh", "mvnw": "use run_tests.sh", "gradle": "use run_tests.sh",
    "gradlew": "use run_tests.sh", "docker": "containers are out of scope", "kubectl": "cluster access denied",
    "helm": "cluster access denied", "terraform": "infra access denied",
    "psql": "use sql_readonly.py (approval db_read)", "pg_dump": "database access denied",
    "pg_dumpall": "database access denied", "pg_restore": "database access denied",
    "curl": "network denied; use introspect.py/gql_replay.py (approval net_read)", "wget": "network denied",
    "nc": "network denied", "ncat": "network denied", "netcat": "network denied", "ssh": "network denied",
    "scp": "network denied", "sftp": "network denied", "rsync": "network denied", "telnet": "network denied",
    "env": "environment dump denied", "printenv": "environment dump denied", "set": "environment dump denied",
    "export": "environment changes denied", "history": "history may hold secrets",
    "rm": "file writes go through Edit/Write", "mv": "file writes go through Edit/Write",
    "cp": "file writes go through Edit/Write", "sed": "file writes go through Edit/Write",
    "perl": "file writes go through Edit/Write", "awk": "file writes go through Edit/Write",
    "gawk": "file writes go through Edit/Write", "tee": "file writes go through Edit/Write",
    "dd": "file writes go through Edit/Write", "install": "file writes go through Edit/Write",
    "chmod": "permission changes denied", "chown": "permission changes denied", "ln": "links denied",
    "truncate": "file writes go through Edit/Write", "sudo": "privilege escalation denied",
    "eval": "eval denied", "exec": "exec denied", "source": "source denied", ".": "source denied",
    "xargs": "xargs denied", "node": "interpreters only via plugin scripts", "ruby": "interpreters only via plugin scripts",
    "php": "interpreters only via plugin scripts", "deno": "interpreters only via plugin scripts",
    "bun": "interpreters only via plugin scripts", "bash": "shells only for plugin .sh scripts",
    "sh": "shells only for plugin .sh scripts", "zsh": "shells only for plugin .sh scripts",
    "osascript": "denied",
}
DENY_ARG_TOKENS = ("spring-boot:run", "bootRun", "exec:java")
PY_RE = re.compile(r"^python(3(\.\d+)?)?$")


class Verdict:
    def __init__(self, decision, rule, reason, extra=None):
        self.decision, self.rule, self.reason, self.extra = decision, rule, reason, extra or {}


def _subst_plugin_root(raw):
    root = str(zmlib.plugin_root())
    return raw.replace("${CLAUDE_PLUGIN_ROOT}", root).replace("$CLAUDE_PLUGIN_ROOT", root)


def metachar_violation(raw):
    """True when the command chains, redirects, backgrounds or substitutes. Quote-aware (v0.4.0):
    `;|<>&` are literal inside single or double quotes (e.g. grep -E "a|b"); `$(` and backticks
    still expand inside double quotes, so they stay forbidden there. Unbalanced quotes are refused."""
    if "\n" in raw or "\r" in raw:
        return True
    quote, i, n = None, 0, len(raw)
    while i < n:
        c = raw[i]
        if quote == "'":
            if c == "'":
                quote = None
        elif quote == '"':
            if c == "\\":
                i += 2
                continue
            if c == '"':
                quote = None
            elif c == "`" or raw.startswith("$(", i):
                return True
        else:
            if c == "\\":
                i += 2
                continue
            if c in "'\"":
                quote = c
            elif c in ";|<>`&" or raw.startswith("$(", i):
                return True
        i += 1
    return quote is not None


def _path_candidates(args):
    """Every path-like value in argv (flag values after '=', rev:path suffixes)."""
    out = []
    for a in args:
        if not a:
            continue
        if a.startswith("-"):
            if "=" in a:
                out.append(a.split("=", 1)[1])
            continue
        out.append(a)
        if ":" in a and not a.startswith("/") and "://" not in a:
            out.append(a.split(":", 1)[1])
    return [c for c in out if c]


def _expand(cand, cwd):
    p = abs_in_cwd(cand, cwd)
    res = [p]
    if any(ch in cand for ch in "*?["):
        res.extend(_glob.glob(p, recursive=True)[:5000])
    return res


def check_path_args(args, cwd, for_write=False):
    for cand in _path_candidates(args):
        for p in _expand(cand, cwd):
            r = read_secret_rule(p) or ledger_rule(p) or (write_protected_rule(p) if for_write else None)
            if r:
                return r, cand
    return None, None


def _resolve_script(path_arg, cwd):
    p = os.path.realpath(abs_in_cwd(path_arg, cwd))
    sdir = os.path.realpath(os.path.join(str(zmlib.plugin_root()), "scripts"))
    if os.path.dirname(p) == sdir:
        return os.path.basename(p)
    return None


def _opt_value(args, name):
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
        if a.startswith(name + "="):
            return a.split("=", 1)[1]
    return None


def gated(cls, env, inp, cfg, what):
    endpoint = zmlib.active_endpoint_key(cfg)
    sess = inp.get("session_id")
    a = zmlib.find_approval(cls, env=env, endpoint=endpoint, session_id=sess, cfg=cfg)
    if a:
        return Verdict("allow", f"approval_{cls}", f"{what}: approval {a['id']} ({cls}) valid until {a['expires']}",
                       {"approval": a["id"]})
    pend = zmlib.create_pending(cls, endpoint=endpoint, env=env, session_id=sess, cfg=cfg, dedupe=True,
                                summary=f"{what} for {endpoint}" + (f" env {env}" if env else ""))
    return Verdict("deny", f"needs_{cls}",
                   f"needs approval {cls}: pending approval {pend['id']} created (or run `ledger.py "
                   f"request-approval {cls}`); ask the user to type `approve {pend['id']}`, then rerun")


def _grep_targets(prog, args):
    """(paths, include_filters, recursive) for grep/rg."""
    with_arg = {"grep": {"-e", "-f", "-m", "-A", "-B", "-C", "-d", "-D", "--include", "--exclude",
                         "--exclude-dir", "--label", "--max-count", "--regexp", "--file", "--context"},
                "rg": {"-e", "-f", "-g", "-t", "-T", "-m", "-A", "-B", "-C", "-M", "-j", "-E", "-d", "-r",
                       "--glob", "--iglob", "--type", "--type-not", "--max-count", "--max-columns",
                       "--threads", "--encoding", "--max-depth", "--sort", "--sortr", "--replace",
                       "--regexp", "--file", "--context", "--type-add"}}[prog]
    paths, filters, have_pattern_flag, recursive = [], [], False, prog == "rg"
    i = 0
    pos = []
    while i < len(args):
        a = args[i]
        if a == "--":
            pos.extend(args[i + 1:])
            break
        if a.startswith("--") and "=" in a:
            k, v = a.split("=", 1)
            if k in ("--include", "--glob", "--iglob"):
                filters.append(v)
            elif k in ("--type",):
                filters.append("type:" + v)
            elif k in ("--regexp", "--file"):
                have_pattern_flag = True
            i += 1
            continue
        if a in with_arg:
            v = args[i + 1] if i + 1 < len(args) else ""
            if a in ("--include", "-g", "--glob", "--iglob"):
                filters.append(v)
            elif a in ("-t", "--type"):
                filters.append("type:" + v)
            elif a in ("-e", "-f", "--regexp", "--file"):
                have_pattern_flag = True
            i += 2
            continue
        if a.startswith("-") and len(a) > 1:
            if prog == "grep" and (a in ("--recursive", "--dereference-recursive") or
                                   (not a.startswith("--") and re.search(r"[rR]", a))):
                recursive = True
            if prog == "rg" and a == "--files":
                filters.append("files-only")
            i += 1
            continue
        pos.append(a)
        i += 1
    paths = pos if have_pattern_flag else pos[1:]
    return paths, filters, recursive


def filters_safe(filters):
    if not filters:
        return False
    if "files-only" in filters:
        return True
    for f in filters:
        if f.startswith("type:"):
            if f[5:].lower() in UNSAFE_RG_TYPES:
                return False
        elif filter_may_match_secret(f):
            return False
    return True


def recursive_search_rule(paths, filters, cwd):
    if filters_safe(filters):
        return None
    for p in (paths or ["."]):
        for ap in _expand(p, cwd):
            if os.path.isdir(ap) and dir_covers_secret(ap):
                return p
    return None


def classify_git(args, cwd):
    i = 0
    while i < len(args) and args[i].startswith("-"):
        a = args[i]
        if a == "-C" and i + 1 < len(args):
            i += 2
            continue
        if a in ("--no-pager", "-P", "--no-optional-locks"):
            i += 1
            continue
        if a == "-c" or a.startswith("--exec-path") or a.startswith("--git-dir") or a.startswith("--work-tree"):
            return Verdict("deny", "git_global_option", f"git {a} is not allowed (can run arbitrary commands)")
        return Verdict("ask", "git_other", f"git option {a} is not on the allowlist")
    if i >= len(args):
        return Verdict("ask", "git_other", "bare git")
    sub, rest = args[i], args[i + 1:]
    if sub in GIT_DENY:
        return Verdict("deny", "git_write", f"git {sub} denied: git writes go through git_safe.sh")
    if sub == "branch":
        if rest == ["--show-current"]:
            return Verdict("allow", "git_read", "git branch --show-current")
        bad = {"-D", "-d", "--delete", "-m", "-M", "--move", "-c", "-C", "--copy", "-f", "--force", "-u",
               "--set-upstream-to", "--unset-upstream", "--edit-description"}
        if any(a in bad or a.startswith("--set-upstream-to") for a in rest):
            return Verdict("deny", "git_write", "git branch changes denied: git writes go through git_safe.sh")
        if [a for a in rest if not a.startswith("-")] and not any(
                a in ("--list", "-l", "--contains", "--merged", "--no-merged", "--points-at") for a in rest):
            return Verdict("deny", "git_write", "creating branches denied: use git_safe.sh")
        return Verdict("ask", "git_other", "git branch listing")
    if sub not in GIT_ALLOW:
        return Verdict("ask", "git_other", f"git {sub} is not on the allowlist")
    for a in rest:
        if a.startswith("--output") or a.startswith("--upload-pack") or a.startswith("--open-files-in-pager") \
                or a == "-O" or a.startswith("-O") and sub == "grep" or a.startswith("--ext-diff"):
            return Verdict("deny", "git_option", f"git {sub} {a.split('=')[0]} denied (writes files or runs commands)")
    if sub == "fetch" and any("://" in a or a.startswith("ext::") or "@" in a for a in rest):
        return Verdict("deny", "git_fetch_url", "git fetch only from configured remotes")
    if sub == "grep" or _git_prints_patch(sub, rest):
        # Content output (grep matches, commit/working-tree patches) can include old or current
        # application*.yml lines, i.e. the trusted app key. Require a pathspec that excludes them.
        what = "git grep" if sub == "grep" else f"git {sub} with patch output"
        if "--" not in rest:
            return Verdict("deny", "git_content_scope",
                           f"{what} needs a pathspec after `--` that excludes application*.yml/secret files "
                           "(e.g. `-- backend/services/x/src/main/java` or `-- '*.java'`), or use --stat/--name-only")
        specs = rest[rest.index("--") + 1:]
        for s in specs or ["."]:
            if any(ch in s for ch in "*?["):
                if filter_may_match_secret(s):
                    return Verdict("deny", "git_content_scope", f"pathspec {s} may match secret/config files")
            elif dir_covers_secret(abs_in_cwd(s, cwd)):
                return Verdict("deny", "git_content_scope",
                               f"pathspec {s} covers application*.yml or secret files; narrow it or use '*.java'")
    return Verdict("allow", "git_read", f"git {sub} (read-only)")


_GIT_SUMMARY_FLAGS = {"--stat", "--name-only", "--name-status", "--numstat", "--shortstat", "--summary",
                      "--no-patch", "-s", "--quiet", "--exit-code", "--oneline", "--dirstat"}
_GIT_PATCH_FLAGS = {"-p", "-u", "--patch", "--patch-with-stat", "--patch-with-raw", "--cc", "-c",
                    "--full-diff", "-m", "--first-parent-patch"}


def _git_prints_patch(sub, rest):
    """True when `git show|log|diff` would print file contents/patches (not just names/stats)."""
    opts = [a for a in rest if a != "--"]
    if sub in ("show", "diff"):
        if any(a.split("=")[0] in _GIT_SUMMARY_FLAGS or a.startswith("--stat") or a.startswith("--dirstat")
               for a in opts):
            return False
        # `git show <rev>:<path>` prints one blob; its path is checked by the generic path rule.
        if sub == "show" and any(":" in a and not a.startswith("-") for a in opts):
            return False
        return True
    if sub == "log":
        return any(a in _GIT_PATCH_FLAGS or re.match(r"^-U\d*$", a) or a.startswith("--unified")
                   for a in opts)
    return False


def classify_bash(raw, inp, cfg):
    """Return a Verdict for one Bash command (SPEC 4.4)."""
    cwd = inp.get("cwd") or os.getcwd()
    if metachar_violation(raw):
        return Verdict("deny", "metachar", META_REASON)
    cmd = _subst_plugin_root(raw)
    if re.search(r"\$[{A-Za-z0-9_]", cmd):
        return Verdict("deny", "expansion", "shell variable expansion denied; " + META_REASON)
    try:
        argv = shlex.split(cmd, posix=True)
    except ValueError:
        return Verdict("deny", "unparseable", "command could not be parsed; " + META_REASON)
    if not argv:
        return Verdict("ask", "empty", "empty command")
    if "=" in argv[0] and not argv[0].startswith(("/", ".")):
        return Verdict("deny", "env_prefix", "environment assignment prefixes are denied")
    if any(os.path.basename(a) == "approve.py" for a in argv):
        return Verdict("deny", "approve_py", "approve.py is user-only: the user runs it in their own terminal "
                                             "or types `approve <id>` in chat")
    prog = os.path.basename(argv[0])
    args = argv[1:]

    # plugin scripts (exact resolved path match)
    if PY_RE.match(prog):
        if len(argv) >= 3 and argv[1] == "-I":
            name = _resolve_script(argv[2], cwd)
            sargs = argv[3:]
            if name in LOCAL_SCRIPTS:
                return Verdict("allow", "plugin_script", f"plugin script {name}")
            if name in GATED_SCRIPTS:
                env = _opt_value(sargs, "--env")
                if not env:
                    return Verdict("deny", "missing_env", f"{name} needs --env <env>")
                return gated(GATED_SCRIPTS[name], env, inp, cfg, name)
            if name == MUTATION_SCRIPT:
                env = _opt_value(sargs, "--env")
                if not env:
                    return Verdict("deny", "missing_env", f"{name} needs --env <env>")
                if "--execute" not in sargs:
                    return Verdict("allow", "plugin_script", f"{name} --plan (no network, creates an approval request)")
                if inp.get("agent_type") or inp.get("agent_id"):
                    return Verdict("deny", "mutation_subagent", "a live mutation runs only from the main session, "
                                                                "never from a subagent (parity-runner stays read-only)")
                # the script re-checks the exact action hash; the guard requires a granted write_test first
                # and never creates a hashless request (the --plan step creates the exact one)
                a = zmlib.find_approval("write_test", env=env, endpoint=zmlib.active_endpoint_key(cfg),
                                        session_id=inp.get("session_id"), cfg=cfg)
                if not a:
                    return Verdict("deny", "needs_write_test",
                                   f"{name} --execute needs a granted write_test for this exact plan: run it with "
                                   "--plan, show the user the plan, and wait for `approve <id>`")
                return Verdict("allow", "approval_write_test",
                               f"{name} --execute: approval {a['id']} (write_test); the script verifies the exact plan",
                               {"approval": a["id"]})
            if name == "run_service.py":
                sub = sargs[0] if sargs else ""
                if sub == "plan":
                    return Verdict("allow", "plugin_script", "inspect the local packaged service and request approval")
                if sub == "start" and not (inp.get("agent_type") or inp.get("agent_id")):
                    approved = zmlib.find_approval("local_service", env="dev", session_id=inp.get("session_id"), cfg=cfg)
                    if approved:
                        return Verdict("allow", "approval_local_service", "service launcher verifies the approved JAR and port")
                return Verdict("deny", "local_service", "plan the service launch, get approval, then start from the main session")
            if name == PARITY_SCRIPT:
                sub = sargs[0] if sargs else ""
                if sub in ("plan", "compare"):
                    return Verdict("allow", "plugin_script", f"{name} {sub} (no network, no database)")
                if sub in ("preflight", "verify-reset", "recovery-check"):
                    return gated("db_read", _opt_value(sargs, "--db-env") or "dev", inp, cfg, f"{name} {sub}")
                if sub != "capture":
                    return Verdict("deny", "parity_usage", f"{name} subcommands: plan | preflight | recovery-check | capture | compare | verify-reset")
                if inp.get("agent_type") or inp.get("agent_id"):
                    return Verdict("deny", "parity_subagent", "a write endpoint call runs only from the main session, "
                                                              "never from a subagent (parity-runner stays read-only)")
                target = _opt_value(sargs, "--target")
                if not target:
                    return Verdict("deny", "missing_target", f"{name} capture needs --target <name>")
                # the script re-checks the exact action hash; never create a hashless request here
                a = zmlib.find_approval("endpoint_write", env=target, endpoint=zmlib.active_endpoint_key(cfg),
                                        session_id=inp.get("session_id"), cfg=cfg)
                if not a:
                    return Verdict("deny", "needs_endpoint_write",
                                   f"{name} capture needs a granted endpoint_write for this exact plan: run `{name} "
                                   "plan`, show the user the plan, and wait for `approve <id>`")
                return Verdict("allow", "approval_endpoint_write",
                               f"{name} capture: approval {a['id']} (endpoint_write); the script verifies the exact plan",
                               {"approval": a["id"]})
        return Verdict("deny", "interpreter",
                       "python only as `python3 -I <plugin>/scripts/<script>.py ...` for plugin scripts")
    sh_name = None
    if prog in ("bash", "sh") and len(argv) >= 2:
        sh_name = _resolve_script(argv[1], cwd)
        sargs = argv[2:]
    elif "/" in argv[0]:
        sh_name = _resolve_script(argv[0], cwd)
        sargs = argv[1:]
    if sh_name == "run_tests.sh":
        if "--online" in sargs:
            return gated("net_build", None, inp, cfg, "run_tests.sh --online")
        return Verdict("allow", "plugin_script", "run_tests.sh (offline)")
    if sh_name == "git_safe.sh":
        sub = sargs[0] if sargs else ""
        if sub in ("commit", "status", "branch-check", "pr-base-check"):
            return Verdict("allow", "plugin_script", f"git_safe.sh {sub}")
        if sub == "push":
            return gated("push", None, inp, cfg, "git_safe.sh push")
        return Verdict("deny", "git_safe_usage", "git_safe.sh subcommands: commit|status|branch-check|pr-base-check|push")

    if prog in DENY_PROGS or prog in ("mvnw",):
        return Verdict("deny", f"deny_{prog}", f"{prog} denied: {DENY_PROGS.get(prog, 'denied')}")
    if any(tok in a for a in argv for tok in DENY_ARG_TOKENS):
        return Verdict("deny", "app_run", "running the application is denied; use run_tests.sh")
    if prog == "java" and "-jar" in args:
        return Verdict("deny", "java_jar", "java -jar denied")

    rule, cand = check_path_args(args, cwd, for_write=prog not in READ_CMDS and prog != "git")
    if rule:
        hint = "use config_get.py (redacts secrets)" if rule in ("application_config", "secret_path") \
            else "use ledger.py"
        return Verdict("deny", rule, f"path {cand} is protected ({rule}); {hint}")

    if prog == "git":
        return classify_git(args, cwd)
    if prog == "find":
        bad = [a for a in args if a in ("-exec", "-execdir", "-delete", "-ok", "-okdir", "-fls")
               or a.startswith("-fprint")]
        if bad:
            return Verdict("deny", "find_action", f"find {bad[0]} denied (runs commands or writes)")
        return Verdict("allow", "read_cmd", "find (names only)")
    if prog in ("grep", "rg"):
        paths, filters, recursive = _grep_targets(prog, args)
        if recursive:
            hit = recursive_search_rule(paths, filters, cwd)
            if hit:
                return Verdict("deny", "recursive_secret",
                               f"recursive search over {hit} covers application*.yml or secret files; add "
                               f"--include='*.java' / -g '*.java' / -t java or narrow the path")
        return Verdict("allow", "read_cmd", f"{prog} (read-only)")
    if prog in READ_CMDS:
        return Verdict("allow", "read_cmd", f"{prog} (read-only)")
    return Verdict("ask", "unlisted", f"{prog} is not on the zarthi-migration allowlist")
