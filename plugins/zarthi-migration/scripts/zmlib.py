"""Shared helpers for zarthi-migration scripts and hooks (stdlib only).

Public interface (SPEC section 9; Builder 2 codes against these names):
  load_config() -> dict                    raises ConfigMissing (a SystemExit, code 2) if absent
  ledger_root() -> Path                    endpoint_dir(service, slug) -> Path
  active_endpoint() -> (service, slug)|None
  read_manifest(service, slug) -> dict     raises FileNotFoundError
  append_event(**fields)
  require_approval(cls, env=None, action_hash=None, consume=False) -> dict   raises ApprovalMissing
  read_secret(service, prop) -> str        raises SecretUnavailable
  classify_path(rel_path, manifest=None) -> (tier, rule)
  slugify(endpoint) -> str                 repo_rel(path) -> str (raises ValueError if outside app_repo)
  EXIT_OK EXIT_FINDINGS EXIT_USAGE EXIT_ENV EXIT_NET_BUILD EXIT_APPROVAL

classify_path tiers: "deny" | "ask" | "allow" | "method_check" | "controller_check" | "outside".
For "ask" the rule is the approval class (contract_edit, shared_client_edit, infra_edit,
db_object_edit) or shared_document / outside_manifest / no_active_endpoint.
"method_check" -> use method_diff(before, after, allowed_methods, allow_new_methods);
"controller_check" -> use controller_diff(before, after).

The hooks import this module (hooks/lib/guardlib.py inserts this directory into sys.path), so
the formats in SPEC sections 2-4 have exactly one implementation.
"""
import datetime as _dt
import difflib
import hashlib
import json
import os
import re
import secrets as _secrets
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_USAGE = 2
EXIT_ENV = 75
EXIT_NET_BUILD = 76
EXIT_APPROVAL = 77
EXIT_BLOCKED = 78   # a safety precondition is not met (live mutation tests)

APPROVAL_CLASSES = ("scope", "db_read", "net_read", "net_build", "contract_edit", "infra_edit",
                    "shared_client_edit", "db_object_edit", "push", "write_test", "endpoint_write", "local_service")
REUSABLE_CLASSES = ("db_read", "net_read", "net_build")   # until expiry; all others single use

DEFAULTS = {
    "base_ref": "origin/production-baseline",
    "scan_refs": [],
    "task_branch_globs": [],
    "branch_pattern": r"^modernization/task-[0-9]+/.+--[a-z0-9-]+$",
    "in_scope_services": [],
    "excluded_services": [],
    "services": {},
    "envs": {},
    "dev_user_uuid": "",
    "attribution_patterns": ["Co-Authored-By", "Generated with", "Claude", "Anthropic",
                             "noreply@anthropic.com"],
    "approval_ttl_minutes": 240,
    "sample_size": 300,
}


class ConfigMissing(SystemExit):
    """Raised by load_config() when config.json is absent or invalid. Exits with EXIT_USAGE."""

    def __init__(self, message):
        super().__init__(EXIT_USAGE)
        self.message = message

    def __str__(self):
        return self.message


class ApprovalMissing(Exception):
    pass


class SecretUnavailable(Exception):
    pass


class EditApplyError(Exception):
    pass


class JavaParseError(Exception):
    pass


# ----------------------------------------------------------------------------- paths & config

def now_utc():
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0)


def iso(ts=None):
    return (ts or now_utc()).isoformat()


def parse_iso(s):
    try:
        t = _dt.datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=_dt.timezone.utc)
    return t


def home_state_dir() -> Path:
    return Path(os.path.expanduser("~")) / ".zarthi-migration"


def data_dir() -> Path:
    """${CLAUDE_PLUGIN_DATA}; else the pointer written by session_start; else ~/.zarthi-migration."""
    env = os.environ.get("CLAUDE_PLUGIN_DATA")
    if env:
        return Path(env)
    pointer = home_state_dir() / "data-dir.txt"
    try:
        p = Path(pointer.read_text().strip())
        if p.is_absolute() and p.is_dir():
            return p
    except OSError:
        pass
    return home_state_dir()


def plugin_root() -> Path:
    env = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if env:
        return Path(env)
    return Path(__file__).resolve().parent.parent


def config_path() -> Path:
    env = os.environ.get("ZMIG_CONFIG")
    return Path(env) if env else data_dir() / "config.json"


def load_config(required=True) -> dict:
    """Return config with defaults applied. Missing/invalid: raise ConfigMissing, or {} if not required."""
    p = config_path()
    try:
        raw = json.loads(p.read_text())
        if not isinstance(raw, dict) or not raw.get("app_repo"):
            raise ValueError("config must be an object with app_repo")
    except (OSError, ValueError) as e:
        if not required:
            return {}
        msg = (f"zarthi-migration: config not usable at {p} ({e.__class__.__name__}); copy "
               f"config.example.json there and set app_repo")
        print(msg, file=sys.stderr)
        raise ConfigMissing(msg)
    cfg = dict(DEFAULTS)
    cfg.update(raw)
    return cfg


def app_repo(cfg=None) -> Path:
    cfg = cfg if cfg is not None else load_config()
    return Path(os.path.realpath(os.path.expanduser(cfg["app_repo"])))


def repo_key(repo_path) -> str:
    p = os.path.realpath(os.path.expanduser(str(repo_path)))
    return os.path.basename(p.rstrip("/")) + "-" + hashlib.sha256(p.encode()).hexdigest()[:8]


def ledger_root(cfg=None) -> Path:
    cfg = cfg if cfg is not None else load_config()
    return data_dir() / "ledger" / repo_key(cfg["app_repo"])


def slugify(endpoint) -> str:
    return re.sub(r"[^a-z0-9]+", "-", str(endpoint).lower()).strip("-")


def endpoint_dir(service, slug, cfg=None) -> Path:
    return ledger_root(cfg) / "endpoints" / service / slugify(slug)


