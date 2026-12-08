# zarthi-migration plugin — build spec (shared contract for all builders)

Every builder follows this file exactly. If something here is wrong or missing, implement the
closest sensible behaviour and list the deviation in your final report; do not silently diverge.

## 0. Ground rules for builders

- Write ONLY inside `/Users/rehanraja/Desktop/zarthi-migration-plugin/`, and only the files your
  role owns (section 9). Read anything else read-only.
- `/Users/rehanraja/Desktop/zarthi/zarthi-app` (the app repo) is READ-ONLY reference material. Never
  edit it, never run state-changing git there (no checkout/commit/stash/reset/push).
- No database connections, no HTTP calls to GraphQL or any Zarthi host, no `gh` write commands.
  Scripts that do network/DB work are written and unit-tested with fakes, never executed live.
- Never copy secret values (app trusted keys, passwords, tokens, webhook URLs) into the plugin.
  The objectives `application.yaml` contains a trusted key: do not open it whole; if you must
  inspect its shape, use `grep -n '^[a-z]' ` style key-name-only reads.
- Python: `python3`, **standard library only** (no PyYAML, no requests). Shell: POSIX `sh`/`bash`.
- No git commits in the plugin repo. No AI attribution text anywhere.
- Keep files lean (token cost is a design criterion): SKILL.md ≤ 120 lines, agent files ≤ 80 lines,
  reference files ≤ 150 lines, hard-rules.md ≤ 30 lines. Script stdout defaults to a summary
  ≤ ~150 lines; `--verbose`/`--json` for more.

## 1. Repository layout

```
zarthi-migration-plugin/
├── .claude-plugin/marketplace.json
├── README.md                     # install, config, approvals, uninstall --keep-data
├── CHANGELOG.md
├── SPEC.md                       # this file
├── tests/                        # unittest, stdlib only; run: python3 -m unittest discover -s tests
│   └── fixtures/                 # tiny fake repo snippets: .graphql docs, DTOs, controllers, yaml
└── plugins/zarthi-migration/
    ├── .claude-plugin/plugin.json
    ├── config.example.json
    ├── hooks/
    │   ├── hooks.json
    │   ├── guard_edit.py   guard_bash.py   guard_read.py
    │   ├── session_start.py   stop_audit.py   approve_prompt.py
    │   └── lib/guardlib.py         # shared: config, paths, tiers, ledger access, events, bash parsing
    ├── scripts/
    │   ├── zmlib.py                # shared helpers for scripts (config, ledger paths, secrets, output)
    │   ├── ledger.py   approve.py   config_get.py
    │   ├── inventory.py   introspect.py   check_variables.py
    │   ├── gql_replay.py   sql_readonly.py   audit_diff.py
    │   ├── run_tests.sh   git_safe.sh
    ├── skills/
    │   ├── migrate/SKILL.md   analyze/SKILL.md   implement/SKILL.md
    │   ├── validate/SKILL.md  report-and-pr/SKILL.md
    ├── agents/
    │   ├── legacy-tracer.md   parity-runner.md   migration-reviewer.md
    └── references/
        ├── hard-rules.md   write-paths.md   pitfalls.md   evidence.md   approvals.md
        ├── patterns/ (in-place-vs-parallel.md, view-replacement.md, state-variant-documents.md,
        │              dynamic-tables.md, nested-writes.md, adapter-rule.md)
        ├── zarthi/   (legacy-quirks.md, security-context.md, services.md)
        └── templates/ (behavior-sheet.md, feasibility-report.md, final-report.md, pr-body.md)
```

`hooks/lib/guardlib.py` and `scripts/zmlib.py` are separate on purpose (hooks must not import from
scripts/ and vice versa) but MUST agree on the formats in §2–§4. guardlib may import zmlib via
`sys.path` insertion of `${CLAUDE_PLUGIN_ROOT}/scripts` if the owner prefers one implementation —
the guard owner decides and documents it.

## 2. Configuration

File: `${CLAUDE_PLUGIN_DATA}/config.json` (user copies `config.example.json` there).
Override path with env `ZMIG_CONFIG`. If `CLAUDE_PLUGIN_DATA` is unset (tests), fall back to
`~/.zarthi-migration/`. JSON (stdlib). Schema:

```json
{
  "app_repo": "/abs/path/to/zarthi-app",
  "base_ref": "origin/production-baseline",
  "scan_refs": ["origin/development"],
  "task_branch_globs": ["origin/modernization/task-*"],
  "branch_pattern": "^modernization/task-[0-9]+/.+--[a-z0-9-]+$",
  "in_scope_services": ["objectives", "requests", "excel-service"],
  "excluded_services": ["microsoft-teams-integration", "zoho-desk-integration", "kafka-service"],
  "services": {
    "objectives": {
      "style": "parallel",
      "legacy_beans": ["requestModuleService", "requestModuleActionableService", "requestModuleFilterService"],
      "graphql_beans_suffix": "GraphqlService",
      "app_id_property": "objectives.app.id",
      "dto_graphql_dir": "dto/graphql"
    },
    "requests": { "style": "in-place", "app_id_property": "requests.app.id", "dto_graphql_dir": "dto/graphql" },
    "excel-service": { "style": "in-place", "app_id_property": "excel.app.id", "dto_graphql_dir": "dto/graphql" }
  },
  "envs": {
    "dev": {
      "graphql_url": "https://api.dev.zarthi.com/graphql",
      "db": {"host": "", "port": 5432, "dbname": "", "user": ""},
      "app_key_source": {"service": "objectives", "property": "objectives.app.id"},
      "user_uuid_source": "config:dev_user_uuid"
    }
  },
  "dev_user_uuid": "",
  "attribution_patterns": ["Co-Authored-By", "Generated with", "Claude", "Anthropic", "noreply@anthropic.com"],
  "approval_ttl_minutes": 240,
  "sample_size": 300
}
```

DB passwords are never in config: psql reads `~/.pgpass`. The app key is never in config: it is
read at run time from the service's `application.yaml` property by `zmlib.read_secret()` and is
never printed, logged, or put in argv (pass to psql via `-v` is acceptable only through
`subprocess` with an argument list and is never echoed; prefer stdin).

## 3. State: ledger, approvals, events

Root: `${CLAUDE_PLUGIN_DATA}/ledger/<repo_key>/` where `repo_key` = basename of `app_repo` +
`-` + first 8 hex of sha256(abs app_repo path).

```
ledger/<repo_key>/
├── active.json                         {"service": "...", "endpoint": "..."}
├── events.jsonl                        append-only audit (hooks + scripts write; nothing rewrites)
├── approvals/pending/<id>.json
├── approvals/granted/<id>.json
├── cache/schema-<env>.json             introspection cache
└── endpoints/<service>/<endpoint_slug>/
    ├── manifest.json
    ├── behavior-sheet.md               written by analyze
    ├── evidence/                       replay outputs, check outputs (JSON), referenced by hash
    └── reports/                        feasibility.md, final.md
```

`endpoint_slug`: lowercase, non-alphanumerics → `-`, e.g. `POST /module/objective/meeting-listing/v0.0.1`
→ `post-module-objective-meeting-listing-v0-0-1`.

### manifest.json
```json
{
  "service": "objectives",
  "endpoint": "POST /module/objective/meeting-listing/v0.0.1",
  "controller": {"file": "backend/services/objectives/src/main/java/.../RequestsModuleV1ApiController.java",
                 "method": "moduleObjectiveMeetingListingV001Post"},
  "style": "parallel",
  "phase": "planned",
  "base_sha": "<sha of base when started>",
  "allow_paths": ["backend/services/objectives/src/main/resources/graphql-documents/objective-meeting-listing-all.graphql"],
  "allow_globs": ["backend/services/objectives/src/main/java/**/dto/graphql/meeting/**",
                  "backend/services/objectives/src/test/**"],
  "service_classes": {"backend/services/objectives/src/main/java/.../RequestModuleGraphqlService.java":
                      {"allowed_methods": ["meetingListing", "fetchMeetingListingPage"], "allow_new_methods": true}},
  "controller_switch": true,
  "deviations": [ {"id": "D1", "summary": "tie order by id", "status": "proposed|approved|rejected"} ],
  "evidence": [ {"claim": "...", "level": "VERIFIED|ASSUMPTION", "source": "file:line|query-id|evidence/<file>#sha256"} ],
  "side_effects": [ {"env": "dev", "what": "row created", "ids": [], "cleanup": "..."} ],
  "history": [ {"ts": "...", "from": "planned", "to": "traced", "check": "..."} ]
}
```

Phases (strict): `planned → traced → mapped → implemented → validated | validated:unit-only →
reviewed → pr → done`. Side states reachable from any phase: `hold:decision`, `blocked:db`,
`rejected`, `superseded`. Transition rules enforced by `ledger.py set-phase`:
- `traced` requires `behavior-sheet.md` to exist and be non-empty.
- `implemented` requires `audit_diff.py --endpoint` exit 0 recorded in evidence.
- `validated` requires an evidence entry of kind `replay` with level `VERIFIED`;
  `validated:unit-only` requires an evidence entry of kind `unit-tests` and is allowed only when
  the endpoint has write paths or no live replay was approved (reason field mandatory).