def is_within(path, root) -> bool:
    try:
        p = os.path.realpath(str(path))
        r = os.path.realpath(str(root))
    except (TypeError, ValueError):
        return False
    return p == r or p.startswith(r.rstrip(os.sep) + os.sep)


def repo_rel(path, cfg=None) -> str:
    """Repo-relative POSIX path. Relative input is taken relative to app_repo."""
    root = str(app_repo(cfg))
    p = str(path)
    if not os.path.isabs(p):
        p = os.path.join(root, p)
    real = os.path.realpath(p)
    if not is_within(real, root):
        raise ValueError(f"outside app_repo: {path}")
    rel = os.path.relpath(real, root)
    return "" if rel == "." else rel.replace(os.sep, "/")


def write_json_atomic(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=False) + "\n")
    os.replace(tmp, path)


def read_json(path, default=None):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return default


def active_endpoint(cfg=None):
    try:
        cfg = cfg if cfg is not None else load_config(required=False)
        if not cfg:
            return None
        data = read_json(ledger_root(cfg) / "active.json")
    except Exception:
        return None
    if not isinstance(data, dict) or not data.get("service") or not data.get("endpoint"):
        return None
    return data["service"], slugify(data["endpoint"])


def active_endpoint_key(cfg=None) -> str:
    a = active_endpoint(cfg)
    return f"{a[0]}/{a[1]}" if a else "none"


def read_manifest(service, slug, cfg=None) -> dict:
    p = endpoint_dir(service, slug, cfg) / "manifest.json"
    data = read_json(p)
    if not isinstance(data, dict):
        raise FileNotFoundError(str(p))
    return data


def write_manifest(service, slug, manifest, cfg=None):
    write_json_atomic(endpoint_dir(service, slug, cfg) / "manifest.json", manifest)


def active_manifest(cfg=None):
    a = active_endpoint(cfg)
    if not a:
        return None
    try:
        return read_manifest(a[0], a[1], cfg)
    except FileNotFoundError:
        return None


# ----------------------------------------------------------------------------- events

EVENT_FIELDS = ("ts", "session_id", "agent_type", "actor", "event", "tool", "decision", "rule",
                "path", "cmd_sha256", "endpoint", "detail")
_JWT_RE = re.compile(r"eyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]*")
_KV_SECRET_RE = re.compile(r"(?i)\b([\w.-]*(?:password|passwd|secret|token|credential|api[_-]?key|app[_-]?key)[\w.-]*)\s*[=:]\s*\S+")


def scrub(text):
    if text is None:
        return None
    s = str(text)
    s = _JWT_RE.sub("<redacted>", s)
    s = _KV_SECRET_RE.sub(lambda m: m.group(1) + "=<redacted>", s)
    return s[:500]


def cmd_digest(command):
    """(sha256, program) for a shell command; the raw command is never stored."""
    cmd = command or ""
    first = cmd.strip().split(None, 1)[0] if cmd.strip() else ""
    return hashlib.sha256(cmd.encode()).hexdigest(), os.path.basename(first)[:40]