- `reviewed` requires an evidence entry of kind `review`.
- `pr` requires phase `reviewed`.
Changes to `allow_paths`, `allow_globs`, `service_classes` after phase `planned` require a granted
approval of class `scope` (see below); the first write at `planned` (plan approval) also needs a
`scope` approval. Models can propose scope; only a user grant applies it.

### approvals
Pending file (created by `ledger.py request-approval` or by a hook):
```json
{"id": "a1b2c3", "class": "db_read", "endpoint": "<service>/<slug>", "env": "dev",
 "session_id": "<from hook input or 'any'>", "action_hash": "<sha256 or null>",
 "summary": "≤140 chars human description", "created": "ISO8601"}
```
Granted file = pending + `{"granted": "ISO8601", "expires": "ISO8601", "uses_left": N|null, "granted_by": "user-prompt|terminal"}`.

Classes and scope:
| class | granted for | reuse |
|---|---|---|
| `scope` | manifest allowlist change / plan | single use |
| `db_read` | read-only SQL via sql_readonly.py, one endpoint + env + session | until expiry (batch) |
| `net_read` | GraphQL queries via introspect.py / gql_replay.py, one endpoint + env + session | until expiry |
| `contract_edit`, `infra_edit`, `shared_client_edit`, `db_object_edit` | one exact edit (`action_hash` = sha256 of file_path + "\0" + old + "\0" + new, or of full new content for Write) | single use |
| `push` | one `git_safe.sh push` | single use |
| `net_build` | `run_tests.sh --online` (public Maven artifacts) | until expiry |
| `write_test` | a live write test with recorded cleanup | single use |

How a user grants (model can never grant):
1. **Prompt**: the user types `approve <id>` or `/approve <id>` (also `deny <id>`) as a chat message.
   The `UserPromptSubmit` hook `approve_prompt.py` moves pending→granted. The model cannot fake a
   user prompt.
2. **Terminal**: `python3 <plugin>/scripts/approve.py grant <id>` run by the user in their own
   terminal. `guard_bash.py` always denies `approve.py` when Claude runs it.
Hooks deny every Edit/Write/Bash write into the ledger dir, the plugin root, and `.claude/settings*`.

### events.jsonl (one JSON object per line)
`{"ts","session_id","agent_type","actor":"hook|script|user","event","tool","decision":"allow|ask|deny|n/a",
"rule","path","cmd_sha256","endpoint","detail"}` — never raw secrets; Bash commands are stored as
sha256 plus the first token (program name) only.

## 4. Guard engine (hooks)

Active only when the hook input `cwd` is inside `app_repo`, or a target path is inside `app_repo`.
Otherwise every guard exits 0 with no output (do not interfere with other projects). If config is
missing → guards allow but `session_start` warns once.

Hook I/O per Claude Code docs: input JSON on stdin (has `session_id`, `cwd`, `tool_name`,
`tool_input`, optional `agent_id`/`agent_type`, `permission_mode` if present). Decisions via
exit 0 + JSON `{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision":
"allow|ask|deny", "permissionDecisionReason": "<≤60 words>"}}`. A guard that crashes must fail
closed for DB/network/secret classes (deny) and fail open with an "ask" for path edits.

### 4.1 Path tiers (guard_edit.py on Edit|Write|MultiEdit|NotebookEdit)
Resolve with `os.path.realpath`; compare repo-relative. Evaluate in order, first match wins:
1. **deny**: secret paths (`~/.pgpass`, `**/.env*`, `**/*secret*`, `**/*.pem`, `**/id_*`), the ledger
   dir, `${CLAUDE_PLUGIN_ROOT}/**`, `**/.claude/settings*`.
2. **ask (class contract_edit)**: `backend/shared/**/dto/api/**`, `backend/shared/**/dto/model/**`,
   `backend/shared/**/*-apis.yml`, `backend/shared/**/*-apis.yaml`.
3. **ask (shared_client_edit)**: `**/GenericWebClientService.java`, `**/UserContextWebClientFilter.java`,
   `**/WebClientConfig.java`, `backend/shared/postgraphile-client-common/**`, `backend/shared/spring-services-core/**`.
4. **ask (infra_edit)**: `postgraphile-v5/**`, `**/pom.xml`, `**/application*.yml`, `**/application*.yaml`,
   `**/application*.properties`, `**/Jenkinsfile*`, `**/Dockerfile*`, `.github/**`, `**/docker-compose*`,
   `**/k8s/**`, `**/helm/**`.