def append_event(**fields):
    """Append one event line. Unknown keys are folded into detail. `cmd` is hashed, never stored."""
    try:
        cfg = fields.pop("cfg", None) or load_config(required=False)
        if not cfg:
            return
        ev = {k: None for k in EVENT_FIELDS}
        cmd = fields.pop("cmd", None)
        extra = {}
        for k, v in fields.items():
            if k in ev:
                ev[k] = v
            else:
                extra[k] = v
        if cmd is not None:
            ev["cmd_sha256"], prog = cmd_digest(cmd)
            extra["prog"] = prog
        if extra:
            base = ev["detail"]
            ev["detail"] = ((str(base) + " ") if base else "") + " ".join(f"{k}={v}" for k, v in extra.items())
        ev["ts"] = ev["ts"] or iso()
        ev["actor"] = ev["actor"] or "script"
        ev["decision"] = ev["decision"] or "n/a"
        ev["session_id"] = ev["session_id"] or os.environ.get("ZMIG_SESSION_ID") or None
        if ev["endpoint"] is None:
            ev["endpoint"] = active_endpoint_key(cfg)
        ev["detail"] = scrub(ev["detail"])
        root = ledger_root(cfg)
        root.mkdir(parents=True, exist_ok=True)
        with open(root / "events.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(ev, sort_keys=False) + "\n")
    except Exception:
        pass


# ----------------------------------------------------------------------------- approvals

def approvals_dir(cfg=None) -> Path:
    return ledger_root(cfg) / "approvals"


def edit_action_hash(file_path, tool_name, tool_input) -> str:
    """sha256 binding one exact edit (SPEC section 3; Write/MultiEdit also bind the path)."""
    fp = os.path.realpath(str(file_path))
    ti = tool_input or {}
    if tool_name == "Write":
        payload = fp + "\0" + str(ti.get("content", ""))
    elif tool_name == "MultiEdit":
        payload = fp + "\0" + json.dumps(ti.get("edits", []), sort_keys=True)
    elif tool_name == "NotebookEdit":
        payload = fp + "\0" + str(ti.get("new_source", ""))
    else:
        payload = fp + "\0" + str(ti.get("old_string", "")) + "\0" + str(ti.get("new_string", ""))
    return hashlib.sha256(payload.encode()).hexdigest()


def create_pending(cls, endpoint=None, env=None, session_id=None, action_hash=None, summary="",
                   extra=None, cfg=None, dedupe=False) -> dict:
    if cls not in APPROVAL_CLASSES:
        raise ValueError(f"unknown approval class {cls}")
    cfg = cfg if cfg is not None else load_config()
    endpoint = endpoint or active_endpoint_key(cfg)
    pend = approvals_dir(cfg) / "pending"
    pend.mkdir(parents=True, exist_ok=True)
    if dedupe:
        for p in sorted(pend.glob("*.json")):
            d = read_json(p, {})
            if (d.get("class") == cls and d.get("endpoint") == endpoint and d.get("env") == env
                    and d.get("action_hash") == action_hash
                    and d.get("session_id") in (session_id or "any", "any")):
                return d
    while True:
        aid = _secrets.token_hex(4)
        if not any((approvals_dir(cfg) / s / f"{aid}.json").exists()
                   for s in ("pending", "granted", "used", "denied", "revoked")):
            break
    data = {"id": aid, "class": cls, "endpoint": endpoint, "env": env,
            "session_id": session_id or "any", "action_hash": action_hash,
            "summary": (summary or f"{cls} for {endpoint}")[:140], "created": iso()}
    if extra:
        data.update(extra)
    write_json_atomic(pend / f"{aid}.json", data)
    return data


def grant_approval(aid, granted_by, session_id=None, cfg=None) -> dict:
    """Move pending -> granted. Only approve_prompt.py (user prompt) and approve.py (terminal) call this."""
    cfg = cfg if cfg is not None else load_config()
    src = approvals_dir(cfg) / "pending" / f"{aid}.json"
    data = read_json(src)
    if not isinstance(data, dict):
        raise ApprovalMissing(f"no pending approval {aid}")
    ttl = int(cfg.get("approval_ttl_minutes") or 240)
    t = now_utc()
    if data.get("session_id") in (None, "any") and session_id and data.get("class") in REUSABLE_CLASSES:
        data["session_id"] = session_id
    data.update({"granted": iso(t), "expires": iso(t + _dt.timedelta(minutes=ttl)),
                 "uses_left": None if data.get("class") in REUSABLE_CLASSES else 1,
                 "granted_by": granted_by})
    write_json_atomic(approvals_dir(cfg) / "granted" / f"{aid}.json", data)
    src.unlink()
    return data


def move_approval(aid, from_state, to_state, cfg=None, note=None) -> dict:
    cfg = cfg if cfg is not None else load_config()
    src = approvals_dir(cfg) / from_state / f"{aid}.json"
    data = read_json(src)
    if not isinstance(data, dict):
        raise ApprovalMissing(f"no {from_state} approval {aid}")
    data[to_state] = iso()
    if note:
        data["note"] = note
    write_json_atomic(approvals_dir(cfg) / to_state / f"{aid}.json", data)
    src.unlink()
    return data


def list_approvals(state, cfg=None):
    d = approvals_dir(cfg) / state
    out = []
    for p in sorted(d.glob("*.json")) if d.is_dir() else []:
        data = read_json(p)
        if isinstance(data, dict):
            out.append(data)
    return out


def approval_valid(a, now=None) -> bool:
    exp = parse_iso(a.get("expires"))
    if exp is None or exp <= (now or now_utc()):
        return False
    ul = a.get("uses_left")
    return ul is None or (isinstance(ul, int) and ul > 0)


def find_approval(cls, env=None, action_hash=None, endpoint=None, session_id=None,
                  approval_id=None, cfg=None):
    cfg = cfg if cfg is not None else load_config()
    endpoint = endpoint or active_endpoint_key(cfg)
    for a in list_approvals("granted", cfg):
        if approval_id and a.get("id") != approval_id:
            continue
        if a.get("class") != cls or a.get("endpoint") != endpoint:
            continue
        if (a.get("env") or None) != (env or None):
            continue
        if action_hash is not None and a.get("action_hash") != action_hash:
            continue
        if session_id and a.get("session_id") not in (None, "any", session_id):
            continue
        if approval_valid(a):
            return a
    return None


def consume_approval(a, cfg=None):
    cfg = cfg if cfg is not None else load_config()
    gp = approvals_dir(cfg) / "granted" / f"{a['id']}.json"
    ul = a.get("uses_left")
    if ul is None:
        return a
    if ul <= 1:
        used = approvals_dir(cfg) / "used"
        used.mkdir(parents=True, exist_ok=True)
        try:
            os.replace(gp, used / gp.name)   # atomic: a second consumer fails below
        except FileNotFoundError:
            raise ApprovalMissing(f"approval {a['id']} already used")
        data = read_json(used / gp.name, a)
        data["uses_left"] = 0
        data["used"] = iso()
        write_json_atomic(used / gp.name, data)
        return data
    a = dict(a, uses_left=ul - 1)
    write_json_atomic(gp, a)
    return a


def require_approval(cls, env=None, action_hash=None, consume=False, *, endpoint=None,
                     session_id=None, approval_id=None, cfg=None) -> dict:
    """Return a granted, unexpired approval matching class/endpoint/env(/hash/session) or raise."""
    cfg = cfg if cfg is not None else load_config()
    session_id = session_id or os.environ.get("ZMIG_SESSION_ID") or None
    a = find_approval(cls, env=env, action_hash=action_hash, endpoint=endpoint,
                      session_id=session_id, approval_id=approval_id, cfg=cfg)
    if not a:
        ep = endpoint or active_endpoint_key(cfg)
        raise ApprovalMissing(f"needs approval {cls} (endpoint {ep}, env {env or '-'}): run "
                              f"ledger.py request-approval {cls}"
                              + (f" --env {env}" if env else "") + ", then the user types `approve <id>`")
    if consume:
        a = consume_approval(a, cfg)
    return a


# ----------------------------------------------------------------------------- minimal YAML

def _yaml_scalar(v):
    v = v.strip()
    if v.startswith(("'", '"')):
        q = v[0]
        end = v.find(q, 1)
        v = v[1:end] if end > 0 else v[1:]
        quoted = True
    else:
        v = re.split(r"\s+#", v, maxsplit=1)[0].strip()
        quoted = False
    m = re.fullmatch(r"\$\{([^}:]+)(?::([^}]*))?\}", v)
    if m:
        return m.group(2) if m.group(2) is not None else None
    if not quoted and v in ("~", "null"):
        return None
    return v


def parse_yaml(text):
    """Nested mappings by indentation + scalars; first document only; lists/anchors -> None."""
    root = {}
    stack = [(-1, root, None, None)]          # (indent, mapping, parent mapping, key in parent)
    for line in text.splitlines():
        if line.strip() == "---":
            if root:
                break
            continue
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        body = line.strip()
        while len(stack) > 1 and stack[-1][0] >= indent:
            stack.pop()
        if body.startswith("- ") or body == "-":
            _, mapping, parent, key = stack[-1]
            if parent is not None and isinstance(parent.get(key), dict) and not parent[key]:
                parent[key] = None          # list value: unsupported
            continue
        m = re.match(r"^(\"[^\"]+\"|'[^']+'|[^:#]+?):(?:\s+(.*))?$", body)
        if not m:
            continue
        key = m.group(1).strip().strip("'\"")
        val = m.group(2)
        mapping = stack[-1][1]
        if not isinstance(mapping, dict):
            continue
        if val is None or val.strip() == "" or val.strip().startswith("#"):
            child = {}
            mapping[key] = child
            stack.append((indent, child, mapping, key))
        elif val.strip()[:1] in ("&", "*", "[", "{", "|", ">"):
            mapping[key] = None
        else:
            mapping[key] = _yaml_scalar(val)
    return root


def yaml_get(data, dotted):
    """Resolve a dotted key; supports Spring-style flattened keys like 'objectives.app.id'."""
    if not dotted:
        return data
    if not isinstance(data, dict):
        return None
    if dotted in data:
        return data[dotted]
    parts = dotted.split(".")
    for i in range(len(parts), 0, -1):
        head = ".".join(parts[:i])
        if head in data:
            rest = ".".join(parts[i:])
            v = yaml_get(data[head], rest) if rest else data[head]
            if v is not None:
                return v
    return None


def service_yaml_path(service, cfg=None) -> Path:
    return app_repo(cfg) / "backend" / "services" / service / "src" / "main" / "resources" / "application.yaml"


SECRET_KEY_RE = re.compile(r"(?i)(id|key|secret|password|token|pass|credential)")
JWT_FULL_RE = re.compile(r"^eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*$")
HEX_RE = re.compile(r"^[0-9a-fA-F]{24,}$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")


def looks_secret(key_path, value) -> bool:
    if value is None or isinstance(value, (bool, int, float)):
        return False
    s = str(value)
    if SECRET_KEY_RE.search(key_path or "") and len(s) >= 8:
        return True
    return bool(JWT_FULL_RE.match(s) or HEX_RE.match(s) or UUID_RE.match(s))


def redact_tree(value, key_path=""):
    if isinstance(value, dict):
        return {k: redact_tree(v, f"{key_path}.{k}" if key_path else k) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_tree(v, key_path) for v in value]
    return "<redacted>" if looks_secret(key_path, value) else value


def read_secret(service, prop, cfg=None) -> str:
    """Raw value of a service application.yaml property. For scripts only: never print or log it."""
    p = service_yaml_path(service, cfg)
    try:
        data = parse_yaml(p.read_text())
    except OSError as e:
        raise SecretUnavailable(f"cannot read application.yaml for {service}: {e.__class__.__name__}")
    v = yaml_get(data, prop)
    if not isinstance(v, str) or not v:
        raise SecretUnavailable(f"property {prop} not found for {service}")
    return v


# ----------------------------------------------------------------------------- path tiers

def glob_to_regex(pat) -> str:
    i, out = 0, []
    while i < len(pat):
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("/**", i) and i + 3 == len(pat):
            out.append("(?:/.*)?")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    return "".join(out)


_GLOB_CACHE = {}


def glob_match(path, pat) -> bool:
    rx = _GLOB_CACHE.get(pat)
    if rx is None:
        rx = _GLOB_CACHE[pat] = re.compile(glob_to_regex(pat))
    return rx.fullmatch(path) is not None


SECRET_GLOBS = ["**/.pgpass", "**/.env*", "**/*secret*", "**/*secret*/**", "**/*.pem", "**/id_*",
                # credential stores that hold tokens or passwords
                "**/.git/config", "**/.git-credentials", "**/.netrc", "**/.m2/settings.xml",
                "**/.config/gh/hosts.yml", "**/.aws/credentials", "**/.npmrc", "**/.docker/config.json"]
CONFIG_SECRET_GLOBS = ["**/application*.yml", "**/application*.yaml", "**/application*.properties"]
TIERS = [
    ("contract_edit", ["backend/shared/**/dto/api/**", "backend/shared/**/dto/model/**",
                       "backend/shared/**/*-apis.yml", "backend/shared/**/*-apis.yaml"]),
    ("shared_client_edit", ["**/GenericWebClientService.java", "**/UserContextWebClientFilter.java",
                            "**/WebClientConfig.java", "backend/shared/postgraphile-client-common/**",
                            "backend/shared/spring-services-core/**"]),
    ("infra_edit", ["postgraphile-v5/**", "**/pom.xml", "**/application*.yml", "**/application*.yaml",
                    "**/application*.properties", "**/Jenkinsfile*", "**/Dockerfile*", ".github/**",
                    "**/docker-compose*", "**/k8s/**", "**/helm/**"]),
    ("db_object_edit", ["**/*.sql", "**/db/migration/**", "**/functions/**", "**/policies/**"]),
]


def protected_roots():
    """Directories the model must never write: plugin data (ledger, config), ~/.zarthi-migration, plugin root."""
    return [str(data_dir()), str(home_state_dir()), str(plugin_root())]


def is_secret_path(path, include_config=False) -> bool:
    p = str(path).replace(os.sep, "/")
    globs = SECRET_GLOBS + (CONFIG_SECRET_GLOBS if include_config else [])
    return any(glob_match(p, g) for g in globs)


def drafts_dir() -> Path:
    """${CLAUDE_PLUGIN_DATA}/drafts: skill drafts (sheets, reports, patches); writable, unlike the ledger."""
    return data_dir() / "drafts"


def in_drafts(path) -> bool:
    real = os.path.realpath(os.path.expanduser(str(path)))
    d = os.path.realpath(str(drafts_dir()))
    return real != d and is_within(real, d)


def tier1_rule(abs_path):
    real = os.path.realpath(os.path.expanduser(str(abs_path)))
    if is_secret_path(real) or is_secret_path(str(abs_path)):
        return "secret_path"
    if in_drafts(real):
        return None
    for root, rule in zip(protected_roots(), ("ledger_dir", "ledger_dir", "plugin_root")):
        if is_within(real, root):
            return rule
    if glob_match(real.replace(os.sep, "/"), "**/.claude/settings*"):
        return "claude_settings"
    return None


def service_of(rel) -> str:
    m = re.match(r"backend/services/([^/]+)/", rel or "")
    return m.group(1) if m else ""


def doc_call_sites(rel, cfg=None) -> int:
    """Java call sites of a graphql document name (file stem) in its service (literal or constant)."""
    svc = service_of(rel)
    name = os.path.splitext(os.path.basename(rel))[0]
    if not svc:
        return 0
    java_root = app_repo(cfg) / "backend" / "services" / svc / "src" / "main" / "java"
    lit = f'"{name}"'
    texts = []
    for dirpath, dirnames, files in os.walk(java_root):
        for fn in files:
            if fn.endswith(".java"):
                try:
                    t = (Path(dirpath) / fn).read_text(errors="replace")
                except OSError:
                    continue
                texts.append(t)
    count = 0
    consts = set()
    for t in texts:
        for line in t.splitlines():
            if lit in line:
                m = re.search(r"(\w+)\s*=\s*" + re.escape(lit), line)
                if m:
                    consts.add(m.group(1))
                else:
                    count += line.count(lit)
    for c in consts:
        rx = re.compile(r"\b" + re.escape(c) + r"\b")
        for t in texts:
            for line in t.splitlines():
                if rx.search(line) and not re.search(re.escape(c) + r"\s*=\s*\"", line):
                    count += 1
    return count


def classify_path(rel_path, manifest=None, cfg=None):
    """Tier a path per SPEC 4.1. Accepts repo-relative or absolute paths; first match wins."""
    cfg = cfg if cfg is not None else load_config(required=False)
    p = str(rel_path)
    root = str(app_repo(cfg)) if cfg else None
    abs_p = p if os.path.isabs(p) or p.startswith("~") else (os.path.join(root, p) if root else p)
    abs_p = os.path.expanduser(abs_p)
    r1 = tier1_rule(abs_p)
    if r1:
        return "deny", r1
    if in_drafts(abs_p):
        return "allow", "drafts_dir"
    if not root or not is_within(abs_p, root):
        return "outside", "outside_repo"
    rel = repo_rel(abs_p, cfg)
    for cls, globs in TIERS:
        if any(glob_match(rel, g) for g in globs):
            return "ask", cls
    if manifest is None:
        return "ask", "no_active_endpoint"
    allow_paths = set(manifest.get("allow_paths") or [])
    in_paths = rel in allow_paths
    in_globs = any(glob_match(rel, g) for g in (manifest.get("allow_globs") or []))
    if in_paths or in_globs:
        if re.search(r"/graphql-documents/[^/]+\.graphql$", rel) and os.path.exists(abs_p):
            if doc_call_sites(rel, cfg) > 1:
                return "ask", "shared_document"
        elif re.search(r"/graphql-documents/[^/]+\.graphql$", rel) and not in_paths:
            return "ask", "new_document_not_in_allow_paths"
        return "allow", "allow_paths" if in_paths else "allow_globs"
    if rel in (manifest.get("service_classes") or {}):
        return "method_check", "service_class"
    ctrl = manifest.get("controller") or {}
    if manifest.get("controller_switch") and ctrl.get("file") and rel == ctrl.get("file"):
        return "controller_check", "controller"
    return "ask", "outside_manifest"


# ----------------------------------------------------------------------------- edits & Java diff

def apply_edit(text, tool_name, tool_input) -> str:
    ti = tool_input or {}
    if tool_name == "Write":
        return str(ti.get("content", ""))
    edits = ti.get("edits") if tool_name == "MultiEdit" else [ti]
    out = text
    for e in edits or []:
        old, new = e.get("old_string", ""), e.get("new_string", "")
        if old == "":
            if out == "":
                out = new
                continue
            raise EditApplyError("empty old_string on non-empty file")
        if old not in out:
            raise EditApplyError("old_string not found")
        if e.get("replace_all"):
            out = out.replace(old, new)
        else:
            if out.count(old) > 1:
                raise EditApplyError("old_string not unique")
            out = out.replace(old, new, 1)
    return out


def java_mask(text):
    """Return (masked, nocomment): same length; masked blanks comments+literals, nocomment only comments."""
    m = list(text)
    nc = list(text)
    i, n = 0, len(text)

    def blank(a, b, both):
        for k in range(a, b):
            if text[k] != "\n":
                m[k] = " "
                if both:
                    nc[k] = " "

    while i < n:
        c = text[i]
        if text.startswith("//", i):
            j = text.find("\n", i)
            j = n if j < 0 else j
            blank(i, j, True)
            i = j
        elif text.startswith("/*", i):
            j = text.find("*/", i + 2)
            if j < 0:
                raise JavaParseError("unterminated comment")
            blank(i, j + 2, True)
            i = j + 2
        elif text.startswith('"""', i):
            j = text.find('"""', i + 3)
            if j < 0:
                raise JavaParseError("unterminated text block")
            blank(i + 3, j, False)
            i = j + 3
        elif c in ('"', "'"):
            j = i + 1
            while j < n and text[j] != c:
                if text[j] == "\\":
                    j += 1
                elif text[j] == "\n":
                    raise JavaParseError("unterminated literal")
                j += 1
            if j >= n:
                raise JavaParseError("unterminated literal")
            blank(i + 1, j, False)
            i = j + 1
        else:
            i += 1
    return "".join(m), "".join(nc)


_SIG_RE = re.compile(r"\b(public|protected|private)\b[^;{}=()]*?\b([A-Za-z_$][\w$]*)\s*\(")


def _match(masked, i, open_c, close_c):
    depth = 0
    for k in range(i, len(masked)):
        ch = masked[k]
        if ch == open_c:
            depth += 1
        elif ch == close_c:
            depth -= 1
            if depth == 0:
                return k
    raise JavaParseError(f"unbalanced {open_c}{close_c}")


def _split_params(s):
    parts, depth, cur = [], 0, []
    for ch in s:
        if ch == "<":
            depth += 1
        elif ch == ">":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if "".join(cur).strip():
        parts.append("".join(cur))
    types = []
    for p in parts:
        p = re.sub(r"@[\w.]+(\s*\([^)]*\))?", " ", p)
        p = re.sub(r"\bfinal\b", " ", p)
        toks = p.split()
        if not toks:
            continue
        t = " ".join(toks[:-1]) if len(toks) > 1 else toks[0]
        types.append(re.sub(r"\s+", "", t))
    return types


def java_methods(text):
    """{key: {name, public, body, start, end}}; key = name(paramTypes). Raises JavaParseError."""
    masked, nocomment = java_mask(text)
    if masked.count("{") != masked.count("}"):
        raise JavaParseError("unbalanced braces")
    methods, pos = {}, 0
    while True:
        m = _SIG_RE.search(masked, pos)
        if not m:
            break
        name = m.group(2)
        if name in ("if", "for", "while", "switch", "catch", "return", "new", "class", "interface",
                    "enum", "record"):
            pos = m.end()
            continue
        po = m.end() - 1
        pc = _match(masked, po, "(", ")")
        k = pc + 1
        tail = re.match(r"\s*(throws\s+[\w$.,<>\s]+?)?\s*([{;])", masked[k:])
        if not tail:
            pos = m.end()
            continue
        if tail.group(2) == ";":
            end = k + tail.end()
            body = ""
        else:
            bo = k + tail.end() - 1
            end = _match(masked, bo, "{", "}") + 1
            body = re.sub(r"\s+", " ", nocomment[m.start():end]).strip()
        key = f"{name}({','.join(_split_params(masked[po + 1:pc]))})"
        if key in methods:
            key = f"{key}#{m.start()}"
        methods[key] = {"name": name, "public": m.group(1) == "public", "body": body,
                        "start": m.start(), "end": end}
        pos = end
    return methods, masked, nocomment


def _residue(text):
    methods, _, nocomment = java_methods(text)
    spans = sorted((v["start"], v["end"]) for v in methods.values())
    out, last = [], 0
    for a, b in spans:
        out.append(nocomment[last:a])
        last = b
    out.append(nocomment[last:])
    lines = []
    for ln in "".join(out).splitlines():
        s = re.sub(r"\s+", " ", ln).strip()
        if s and not s.startswith(("import ", "package ")):
            lines.append(s)
    return sorted(lines)


def method_diff(before, after, allowed_methods=(), allow_new_methods=False):
    """Return ('allow'|'ask', reason) for a service-class change (SPEC 4.2)."""
    try:
        b, _, _ = java_methods(before or "")
        a, _, _ = java_methods(after or "")
        rb, ra = _residue(before or ""), _residue(after or "")
    except JavaParseError as e:
        return "ask", f"service class unparseable ({e}); review manually"
    allowed = set(allowed_methods or [])
    removed = [k for k in b if k not in a]
    for k in removed:
        if b[k]["public"]:
            return "ask", f"removed or renamed public method {b[k]['name']}"
        if b[k]["name"] not in allowed:
            return "ask", f"removed method {b[k]['name']} not in allowed_methods"
    for k in b:
        if k in a and a[k]["body"] != b[k]["body"] and b[k]["name"] not in allowed:
            return "ask", f"changed method {b[k]['name']} not in allowed_methods"
    new = [a[k]["name"] for k in a if k not in b]
    if new and not allow_new_methods and not all(n in allowed for n in new):
        return "ask", f"new method(s) {', '.join(new[:3])} but allow_new_methods is false"
    if rb != ra:
        return "ask", "class-level change outside methods (fields/annotations/declarations)"
    return "allow", "service class change within allowed methods"


CONTROLLER_FORBIDDEN = ["ResponseEntity.status", "HttpStatus.", "throw new", "@ExceptionHandler",
                        "if (", "try {", "catch ("]


def _sig_lines(text):
    out = []
    for ln in text.splitlines():
        s = re.sub(r"\s+", " ", ln).strip()
        if s.startswith("@") or re.search(r"\b(class|interface|implements|extends)\b", s) \
                or re.match(r"(public|protected|private)\b[^;=]*\(", s):
            out.append(s)
    return sorted(out)


def controller_diff(before, after):
    """Return ('allow'|'ask', reason) for a controller switch edit (SPEC 4.3)."""
    if _sig_lines(before or "") != _sig_lines(after or ""):
        return "ask", "controller rule: annotation or signature lines changed"
    bl, al = (before or "").splitlines(), (after or "").splitlines()
    added, removed = [], []
    for ln in difflib.ndiff(bl, al):
        if ln.startswith("+ ") and ln[2:].strip():
            added.append(ln[2:])
        elif ln.startswith("- ") and ln[2:].strip():
            removed.append(ln[2:])
    if len(added) + len(removed) > 5:
        return "ask", f"controller rule: {len(added) + len(removed)} changed lines (max 5)"
    for ln in added:
        for tok in CONTROLLER_FORBIDDEN:
            if tok in ln:
                return "ask", f"controller rule: added line contains '{tok}'"
    return "allow", "controller one-line switch"


# ----------------------------------------------------------------------------- output helpers

def emit(text, as_json=False, data=None):
    if as_json:
        print(json.dumps(data if data is not None else text, indent=2, default=str))
    else:
        print(text)


def local_test_pom_path(manifest):
    service = (manifest or {}).get("service", "")
    if (manifest or {}).get("local_test_pom") and re.fullmatch(r"[a-z0-9-]+", service):
        return f"backend/services/{service}/pom.xml"
    return None


def local_test_pom_change(before, after):
    """Allow only adding the standard Spring Boot test dependency in the service POM."""
    if not before or not after:
        return False
    try:
        baseline, candidate = ET.fromstring(before), ET.fromstring(after)
    except ET.ParseError:
        return False
    namespace = candidate.tag.split("}")[0] + "}" if candidate.tag.startswith("{") else ""
    artifact_path = f"{namespace}dependencies/{namespace}dependency/{namespace}artifactId"
    if any((entry.text or "").strip() == "spring-boot-starter-test" for entry in baseline.findall(artifact_path)):
        return False

    def normalized(element):
        return (element.tag, element.attrib, (element.text or "").strip(),
                [(normalized(child), (child.tail or "").strip()) for child in element])

    dependencies = candidate.find(namespace + "dependencies")
    if dependencies is None or not len(dependencies):
        return False
    expected = {"groupId": "org.springframework.boot", "artifactId": "spring-boot-starter-test", "scope": "test"}
    for dependency in dependencies.findall(namespace + "dependency"):
        fields = {node.tag.removeprefix(namespace): (node.text or "").strip() for node in dependency}
        if (not dependency.attrib and len(dependency) == len(expected) and fields == expected
                and all(not child.attrib and not len(child) for child in dependency)):
            dependencies.remove(dependency)
            if not len(dependencies) and baseline.find(namespace + "dependencies") is None and not dependencies.attrib:
                candidate.remove(dependencies)
            return normalized(baseline) == normalized(candidate)
    return False


def local_test_source(rel, manifest):
    service = (manifest or {}).get("service", "")
    return bool((manifest or {}).get("local_test_sources") and re.fullmatch(r"[a-z0-9-]+", service)
                and rel.startswith(f"backend/services/{service}/src/test/"))


def manifest_allows_commit(rel, manifest) -> bool:
    if not manifest or rel == local_test_pom_path(manifest) or local_test_source(rel, manifest):
        return False
    if rel in (manifest.get("allow_paths") or []):
        return True
    if any(glob_match(rel, g) for g in (manifest.get("allow_globs") or [])):
        return True
    if rel in (manifest.get("service_classes") or {}):
        return True
    ctrl = manifest.get("controller") or {}
    return bool(manifest.get("controller_switch") and ctrl.get("file") == rel)


# ----------------------------------------------------------------------------- endpoint parity (v0.6.0)
# Shared by ledger.py (phase gates), guard_edit.py (no app-code edit before the baseline) and
# endpoint_parity.py. A write unit reached through a REST endpoint must have a captured legacy HTTP
# baseline per scenario before implementation, and a passing migrated-vs-baseline comparison to validate.

PARITY_NA_PREFIX = "endpoint parity not applicable"


def _approved_deviation(manifest, prefix):
    return any(d.get("status") == "approved" and str(d.get("summary", "")).lower().startswith(prefix)
               for d in manifest.get("deviations") or [])


def in_scope_paths(manifest):
    """Invocation paths this unit changes: paths_in_scope, else every live path (conservative)."""
    paths = [p for p in ((manifest.get("invocation") or {}).get("paths") or []) if not p.get("possibly_dead")]
    scope = manifest.get("paths_in_scope")
    return [p for p in paths if p.get("id") in scope] if scope else paths


def parity_status(manifest):
    """not-required (query) | exempt-no-change (keep-function on paths that already call the function) |
    required (write unit with a REST path in scope) | not-applicable-approved | not-applicable-unapproved."""
    op = ((manifest.get("classification") or {}).get("operation")) or "query"
    if op == "query":
        return "not-required"
    unit_kind = (manifest.get("unit") or {}).get("kind") or "endpoint"
    paths = in_scope_paths(manifest)
    strategy = (manifest.get("strategy") or {}).get("decision")
    if strategy == "keep-function" and paths and all(p.get("function_backed") for p in paths):
        return "exempt-no-change"
    rest = unit_kind == "endpoint" or any(p.get("entry") == "rest-endpoint" for p in paths)
    if rest:
        return "required"
    return "not-applicable-approved" if _approved_deviation(manifest, PARITY_NA_PREFIX) else "not-applicable-unapproved"


def _parity(manifest):
    return manifest.get("endpoint_parity") or {}


def parity_scenarios(manifest):
    return sorted((_parity(manifest).get("scenarios") or {}).keys())


def parity_expected_status(scenario):
    """Scenario descriptions begin with the exact HTTP status (e.g. '200 success')."""
    status = re.match(r"([1-5][0-9]{2})(?:\s|$)", scenario.get("expect", "").strip())
    return int(status.group(1)) if status else None


def parity_definition(manifest, scenario):
    ep = _parity(manifest)
    definition = {
        "scenario": (ep.get("scenarios") or {}).get(scenario),
        "snapshot": (ep.get("snapshot") or {}).get("sha256"),
        "normalization": (ep.get("normalization") or {}).get("sha256"),
        "write_tables": ep.get("write_tables") or [],
    }
    return hashlib.sha256(json.dumps(definition, sort_keys=True).encode()).hexdigest()


def parity_captures(manifest, scenario):
    """Verified captures of the current definition, ordered from oldest to newest."""
    definition = parity_definition(manifest, scenario)
    return [cap for cap in _parity(manifest).get("captures") or []
            if cap.get("scenario") == scenario and cap.get("verified") and cap.get("definition") == definition]


def parity_baseline_matches(capture, scenario):
    return (capture.get("role") == "baseline" and capture.get("effects_pass")
            and parity_expected_status(scenario) == capture.get("status")
            and (scenario.get("effects") or capture.get("changes_count") == 0))


def baseline_missing(manifest):
    """Scenarios without a verified baseline for the current definition."""
    scenarios = parity_scenarios(manifest)
    if not scenarios:
        return ["<no scenarios declared>"]
    declared = _parity(manifest)["scenarios"]
    return [s for s in scenarios if not any(
        parity_baseline_matches(c, declared[s]) for c in parity_captures(manifest, s)
    )]


def parity_worktree(cfg, manifest):
    """Hash the contents of changed files in scope, plus their paths and deletions."""
    repo = app_repo(cfg)
    names = set()
    for args in (("diff", "--no-ext-diff", "--name-only", "-z", "HEAD"),
                 ("ls-files", "--others", "--exclude-standard", "-z")):
        output = subprocess.check_output(["git", "-C", str(repo), *args], stderr=subprocess.PIPE, timeout=10)
        names.update(os.fsdecode(output).split("\0"))
    changes = {}
    for name in sorted(n for n in names if n and manifest_allows_commit(n, manifest)):
        path = repo / name
        if path.is_symlink():
            changes[name] = {"link": os.readlink(path)}
        elif path.is_file() and path.resolve().is_relative_to(repo.resolve()):
            with path.open("rb") as source:
                changes[name] = hashlib.sha256(source.read()).hexdigest()
        elif not path.exists():
            changes[name] = None
        else:
            raise OSError("cannot fingerprint in-scope path " + name)
    return hashlib.sha256(json.dumps(changes, sort_keys=True).encode()).hexdigest() if changes else ""


def parity_missing(manifest, code_ref=None, worktree=None):
    """Scenarios without a passing comparison of their latest captures."""
    ep = _parity(manifest)
    scenarios = parity_scenarios(manifest)
    if not scenarios:
        return ["<no scenarios declared>"]
    missing = []
    for scenario in scenarios:
        captures = {cap["role"]: cap for cap in parity_captures(manifest, scenario)}
        latest = next((c for c in reversed(ep.get("comparisons") or []) if c.get("scenario") == scenario), {})
        attempted = {cap["role"]: cap for cap in ep.get("captures") or [] if cap.get("scenario") == scenario}
        expected = parity_expected_status(ep["scenarios"][scenario])
        if (not latest.get("pass") or captures != attempted or len(captures) != 2 or expected is None
                or any(cap.get("status") != expected for cap in captures.values())
                or latest.get("baseline") != captures["baseline"]["id"]
                or latest.get("migrated") != captures["migrated"]["id"]
                or (code_ref and not code_ref.startswith(latest.get("code_ref") or "-"))
                or (worktree is not None and latest.get("worktree") != worktree)):
            missing.append(scenario)
    return missing


def parity_waiver_scope(manifest):
    scope = {key: manifest.get(key) for key in ("unit", "base_sha", "classification", "paths_in_scope", "strategy",
                                                "allow_paths", "allow_globs", "service_classes",
                                                "controller_switch", "mutation_fields")}
    return hashlib.sha256(json.dumps(scope, sort_keys=True).encode()).hexdigest()


def parity_waiver(manifest):
    waiver = manifest.get("parity_waiver") or {}
    return waiver if waiver.get("approval") and waiver.get("scope") == parity_waiver_scope(manifest) else None


def implementation_blocker(manifest):
    """Why app code may not be edited yet for this unit (None = no parity blocker)."""
    st = parity_status(manifest)
    if st == "not-applicable-unapproved":
        return ("write unit without a REST path in scope: endpoint parity cannot be captured; the user must "
                "approve a deviation starting 'endpoint parity not applicable: <entry kind, why>'")
    if st == "required" and not parity_waiver(manifest):
        missing = baseline_missing(manifest)
        if missing:
            return ("legacy endpoint baseline missing for scenario(s) %s: capture it with endpoint_parity.py "
                    "(plan -> approve -> capture, role baseline) before any implementation" % ", ".join(missing))
    return None


# ----------------------------------------------------------------------------- CLI for shell scripts

def _cli(argv):
    """Internal helpers for git_safe.sh / run_tests.sh (not on the guard allowlist)."""
    if not argv:
        print("usage: zmlib.py app-repo|base-ref|branch-pattern|attribution-check F|"
              "commit-paths P...|approval CLS [--consume] [--env E]|event EVENT [k=v...]", file=sys.stderr)
        return EXIT_USAGE
    cmd, rest = argv[0], argv[1:]
    cfg = load_config()
    if cmd == "app-repo":
        print(app_repo(cfg))
    elif cmd == "base-ref":
        print(cfg.get("base_ref"))
    elif cmd == "branch-pattern":
        print(cfg.get("branch_pattern"))
    elif cmd == "attribution-check":
        text = Path(rest[0]).read_text(errors="replace")
        bad = [ln for ln in text.splitlines()
               if any(p.lower() in ln.lower() for p in cfg.get("attribution_patterns") or [])]
        if bad:
            print(f"commit message has {len(bad)} attribution line(s); remove them", file=sys.stderr)
            return EXIT_FINDINGS
    elif cmd == "commit-paths":
        man = active_manifest(cfg)
        if not man:
            print("no active endpoint manifest", file=sys.stderr)
            return EXIT_FINDINGS
        root = app_repo(cfg)
        bad = []
        for p in rest:
            if any(ch in p for ch in "*?[") or p.startswith(":") or p in (".", ""):
                bad.append(p + " (pathspec magic/glob)")
                continue
            try:
                rel = repo_rel(p, cfg)
            except ValueError:
                bad.append(p + " (outside repo)")
                continue
            ap = root / rel
            if ap.is_dir():
                bad.append(p + " (directory)")
            elif not manifest_allows_commit(rel, man):
                bad.append(p + " (not in manifest allowlist)")
        if bad:
            print("refused paths:\n  " + "\n  ".join(bad), file=sys.stderr)
            return EXIT_FINDINGS
    elif cmd == "approval":
        cls = rest[0] if rest else ""
        env = rest[rest.index("--env") + 1] if "--env" in rest else None
        try:
            a = require_approval(cls, env=env, consume="--consume" in rest, cfg=cfg)
        except ApprovalMissing as e:
            print(str(e), file=sys.stderr)
            return EXIT_APPROVAL
        print(a["id"])
    elif cmd == "event":
        kv = dict(x.split("=", 1) for x in rest[1:] if "=" in x)
        append_event(event=rest[0] if rest else "script", actor="script", cfg=cfg, **kv)
    else:
        print(f"unknown command {cmd}", file=sys.stderr)
        return EXIT_USAGE
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