5. **ask (db_object_edit)**: `**/*.sql`, `**/db/migration/**`, `**/functions/**`, `**/policies/**`.
6. **manifest checks** (needs an active endpoint):
   - exact `allow_paths` or `allow_globs` → allow, EXCEPT an existing `graphql-documents/*.graphql`
     file whose document name is referenced by >1 Java call site in the service → ask (reason: shared
     document, PR #1217 lesson). New `.graphql` files under the service's `graphql-documents/` that
     are listed in allow_paths → allow.
   - `service_classes` file → method-level diff (§4.2): changed existing method not in
     `allowed_methods` → ask; removed or renamed public method → ask; new methods → allow if
     `allow_new_methods`.
   - controller file with `controller_switch: true` → controller check (§4.3).
7. anything else inside `app_repo` → ask (reason: outside endpoint manifest).
Every decision appends an event.

### 4.2 Method-level diff (Java, heuristic, stdlib)
Apply the Edit (old→new, honouring `replace_all`) or Write content to the current file text in memory.
Extract methods with a regex for signatures (`(public|protected|private)[^;{=]*\(` …`) {`) plus
brace matching that skips string/char literals and comments. Key = method name + parameter-type
list. Compare normalized (whitespace-collapsed) bodies before/after. Unparseable → ask.

### 4.3 Controller check
Allow only if: the set of annotation + signature lines in the file is unchanged; total changed
lines ≤ 5; added lines contain none of `ResponseEntity.status`, `HttpStatus.`, `throw new`,
`@ExceptionHandler`, `if (`, `try {`, `catch (`. Otherwise ask with the reason naming the rule.
(The API contract itself lives in the shared generated interfaces `dto/api/*Api.java`, the
OpenAPI `*-apis.yml` and `dto/model/*` — tier 2 — so the compiler + tier 2 guard signatures.)

### 4.4 Bash (guard_bash.py on Bash)
Parse with `shlex` (posix). **Deny** if the raw command contains any of: `;`, `&&`, `||`, `|`,
`>`, `<`, `$(`, backtick, a trailing/standalone `&`, or a newline — reason: "one plain command per
call; use the plugin scripts". Then classify argv[0] (+ subcommand):
- **allow**: `git` with `status|diff|log|show|rev-parse|ls-files|grep|fetch|blame|merge-base` and
  `git branch --show-current`; `grep`, `rg`, `ls`, `wc`, `head`, `tail`, `cat`, `find` (find without
  `-exec|-execdir|-delete|-ok|-fprint*`) — all subject to the secret-path check on every path-like
  argument (deny `.pgpass`, `.env*`, `application*.y*ml`, `*.pem`, the ledger dir).
- **local scripts** — allow: `python3 -I ${CLAUDE_PLUGIN_ROOT}/scripts/{inventory,check_variables,audit_diff,config_get,ledger}.py ...`
  (exact resolved path match; `ledger.py` subcommands that change scope only create pending approvals).
- **approval-gated scripts** — allow only if a granted, unexpired approval matches (class, active
  endpoint, env from `--env`, session): `introspect.py`, `gql_replay.py` → `net_read`; `sql_readonly.py`
  → `db_read`; `run_tests.sh --online` → `net_build`; `git_safe.sh push` → `push` (single use, consumed
  by git_safe.sh after success). Otherwise **deny** with "needs approval <class>: run
  `ledger.py request-approval ...`, then the user types `approve <id>`".
- `run_tests.sh` (offline) and `git_safe.sh commit|status|branch-check` → allow.
- **deny always**: `approve.py`; `mvn`/`./mvnw`/`gradle` directly ("use run_tests.sh"); anything with
  `spring-boot:run`, `bootRun`, `exec:java`; `java -jar`; `docker`, `kubectl`, `helm`, `terraform`;
  `psql`, `pg_dump`, `curl`, `wget`, `nc`, `ssh`, `scp`; `env`, `printenv`, `set`, `history`;
  `git push|reset|clean|rebase|checkout|switch|restore|stash|commit|add|rm|mv|branch -D|config|apply|am|cherry-pick`
  (git writes go through git_safe.sh); `rm`, `mv`, `cp`, `sed`, `perl`, `awk`, `tee`, `dd`, `install`,
  `chmod`, `python`/`python3`/`node`/`ruby` other than the exact plugin script forms above.
- **ask**: everything else.

### 4.5 Read (guard_read.py on Read|Grep|Glob)
Deny Read/Grep targeting secret paths or `application*.yml|yaml|properties` (reason: use
`config_get.py`, which redacts secrets). Grep with a `path`/`glob` covering those files → deny.
Glob → allow (names only).

### 4.6 Other hooks
- `session_start.py` (SessionStart): one line ≤ 300 chars: repo, branch, ahead/behind vs upstream
  (no fetch — read-only `git rev-list --left-right --count @{u}...HEAD`, ignore errors), active
  endpoint + phase, pending approvals count, and a warning if `permission_mode` is
  `bypassPermissions`/`acceptEdits`/unknown that DB/network actions stay approval-gated.
- `stop_audit.py` (Stop): if an endpoint is active and phase ≥ implemented, run audit logic; on
  violations print a `systemMessage` (do not block). Log an event.
- `approve_prompt.py` (UserPromptSubmit): match `^\s*/?(?:zarthi-migration:)?(approve|deny)\s+([a-f0-9]{6,12})\s*$`
  (case-insensitive) on the user's prompt; grant/deny the pending approval, compute `expires` from
  `approval_ttl_minutes`, set `uses_left` per class table, `granted_by: "user-prompt"`; emit
  `additionalContext` "approval <id> (<class>) granted until <time>". Never act on non-matching
  prompts.

### 4.7 hooks.json
Use `${CLAUDE_PLUGIN_ROOT}` paths, `python3 -I`. Matchers: PreToolUse `Edit|Write|MultiEdit|NotebookEdit`
→ guard_edit; `Bash` → guard_bash; `Read|Grep|Glob` → guard_read. SessionStart → session_start.
Stop → stop_audit. UserPromptSubmit → approve_prompt. Timeouts ≤ 10 s.

## 5. Script interfaces (common)

Exit codes: `0` ok · `1` findings/failed check · `2` usage error · `75` environment unavailable
(DB/network/VPN down, git ref missing) · `76` needs network for build (run_tests offline miss) ·
`77` approval missing/expired. Every script: `--help`, `--json` for machine output, summary text
otherwise, appends an event. Scripts re-check approvals themselves (defence in depth) and consume
single-use approvals.

- `ledger.py` — `init <service> "<METHOD path>" --controller-file F --controller-method M [--style]`,
  `activate <service> <slug>`, `status [--all] [--json]`, `set-phase <phase> [--reason R]`,
  `add-evidence --claim C --level VERIFIED|ASSUMPTION --source S [--kind replay|unit-tests|review|check|trace] [--file F]`
  (copies F into evidence/ and records sha256), `add-deviation`, `set-deviation <id> <status>`
  (approved/rejected needs a `scope` approval), `propose-scope --json-file F` (creates pending `scope`
  approval with the proposed allowlist; applied by `apply-scope <id>` only if granted),
  `request-approval <class> [--env E] [--summary S] [--action-hash H]` (prints the id and the exact
  text the user must type), `record-side-effect`, `resume` (prints next step from phase + compares
  HEAD with recorded base).
- `approve.py` — user-only: `list`, `grant <id>`, `deny <id>`, `revoke <id>`.
- `config_get.py` — `get <dotted.key>` from config.json; `yaml <service> <dotted.key>` from the
  service's `src/main/resources/application.yaml`, printing `<redacted>` when key path or value looks
  secret (key contains id|key|secret|password|token|pass|credential AND value length ≥ 8, or value
  looks like a JWT/hex ≥ 24). `zmlib.read_secret(service, prop)` returns the raw value for scripts
  only. Minimal YAML reader: nested mappings by indentation, scalars, `${ENV:default}` resolved to
  default; lists/anchors unsupported (return None).
- `inventory.py` — `[--ref R] [--service S] [--json]`. For each in-scope service: find controllers
  (`**/api/*Controller.java`), map each `@Override` controller method to its route from the shared
  generated interface (`backend/shared/**/dto/api/*Api.java`: `@RequestMapping(method = RequestMethod.X, value = "...")`
  preceding the same method name), and to the bean its body calls. Legacy = bean in `legacy_beans`
  or a body calling `getDatabaseServiceUrl`. Then **in-flight**: for each ref in `scan_refs` +
  refs matching `task_branch_globs` (+ open PR heads via `gh pr list --state open --json headRefName,number,author`
  if `gh` is available; skip silently otherwise), re-run the routing scan with `git show <ref>:<file>`
  and mark endpoints whose bean changed to non-legacy as `in-progress (<ref or PR#/author>)`.
  Read-only git only (`git show`, `git ls-tree`, `git grep`, `git for-each-ref`). Output table:
  service, method, route, status (`legacy|migrated|in-progress|proxied-elsewhere`), where.
- `introspect.py` — `--env E [--types T1,T2] [--refresh]`. Runs the standard introspection query
  against `envs.E.graphql_url` with headers `x-app-id` (secret) and `x-user-id`; caches to
  `cache/schema-<env>.json`; prints only requested types' fields `name: Type` and args. Exit 75 on
  connection failure. Diff mode: `--diff-env E2` lists types/fields present in one env only.
- `check_variables.py` — `<doc.graphql> [--dto RequestDto.java] [--schema-env E] [--json]` or
  `--service S` (all docs). Checks: (a) operation variables vs DTO field names (`private T name;`,
  honouring `@JsonProperty`), report missing/extra; (b) with schema cache: variable types vs the
  argument/input types they feed (e.g. `[String!]` vs `[RecordId!]`); (c) lint: `filter:` whose
  field ends with `InRecordId`/`RecordId`/is `inRecordId` with `equalTo`/`in` → suggest `condition:`
  where the schema's Condition type has that field; (d) flags `mutation`/`subscription` operations;
  (e) document-name collision and call-site count of the doc name in the service's Java.
- `gql_replay.py` — `--env E --doc <name|path> --vars <json|@file> [--expect @file.json]
  [--compare-sql @file.sql] [--key-path a.b.nodes] [--id-field inRecordId] [--sample N]`.
  Refuses `mutation`/`subscription` (exit 1). Sends query with the secret app key. Comparison is
  typed JSON (NULL-safe; never CSV). Prints pass/fail, counts, first 5 diffs. Saves full result under
  the endpoint's evidence/ and records sha256 via ledger. Exit 75 on network failure.
- `sql_readonly.py` — `--env E (--file F | --query Q) [--max-rows N=1000] [--timeout-s 60] [--json]`.
  Accept exactly one `SELECT`/`WITH ... SELECT` statement (strip comments; reject `;` inside,
  `INSERT|UPDATE|DELETE|MERGE|COPY|DO|CALL|CREATE|ALTER|DROP|GRANT|REVOKE|TRUNCATE|VACUUM|LOCK|SET|RESET|LISTEN|NOTIFY`
  tokens, and any function call not in the allowlist: count sum avg min max coalesce nullif lower
  upper trim length substring to_char to_timestamp date_trunc extract now abs round floor ceil trunc
  string_agg array_agg json_agg jsonb_agg row_number rank dense_rank lag lead greatest least concat
  concat_ws split_part position replace cast). Runs psql with `-X -q -A -t`, wrapping as
  `BEGIN READ ONLY; SET LOCAL statement_timeout=…; SELECT set_config('app.CURRENT_APP_ID', :'appkey', true); SELECT coalesce(json_agg(t),'[]') FROM (<q> LIMIT N+1) t; ROLLBACK;`
  with the key passed via a psql variable through stdin script (never argv, never printed; scrub it
  from any error text). Output JSON rows (real nulls). Exit 75 if psql cannot connect.
- `audit_diff.py` — `[--endpoint <service>/<slug>] [--base REF]`: `git diff --name-only <base>...HEAD`
  plus `git status --porcelain` in app_repo; classify each path with the §4.1 tiers (+ method-level
  check for service classes against HEAD vs base where possible). Report violations; exit 1 if any.
- `run_tests.sh` — `<service> [-Dtest=Pattern] [--online]`. Runs from `<app_repo>/backend`:
  `mvn -q [-o] -pl services/<service> -am test -Dsurefire.failIfNoSpecifiedTests=false [-Dtest=...]`
  with env `POSTGRAPHILE_API_URL=http://127.0.0.1:9` (dead) so tests cannot reach dev. Offline
  dependency miss → exit 76 with the hint to rerun with `--online` (approval `net_build`). Prints only
  the surefire summary line(s) and the first failure (≤ 40 lines). Warn when a test file contains
  `@Nested` (surefire default excludes skip nested classes).
- `git_safe.sh` — `branch-check` (current branch matches `branch_pattern`, never base/development/
  production); `commit --message-file F -- <paths...>` (each path must be in the active manifest
  allowlist or explicitly listed; rejects message lines matching `attribution_patterns`; uses
  `git add -- <paths>` then `git commit -F F`; prints staged list); `push` (requires granted `push`
  approval, consumes it; `git push -u origin <current-branch>`; never `--force`); `status`.

## 6. Skills (frontmatter `name`, `description` ≤ 30 words; body ≤ 120 lines)

- `migrate` — entry. Subcommands in prose: `inventory`, `start <service> <endpoint>`, `status`,
  `resume`, `next`. Drives phases, calls other skills/agents, states the approval moments.
- `analyze` — trace legacy (via `legacy-tracer` agent), produce behavior sheet (template), live
  schema mapping (`introspect.py`), security context (app key rule, RLS, node permissions),
  write-path decision (load `references/write-paths.md` only when the endpoint writes), feasibility
  report; propose scope (`ledger.py propose-scope`).
- `implement` — conventions per service style, adapter rule, DTO rules, documents, controller
  switch, tests; uses `check_variables.py` before finishing.
- `validate` — layers (compile → check_variables → unit tests → replay → edge cases → regression),
  evidence levels (legacy endpoint > read-only harness > emulated SQL baseline), sampling, NULL-safe
  compare; delegates replay to `parity-runner`.
- `report-and-pr` — frontmatter `disable-model-invocation: true`. Final report + PR body from the
  ledger (evidence, approvals, deviations, ASSUMPTIONs listed as open), `git_safe.sh commit/push`.

## 7. Agents (frontmatter: name, description, tools, model)

- `legacy-tracer` — tools: Read, Grep, Glob, Bash (read-only use); reads large classes in slices
  (grep for method, Read with offset/limit ≤ 150 lines); returns behavior sheet ≤ 2 KB per
  template; never edits.
- `parity-runner` — tools: Bash, Read; runs `gql_replay.py`/`sql_readonly.py` only (approval-gated);
  returns pass/fail table + ≤ 5 diffs.
- `migration-reviewer` — tools: Read, Grep, Glob; FIRST re-derives 3 randomly chosen behaviours from
  legacy code without reading the behavior sheet, THEN compares the diff against the sheet, hard
  rules, pitfalls and the manifest; returns findings list; never edits.

## 8. Verified facts to encode (references/ and skills)

Architecture: Spring Boot BFF services call `database-service` (JPA) via `GenericWebClientService`
(`backend/shared/spring-services-core/.../core/service/GenericWebClientService.java`); migration
moves each endpoint to PostGraphile V5 via `.graphql` documents in
`src/main/resources/graphql-documents/`, executed by `PostgraphileClientService.executeQueryByDocumentName`
or `PostgraphileHelper.executeGraphQl(client, interceptor, appId, DOC, request, Resp.class)`
(`backend/shared/postgraphile-client-common/`). `ExecutableOnlyDocumentSource` strips schema type
definitions from documents. GraphQL DTOs are hand-written Lombok classes (codegen plugin commented
out in poms). The REST contract lives in shared modules: OpenAPI `*-apis.yml`, generated interfaces
committed as source (`objectives-frontend-common/.../dto/api/RequestsModuleV1Api.java`, `@Generated`
by openapi-generator), and `dto/model/*`; controllers `implements` the interface and `@Override`.

Production state (origin/production-baseline, 2026-12-07): services with 0 database-service calls:
authentication, aws-s3, cds, chat, opportunity, orders, timesheet, users, website. Remaining in
scope: objectives (~32 controller routes to legacy `requestModuleService` + `requestModuleFilterService`
partial), requests (4 `getDatabaseServiceUrl` calls in `RequestModuleV1ApiService`), excel-service (2).
Backlog must be computed from controller routing, not raw call counts (migrated endpoints keep
legacy methods).

Two styles: in-place rewrite of the service class (orders, timesheet, opportunity, requests) vs
parallel `*GraphqlService` + one-line controller switch with legacy method kept (objectives). Each
service has its own `<service>.app.id` property. Some use `PostgraphileHelper` (website, chat,
users), others the client directly.

Legacy quirks: `GenericWebClientService` get/post use `exchangeToMono` and ignore HTTP status;
database-service error bodies decode into the response DTO with unknown fields ignored → legacy
returns 200 with null fields, NPE→500 when mapping null page fields, 502 where a decode fails. A
migration must reproduce, not fix. **Adapter rule**: replace each database-service call with a
private method returning the same legacy DTO (empty DTO on GraphQL `BusinessException`, transport
errors propagate) so downstream legacy code is copied unchanged. database-service runs with
`TimeZone.setDefault(UTC)`; SimpleDateFormat output is UTC with the JVM default locale.

Security: RLS by app trusted key (`app.CURRENT_APP_ID`) → per-table scope 1 (all rows) / 2 (any
valid user) / 3 (per-row lists); default objectives key has scope 1 on core tables. Views owned by
`admin` skip RLS (non-forced tables); `users` is FORCE RLS. `UserContextWebClientFilter` adds the
caller's `X-App-Id` to every WebClient call; passing an appId too duplicates `x-app-id` → RLS 0 rows
→ send `appId = null` when the caller sent `X-App-Id`, else the service key. PostGraphile does not
enforce node (column) permissions. No `x-user-id` → client sends `x-skip-permission: true`.
Partial GraphQL data with errors can count as success → null-check ids. The client throws
`BusinessException` on GraphQL errors (`!response.isValid()`), returns null on empty data.

Schema: committed `postgraphile-v5/schema.graphql` is stale (last updated July; lacks e.g.
`Request.userByOwner` which deployed documents use) → introspect the live schema per env; schema
drift between dev and stage has caused production fixes. Filter plugins (`BigIntFilterPlugin`,
`CastFilterTypesToTextPlugin`) cast id columns to text → `filter:` on ids 5–12 s vs `condition:`
~0.3 s; production docs use `filter:` 393× vs `condition:` 46×. Objectives WebClient read timeout 30 s.
When the schema lacks a filter/orderBy for a field, filter/sort/paginate in Java (fetch-all; note the
volume risk). Replacing a view with base tables can silently change computed values (a
`usage.total_price` column NULL in all 48,275 dev rows shipped as ₹0.00) → read the view definition
and check every computed column.

Writes: `GenericNestedMutationsPlugin` gives one transaction per mutation request (67 production docs
in 8 services use nested writes); limits: self-relation cycles cut, MAX_DEPTH 3, explicit nulls
skipped in nested inputs (root inserts accept explicit null). JPA full-row UPDATE vs PostGraphile
minimal patch fires different `UPDATE OF` triggers. Validate everything before the first write.
`@Transactional` remains only in requests (4).

Patterns from production: CDS uses one document per state variant
(`cds-revoke-access-step-1-{planned-draft|planned-complete|complete}[-wo-actionable]`) instead of
branching in a document; `executeRawQuery` + `DynamicGraphQLParserService` only for dynamic tables
(19 raw vs 43 static calls; the only accepted `Map` responses). Website replaced a view by stitching
base-table documents + Java ("mixed approach"). A Redis query cache with CDC/Kafka invalidation
exists in PostGraphile — never build your own cache. `X-Cache`/`X-Subscription-ID` pass through.

Pitfalls from production fix commits: variable scalar mismatches (`[String!]` vs `[RecordId!]`;
`Long priceInInr` where the server renders a string); variable names not matching DTO fields broke
5 endpoints (PR #1217) — a shared document had 12 call sites (5 broken, 7 healthy) so the fix added
new documents instead of renaming; pagination/random-order parity; null fallbacks; legacy data
backward compatibility. Validation pitfalls: unit tests mock PostGraphile (wiring proof only);
psql `--csv` renders NULL as "" (false mismatches); surefire skips `@Nested` test classes;
full-population replays are slow (7,746 rows ≈ 40 min) — a 300 sample sufficed; `mvn -o` may miss
the surefire JUnit provider.

User rules: port only what legacy does (never add behaviour); ask before ANY database action,
reads included; never print secrets; no AI attribution in commits/PRs; personal branch
`<task-branch>--<name>` with PR into the task branch; commit only files the user chooses; sync
latest base daily; test all endpoints on dev and record every cause before fixing.

## 9. Ownership (who writes what)

- **Builder 1 — guard engine & state**: `plugins/zarthi-migration/hooks/**`, `scripts/zmlib.py`,
  `scripts/ledger.py`, `scripts/approve.py`, `scripts/config_get.py`, `scripts/git_safe.sh`,
  `scripts/run_tests.sh`, `config.example.json`, `tests/test_guard*.py`, `tests/test_ledger*.py`,
  `tests/test_config*.py`, fixtures it needs under `tests/fixtures/guard/`.
- **Builder 2 — analysis & validation scripts**: `scripts/inventory.py`, `scripts/introspect.py`,
  `scripts/check_variables.py`, `scripts/gql_replay.py`, `scripts/sql_readonly.py`,
  `scripts/audit_diff.py`, `tests/test_inventory*.py`, `tests/test_check_variables*.py`,
  `tests/test_sql_readonly*.py`, `tests/test_replay*.py`, `tests/test_audit*.py`, fixtures under
  `tests/fixtures/scripts/`. Builder 2 imports `zmlib` (written by Builder 1): code against the
  interface below and stub-import defensively in tests; Builder 1 must provide exactly these names:
  `load_config() -> dict`, `ledger_root() -> Path`, `endpoint_dir(service, slug) -> Path`,
  `active_endpoint() -> tuple[str,str] | None`, `read_manifest(service, slug) -> dict`,
  `append_event(**fields)`, `require_approval(cls, env=None, action_hash=None, consume=False) -> dict`
  (raises `ApprovalMissing`), `ApprovalMissing`, `read_secret(service, prop) -> str`,
  `classify_path(rel_path, manifest=None) -> tuple[str tier, str rule]`, `slugify(endpoint) -> str`,
  `repo_rel(path) -> str`, `EXIT_OK, EXIT_FINDINGS, EXIT_USAGE, EXIT_ENV, EXIT_NET_BUILD, EXIT_APPROVAL`.
- **Builder 3 — knowledge layer & packaging**: `.claude-plugin/marketplace.json`,
  `plugins/zarthi-migration/.claude-plugin/plugin.json`, `skills/**`, `agents/**`, `references/**`,
  `README.md`, `CHANGELOG.md`.
