# Zarthi Migration Plugin for Claude Code

**Version 0.8.0** · Claude Code plugin · Python standard library only

A guarded, step-by-step workflow for moving Zarthi backend endpoints off `database-service`
(JPA, called over HTTP through `GenericWebClientService`) and onto **PostGraphile V5** `.graphql`
documents. Claude does the tracing, mapping and coding; the plugin makes sure each step is
**evidence-based, approved by you, inside an agreed file scope, and checked against the legacy
behaviour** before anything is committed.

---

## Contents

1. [What it does](#what-it-does)
2. [Why it exists](#why-it-exists)
3. [How it works](#how-it-works)
4. [Requirements](#requirements)
5. [Quick setup with an IDE agent (copy–paste prompt)](#quick-setup-with-an-ide-agent-copypaste-prompt)
6. [Manual installation](#manual-installation)
7. [Configuration](#configuration)
8. [Your first migration, step by step](#your-first-migration-step-by-step)
9. [Starting from a database function (no REST endpoint needed)](#starting-from-a-database-function-no-rest-endpoint-needed)
10. [Write endpoints and mutations](#write-endpoints-and-mutations)
11. [Commands and skills](#commands-and-skills)
12. [Phases](#phases)
13. [Approvals](#approvals)
14. [Guardrails: what Claude may and may not do](#guardrails-what-claude-may-and-may-not-do)
15. [Scripts reference](#scripts-reference)
16. [Where state is kept](#where-state-is-kept)
17. [Validation and evidence](#validation-and-evidence)
18. [Troubleshooting](#troubleshooting)
19. [Security notes](#security-notes)
20. [Token cost](#token-cost)
21. [Known limits](#known-limits)
22. [Updating and uninstalling](#updating-and-uninstalling)
23. [Development](#development)
24. [Pilot results](#pilot-results)

---

## What it does

- **Finds the backlog.** Lists every in-scope controller route still on a legacy database-service
  bean, and flags routes already being migrated on other branches or open PRs, so two people don't
  migrate the same endpoint.
- **Traces the legacy behaviour.** A read-only agent writes a *behaviour sheet*: inputs, database
  calls, null handling, ordering, formats and error quirks, each with a `file:line` citation.
- **Maps it to the live schema.** Introspects the real PostGraphile schema (the committed
  `schema.graphql` is stale) and picks tables, relations and `condition:` over slow `filter:`.
- **Implements within a scope you approve.** New documents, Lombok DTOs, service methods, the
  controller switch and tests. Edits outside the scope stop and ask.
- **Proves parity.** Replays the new queries read-only on dev and compares them with a legacy
  baseline, NULL-safe and keyed by id.
- **Gets an independent review.** A separate reviewer agent re-derives legacy behaviour on its own
  before checking the diff.
- **Prepares the PR.** Report and PR body built from the recorded evidence; commits only the files
  you choose, with no AI attribution; push needs your approval.

## Why it exists

Every rule in this plugin comes from a real incident during earlier migrations:

| What went wrong before | What the plugin does now |
|---|---|
| A computed column (`total_price`) was NULL in every row after replacing a view → ₹0.00 shipped | The view definition is read and every computed column is checked |
| GraphQL variable names didn't match the Java DTO → 5 endpoints broken after merge | `check_variables.py` compares document variables, DTO fields and live schema types |
| `filter:` on id columns is cast to text → 5–12 s per query | Lint suggests `condition:` (~0.3 s) |
| Passing an app key while the WebClient filter also adds one → duplicate `x-app-id`, RLS returns 0 rows | App-key rule enforced in the implement step |
| Two people migrated the same endpoints | Inventory scans other branches and open PRs |
| Unit tests (mocked) passed while real documents failed | Live read-only replay against a legacy baseline is required |
| Secrets showing up in tool output | Hooks block reads of secret files; scripts read keys themselves and never print them |

## How it works

```
 /zarthi-migration:migrate inventory
          │   backlog from controller routing + work in flight elsewhere
          ▼
 start <service> "<METHOD path>"     ──► ledger entry (phase: planned)
          │
          ▼
 analyze ─ legacy-tracer agent ─► behaviour sheet            (phase: traced)
          ├ live schema introspection        ◄── you: approve net_read
          ├ security + write-path decisions
          ├ feasibility report + scope proposal ◄── you: approve scope
          └ REST writes: capture legacy HTTP and DB evidence ◄── you: approve endpoint_write
          ▼
 implement ─ documents, DTOs, service, controller switch, tests
          └ check_variables + audit_diff must pass               (phase: implemented)
          ▼
 validate ─ compile → unit tests → read-only replay vs legacy ◄── you: approve db_read
          └ REST writes: capture migrated HTTP and DB evidence, then compare (phase: validated:endpoint-parity)
          ▼
 migration-reviewer agent (independent)                           (phase: reviewed)
          ▼
 /zarthi-migration:report-and-pr   (you start it) ◄── you: approve push   (phase: pr)
```

The plugin has four kinds of parts, and only the last two **enforce** anything:

| Part | What it is | Enforces? |
|---|---|---|
| **Skills** (5) | Step-by-step instructions Claude follows: `migrate`, `analyze`, `implement`, `validate`, `report-and-pr` | No, guidance |
| **Agents** (3) | `legacy-tracer` (read-only), `parity-runner`, `migration-reviewer` (read-only, independent) | No, focused workers |
| **Hooks** (6) | Run on every tool call: guard edits, shell commands and reads; record approvals; audit at stop | **Yes** |
| **Scripts** (12) | Do the deterministic work and own all state changes: ledger, approvals, inventory, checks, replays, git | **Yes** |

The guards only act when Claude is working inside the configured `zarthi-app` folder. Other
projects are not affected.

## Requirements

| Tool / access | Why the plugin needs it | Check | Install (macOS / Linux / Windows) |
|---|---|---|---|
| **Claude Code** (CLI, desktop or IDE extension) | Runs the plugin | `claude --version` | <https://claude.com/claude-code> |
| **git** | Inventory, diffs, branch checks | `git --version` | `brew install git` / `sudo apt install git` / `winget install Git.Git` |
| **Python 3.10+** | All scripts and hooks (standard library only) | `python3 --version` | `brew install python` / `sudo apt install python3` / `winget install Python.Python.3.12` |
| **PostgreSQL client (`psql`)** | Read-only SQL baselines for validation | `psql --version` | `brew install libpq && brew link --force libpq` / `sudo apt install postgresql-client` / `winget install PostgreSQL.PostgreSQL` |
| **GitHub CLI (`gh`)** | Open-PR scan for work in flight; creating the PR | `gh --version` and `gh auth status` | `brew install gh` / see <https://github.com/cli/cli#installation> / `winget install GitHub.cli`, then `gh auth login` |
| **JDK 21 + Maven 3.9** | Compiling and testing the backend (`run_tests.sh`) | `java -version`, `mvn -v` | `brew install openjdk@21 maven` / `sudo apt install openjdk-21-jdk maven` / `winget install Microsoft.OpenJDK.21` + Maven |
| **`~/.pgpass` entry** for the dev DB | psql reads the password from it; the plugin never sees it | file exists, mode `600` | one line: `host:5432:dbname:user:password`, then `chmod 600 ~/.pgpass` |
| **VPN** to the dev network | The dev database is only reachable over VPN | `nc -z <db-host> 5432` | your team's VPN client (see [Troubleshooting](#troubleshooting) for the MTU fix) |
| A local **zarthi-app** clone | The code being migrated | `git -C <path> status` | `git clone` from the team repository |

`gh` must be signed in with an account that can read the Zarthi repository
(`gh auth status` shows the active account; switch with `gh auth switch`).

## Quick setup with an IDE agent (copy–paste prompt)

Paste the prompt below into Claude Code (terminal, VS Code or JetBrains) **opened in any folder**.
It checks your tools, tells you how to install what's missing, installs the plugin and helps you
write the config. It asks before installing anything and never prints secrets.

Replace `<PLUGIN_REPO>` with this repository's local path or git URL, and `<ZARTHI_APP>` with the
absolute path of your zarthi-app clone.

````text
Set up the "zarthi-migration" Claude Code plugin for me. Follow these steps in order and report
each result in one line. Ask me before installing or changing anything on my machine. Never print
the contents of ~/.pgpass, application*.yml/yaml files, tokens or keys.

1. Check these tools and show a table (tool | found? | version | needed for):
   claude --version; git --version; python3 --version (need 3.10+); psql --version;
   gh --version; gh auth status (show only the account name and whether it is active);
   java -version (need 21); mvn -v (need 3.9+).
   Also check, WITHOUT printing contents: does ~/.pgpass exist, and is its mode 600?
   For every missing or too-old tool, give me the exact install command for my OS
   (macOS: Homebrew, Linux: apt, Windows: winget) and wait for me to confirm before running it.
   For psql on macOS use: brew install libpq && brew link --force libpq.
   If gh is not signed in, tell me to run: gh auth login (I will do it myself).
   If ~/.pgpass is missing, explain the one-line format host:port:dbname:user:password and that I
   must create it myself and run chmod 600 ~/.pgpass.

2. Install the plugin:
   claude plugin marketplace add <PLUGIN_REPO>
   claude plugin install zarthi-migration@zarthi-migration-marketplace
   Then run: claude plugin details zarthi-migration@zarthi-migration-marketplace
   and show me the skills, agents and hooks it reports.

3. Create the config:
   - Tell me to start a NEW Claude Code session once, so the plugin's SessionStart hook runs and
     writes its data-dir pointer to ~/.zarthi-migration/data-dir.txt.
   - Read that pointer to find the plugin data folder (or use $CLAUDE_PLUGIN_DATA if set).
   - Copy plugins/zarthi-migration/config.example.json from the plugin to <data folder>/config.json.
   - Ask me for each value and fill it in: app_repo = <ZARTHI_APP>; envs.dev.db host, port,
     dbname and user (no password); dev_user_uuid (optional). Keep every other default.
   - Validate the JSON and show me the final file.

4. Verify:
   - git -C <ZARTHI_APP> fetch origin   (read-only sync)
   - In a new session opened in <ZARTHI_APP>, the plugin adds a one-line "zarthi-migration:"
     status (repo, branch, ahead/behind, active endpoint, pending approvals) to the context.
   - Run: python3 -I <plugin>/scripts/inventory.py --service objectives
     and show me the summary line per service.
   Do NOT connect to any database and do NOT call any GraphQL endpoint during setup.

5. Finish with a short checklist of anything still missing and what I should do next.
````

## Manual installation

1. **Add the marketplace and install** (in Claude Code, or as shell commands):

   ```text
   /plugin marketplace add <path-or-git-url-of-this-repo>
   /plugin install zarthi-migration@zarthi-migration-marketplace
   ```
   ```bash
   claude plugin marketplace add <path-or-git-url-of-this-repo>
   claude plugin install zarthi-migration@zarthi-migration-marketplace
   ```
2. **Start a new session.** The SessionStart hook writes the plugin's data-folder path to
   `~/.zarthi-migration/data-dir.txt` and warns that no config exists yet.
3. **Create the config:** copy `plugins/zarthi-migration/config.example.json` to
   `<data folder>/config.json` (the folder named in `data-dir.txt`; usually
   `~/.claude/plugins/data/<plugin-id>/`) and fill it in ([Configuration](#configuration)).
4. **Check it works:** open a session in your zarthi-app folder. Claude receives a one-line status
   such as
   `zarthi-migration: zarthi-app on <branch> (ahead 0/behind 0); no active endpoint; 0 pending approval(s).`
   Ask Claude "what did the zarthi-migration session status say?" if you want to see it.

## Configuration

`config.json` lives in the plugin data folder (override with the `ZMIG_CONFIG` environment
variable). It holds **no secrets**.

| Key | Meaning | Example |
|---|---|---|
| `app_repo` | Absolute path to your zarthi-app clone. Guards act only inside it | `/Users/you/zarthi-app` |
| `base_ref` | What counts as "already migrated" | `origin/production-baseline` |
| `scan_refs`, `task_branch_globs` | Other refs scanned for work in flight | `origin/development`, `origin/modernization/task-*` |
| `branch_pattern` | Branches `git_safe.sh` will commit on | `^modernization/task-[0-9]+/.+--[a-z0-9-]+$` |
| `in_scope_services` / `excluded_services` | What the backlog covers | `objectives, requests, excel-service` / Teams, Zoho, Kafka |
| `services.<svc>.style` | `parallel` (new `*GraphqlService`, legacy kept) or `in-place` (adapter methods) | `parallel` for objectives |
| `services.<svc>.legacy_beans` | Controller fields that mean "still legacy" | `requestModuleService`, … |
| `services.<svc>.app_id_property` | Where the service's app key lives in its `application.yaml` | `objectives.app.id` |
| `envs.dev.graphql_url` | PostGraphile endpoint used for introspection and replays | `https://api.dev.zarthi.com/graphql` |
| `envs.dev.db` | Host, port, dbname, user for `psql` (password comes from `~/.pgpass`) | — |
| `dev_user_uuid` | Optional `x-user-id` for replays; empty sends `x-skip-permission: true` | — |
| `attribution_patterns` | Lines rejected in commit messages | `Co-Authored-By`, `Claude`, … |
| `approval_ttl_minutes` | Lifetime of batch approvals | `240` |
| `live_mutation_validation` | Level 3 live mutation tests: `enabled` (default `false`), `allowed_envs` (`["dev"]`), `allowed_hosts`, `denied_field_patterns` | off |
| `endpoint_parity` | REST write capture: `enabled` (default `false`), named `targets`, `allowed_hosts`, selected response headers and optional auth environment variable | off |
| `sample_size` | Rows compared per replay | `300` |

**Secrets never go in the config.** The DB password is read by `psql` from `~/.pgpass`. The app
trusted key is read at run time from the service's `application.yaml` by the scripts and is never
printed, logged or passed on a command line.

## Your first migration, step by step

1. **Sync and pick an endpoint**
   ```text
   /zarthi-migration:migrate inventory
   ```
   Shows per service: `legacy` (still to migrate), `migrated`, `in-progress` (already migrated on
   someone's branch or PR) and `proxied-elsewhere` (forwards to another service). Choose a `legacy`
   endpoint that's assigned to you.
2. **Create your personal branch** from the task branch, e.g.
   `modernization/task-245/db-migration-request-module-service--yourname` (you create it; Claude
   can't switch branches).
3. **Start**
   ```text
   /zarthi-migration:migrate start objectives "GET /module/objective/meeting-details/{id}/v0.0.1"
   ```
4. **Analyze.** Claude runs the tracer, then asks for `net_read` to introspect the live schema. It
   ends with a feasibility verdict and a scope proposal, for example:
   *"Allowed: `objective-meeting-details.graphql`, DTOs under `dto/graphql/meeting/**`, new methods
   in `RequestModuleGraphqlService`, the controller switch. Type `approve 47f7ef51`."*
   Decide any proposed deviations (for example a different row order) at this point.
5. **Implement.** Claude writes the code inside the scope, then runs `check_variables` and
   `audit_diff`. Both must pass.
6. **Validate.** Claude asks for `db_read`, replays the new queries on dev and compares them with
   the legacy baseline.
7. **Review.** The reviewer agent reports findings. Major findings mean fix or decide, then repeat.
8. **PR.** You run `/zarthi-migration:report-and-pr`. Claude writes the report and PR body,
   commits only the manifest's files, and asks for `push` approval.

At any time: `/zarthi-migration:migrate status` (where am I), `resume` (continue after a break),
`next` (do exactly one step).

## Starting from a database function (no REST endpoint needed)

A function may be reached through another service's internal code, an event consumer, a scheduled
job, or several entry points at once. The REST endpoint is **optional**.

```text
/zarthi-migration:migrate start objectives --function app_roles_request_work
```

Other starts: `--signature`, `--gql-field`, `--document`, `--method objectives:Class#method`,
`--csv tasks.csv --row 3` (column `function`; optional `signature`, `service`, `assignee`, `task`).
Backlog per function: `inventory.py --function F` or `--functions-csv FILE`.

| status | meaning | `start --function` |
|---|---|---|
| `legacy` | called through database-service or raw SQL | yes |
| `function-backed` | called through its PostGraphile function field: transport moved, **logic still in PostgreSQL** | yes |
| `partial` | paths differ (e.g. one legacy, one function-backed) | yes |
| `migrated` | only data/CRUD fields are used | no |
| `not-referenced` | no Java or document reference: reimplemented, or called from SQL/triggers/frontend — check | ask |
| `unknown` | no live path (all possibly dead or unresolved) | ask |

Function fields are detected exactly for the function you start from, and by naming
(`function_field_patterns`, default `^app[A-Z]`) for other documents. CRUD names (`allX`,
`createX`, `xById`, …) never count as functions, and a field that matches neither stays `migrated`.

`trace_callers.py` builds the **invocation map**: every path from the function up to its entry
point, across services (linked exactly through the generated `PATH_` constants), with the entry kind
(`rest-endpoint`, `service-to-service`, `event-consumer`, `scheduled-job`, `background-worker`,
`unknown`, …), the access mechanism per path (PostGraphile or database-service), and paths that look
dead (kept legacy methods nobody calls). Example on real code:

```text
app_roles_request_work → RequestsRepository#requestWork → DatabaseRequestsModuleV1ApiService#requestToWork
  → PUT /database/module/objective/request-work/v0.0.1 → objectives RequestModuleService#requestWork
  → PUT /module/objective/request-work/v0.0.1 (rest-endpoint)
```

You choose which paths this migration changes (`set-path-scope`); the rest are recorded as
remaining legacy. Unknown paths are reported with the missing evidence, never invented.

**Keep the function or move it to Java?** For a unit that uses a database function, this is your
decision: `ledger.py decide-strategy keep-function|reimplement-java --rationale "…"` (needs your
`approve <id>`). Claude prepares the function's anatomy (validations, lookups, writes, nested
functions, `SECURITY DEFINER`, triggers) and a comparison (KT-doc fit, atomicity, RLS, error text,
other callers). The unit cannot reach `mapped` until you decide. Details:
`plugins/zarthi-migration/references/function-centric.md`.

## Write endpoints and mutations

A REST write migration starts by capturing the real legacy HTTP response for each scenario.
After implementation, run the migrated endpoint against an equivalent fixture set. The plugin
compares the status, selected headers, full response and database changes, including nested
function and trigger effects. The ledger records the capture and report hashes. A passing
comparison is required for `validated:endpoint-parity` on the current commit and in-scope working tree.

Both captures use `endpoint_parity.py`, which is disabled by default. Each call needs its own
`endpoint_write` grant, a controlled fixture set, a reversible cleanup plan and `db_read` for
snapshots. The plugin records fixture use before making one HTTP call and prints the cleanup plan
for you to apply. See [Endpoint parity](plugins/zarthi-migration/references/endpoint-parity.md).

Static checks and unit tests are required for writes. Direct GraphQL mutation tests remain
available through `gql_mutation_test.py` on approved dev targets with a separate `write_test`
grant. See [Mutation validation](plugins/zarthi-migration/references/mutation-validation.md).

## Commands and skills

| Skill | Started by | Purpose |
|---|---|---|
| `migrate` | you or Claude | Entry point: `inventory`, `start`, `status`, `resume`, `next`; drives the phases |
| `analyze` | Claude (from `migrate`) | Trace, live mapping, security, test-setup check, feasibility, scope proposal |
| `implement` | Claude | Documents, DTOs, service code, controller switch, tests, checks |
| `validate` | Claude | Compile, variable check, unit tests, replay, edge cases, regression |
| `report-and-pr` | **you only** (`/zarthi-migration:report-and-pr`) | Final report, PR body, commit, push |

| Agent | Model | Role |
|---|---|---|
| `legacy-tracer` | Sonnet | Reads legacy code in slices; returns the behaviour sheet (≤ 2 KB); never edits |
| `parity-runner` | Sonnet | Runs approved replays; returns a pass/fail table and up to 5 diffs |
| `migration-reviewer` | Opus | Re-derives 3 legacy behaviours first, then checks the diff; never edits |

## Phases

Only `ledger.py set-phase` moves an endpoint, and it checks a gate each time.

| Phase | Gate checked by the script |
|---|---|
| `planned` | — |
| `traced` | behaviour sheet attached; non-endpoint units also need an invocation map |
| `mapped` | feasibility and scope complete. Function units need a strategy, invocation map and explicit path scope. REST writes need legacy baselines or a recorded waiver |
| `validated:parity-waived` | lead decision recorded, clean audit, static checks and unit tests. Mixed units also need read replay. Live parity remains unverified |
| `implemented` | `audit_diff` clean (no file outside the scope) |
| `validated` | query units: a passing live replay **and** unit tests (or an approved `tests waived` deviation) |
| `validated:endpoint-parity` | REST writes: static checks, unit tests and a passing endpoint comparison for every scenario on the current commit. Mixed units also need read replay |
| `validated:unit-only` | Unit tests and a reason. For writes with approved non-REST deviation, also static checks and read replay if mixed |
| `validated:dev-mutation` | Writes with approved non-REST deviation: static checks, unit tests and a passing direct dev mutation. Mixed units also need read replay |
| `reviewed` | review evidence recorded |
| `pr` | phase `reviewed` |
| `done` | you confirm the merge |
| `closed:no-change` | separate end state for a keep-function unit whose in-scope paths already call the function through PostGraphile: your approved strategy and architecture exception, a complete invocation map, an explicit path scope and verified no-change evidence. Reported as **PostgreSQL-backed (approved exception)**, never as Java-migrated; no endpoint baseline needed |

All validated phases, `reviewed` and `pr` also need every deviation decided. Side states from any
phase: `hold:decision` (needs your call), `blocked:db` (environment down), `blocked:approval-required`,
`blocked:cleanup-not-defined`, `failed`, `rejected`, `superseded` (someone else merged it first).

## Approvals

Claude can **request** an approval; only **you** can grant it. Each request prints an id.

- **In chat:** review a group with `ledger.py approval-plan <id> <id>`. Send `approve <id> <id>`
  or one approval command per line. Existing grants for dev reads are reused.
- **In your own terminal:** `python3 <plugin>/scripts/approve.py grant <id>` (also `list`, `deny`,
  `revoke`). Use a real terminal window (VS Code's terminal or Terminal.app), not Claude's `!`
  shell. It asks you to **retype the id** and records nothing until you do.

| Class | Covers | Lasts |
|---|---|---|
| `scope` | The plan and the files Claude may edit; deviation decisions | one use |
| `net_read` | GraphQL introspection and read-only replays, one endpoint + env | 4 h (batch) |
| `db_read` | Read-only SQL via `sql_readonly.py`, one endpoint + env | 4 h (batch) |
| `net_build` | `run_tests.sh --online` (public Maven artifacts) | 4 h |
| `contract_edit`, `shared_client_edit`, `infra_edit`, `db_object_edit` | One exact edit to a protected file | one use |
| `push` | One `git_safe.sh push` | one use |
| `write_test` | One direct GraphQL mutation with a recorded cleanup plan | one use |
| `endpoint_write` | One HTTP capture of a legacy or migrated REST write according to the displayed plan | one use |

Typical endpoint: about four approvals (`net_read`, `scope`, `db_read`, `push`).

## Guardrails: what Claude may and may not do

**Allowed without asking** (when listed in the endpoint's approved scope):
- the new GraphQL document(s) under `graphql-documents/`
- request and response DTOs under the scoped `dto/graphql/<feature>/` folder
- new methods in the scoped service class (existing methods only if listed)
- the one-line controller switch (no new status codes, exceptions or branches; ≤ 5 lines)
- tests under `src/test/**`

**Asks you first:**

| Area | Paths |
|---|---|
| API contract | `backend/shared/**/dto/api/**`, `backend/shared/**/dto/model/**`, `*-apis.yml` |
| Shared client | `GenericWebClientService`, `UserContextWebClientFilter`, `WebClientConfig`, `postgraphile-client-common/**`, `spring-services-core/**` |
| Infrastructure | `postgraphile-v5/**`, `pom.xml`, `application*.yml/yaml/properties`, Jenkinsfile, Dockerfile, `.github/**`, k8s, helm |
| Database objects | `*.sql`, migrations, functions, policies |
| Other | a shared GraphQL document used by more than one call site; removing a public method; any file outside the scope |

**Always blocked:**

| Blocked | Why |
|---|---|
| Reading `application*.yml`, `.env*`, `~/.pgpass`, `*.pem`, `.git/config`, `.netrc`, `~/.m2/settings.xml`, gh hosts | They hold secrets; `config_get.py` returns config with secrets redacted |
| `git show` / `git log -p` / `git diff` without a path filter | Old diffs can contain the app key |
| `psql`, `curl`, `wget`, `ssh`, `docker`, `kubectl`, direct `mvn` | DB, network and builds go through approval-gated scripts |
| `spring-boot:run`, `java -jar` | A local service writes to the shared dev database |
| `;`, `&&`, `\|`, `>`, `$(`, backticks, `sed -i`, `cp`, `mv`, `python -c` | One plain command per call; file writes only via Edit/Write |
| Direct `git commit/push/reset/checkout/…` | `git_safe.sh` enforces your branch, chosen files, no attribution, approved push |
| Claude running `approve.py`, editing the ledger, the plugin or `.claude/settings*` | Claude must never grant itself approvals or change its own guards |
| GraphQL mutations during replays | Replays must not change shared data |

## Scripts reference

All scripts live in `plugins/zarthi-migration/scripts/` and run as `python3 -I <path> …`.
Exit codes: `0` ok · `1` findings · `2` usage · `75` environment unavailable · `76` needs network for
build · `77` approval missing.

| Script | Purpose | Approval |
|---|---|---|
| `inventory.py` | Backlog from controller routing; work in flight on other refs/PRs (`--allow-in-progress` for pilots only); `--function` / `--functions-csv` for a function backlog | — |
| `trace_callers.py` | Invocation map from any start (function, field, document, method, endpoint): paths, entry kinds, mechanisms, services, possibly-dead paths | — |
| `check_mutation.py` | Level 1 static checks for mutation documents and response-DTO mapping | — |
| `endpoint_parity.py` | Plan and capture REST write requests, compare responses and database changes, and verify fixture reset | `endpoint_write` + `db_read` for capture |
| `gql_mutation_test.py` | Level 3 live dev mutation: `--plan`, then `--execute` (disabled by default, main session only) | single-use `write_test` + `db_read` |
| `db_objects.py` | Read-only catalog: functions (volatility, writes, GraphQL exposure), definitions (secrets redacted), triggers, RLS policies | `db_read` |
| `ledger.py` | Endpoint state: `init`, `activate`, `status`, `set-phase`, `add-evidence`, `attach`, `add-deviation`, `propose-scope`, `apply-scope`, `request-approval`, `resume` | scope changes need `scope` |
| `introspect.py` | Live schema per env, cached; compact by default, `--full`, `--diff-env` | `net_read` |
| `check_variables.py` | Document variables vs DTO fields vs live schema types; `filter:` → `condition:` lint; call-site counts | — |
| `gql_replay.py` | Read-only replay and comparison; `--compare-sql`, `--expect`, batch `--vars-list`, `--explode`, `--project`, composite `--id-field` | `net_read` (+ `db_read` with SQL) |
| `sql_readonly.py` | One `SELECT` in a read-only transaction, function allowlist, JSON rows with real NULLs | `db_read` |
| `audit_diff.py` | Every changed file vs the scope and the protected tiers | — |
| `config_get.py` | Config values; `application.yaml` keys with secrets redacted | — |
| `run_tests.sh` | Offline service tests, or build the service JAR with `--package` | `net_build` for `--online` |
| `run_service.py` | Plan or run a packaged active service on loopback | Exact `local_service` grant for launch |
| `git_safe.sh pr-base-check` | Fetch the task parent and verify it is an ancestor of the personal branch | Read-only fetch |
| `git_safe.sh` | `branch-check`, `commit` (scope files only, no attribution), `push` | `push` |
| `approve.py` | **You only**: grant, deny, revoke, list | — |

## Where state is kept

Nothing is written into zarthi-app except the code you approve. Everything else lives in the
plugin data folder, which survives plugin updates:

```
<plugin data folder>/
├── config.json
├── drafts/<service>/<endpoint>/      working files (scope.json, sheet, reports, SQL, diff)
└── ledger/<repo-key>/
    ├── active.json                   the endpoint you are working on
    ├── events.jsonl                  append-only audit log (no secrets)
    ├── approvals/{pending,granted,used,denied,revoked}/
    ├── cache/schema-<env>.json       introspection cache
    └── endpoints/<service>/<endpoint>/
        ├── manifest.json             phase, scope, evidence, deviations, history
        ├── behavior-sheet.md
        ├── evidence/                 replay and check outputs, referenced by sha256
        └── reports/                  feasibility.md, final.md
```

## Validation and evidence

Every claim in the ledger is tagged `VERIFIED` (with a `file:line`, query or evidence hash) or
`ASSUMPTION`. Reports never present an assumption as a fact.

Validation layers, in order: compile → variable check → unit tests → **read-only replay** → edge
cases → regression. Unit tests mock PostGraphile, so they prove wiring only; the replay proves the
data.

Baselines, strongest first:
1. the real legacy endpoint's response for the same input;
2. a read-only harness that runs the legacy path;
3. an emulated SQL baseline (a `SELECT` reproducing the legacy JPA query).

Example bulk replay (one command, keyed comparison of meetings × participants):

```bash
python3 -I <plugin>/scripts/gql_replay.py --env dev --doc <drafts>/all-meetings.graphql \
  --key-path allSystemScheduledMeetings.nodes \
  --explode systemScheduledMeetingsParticipantsByRefMeetingInRecordId.nodes:p \
  --project "inRecordId,p.inRecordId,p.isMandatory,p.userByRefUsersInRecordId.genFullName" \
  --id-field "inRecordId,p.inRecordId" --compare-sql @<drafts>/legacy-participants.sql
```

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| No `zarthi-migration` line at session start | Plugin not installed or not enabled (`claude plugin details zarthi-migration@zarthi-migration-marketplace`), or the session isn't inside `app_repo` |
| "no config … guards are inactive" | Create `<data folder>/config.json` ([Configuration](#configuration)) |
| `approve.py` ran but `ledger.py status` still shows *pending* | You didn't retype the id at the prompt, or ran it through Claude instead of your own terminal |
| A script exits `77` | The approval is missing or expired (4 h). Request it again and approve |
| Auto mode blocks a database or GraphQL script | Auto mode's own safety check doesn't see your terminal grant. Allow the plugin script in your permission settings, or switch out of auto mode for that step |
| `sql_readonly.py`: `timeout expired` with the VPN on | TCP may connect while the TLS handshake is dropped (tunnel MTU). Find the interface with `route -n get <db-ip>`, then `sudo ifconfig <utunN> mtu 1200` (1380 wasn't enough in pilot 1). The VPN resets it on every reconnect |
| `sql_readonly.py`: `no pg_hba.conf entry … no encryption` | Expected only when TLS is disabled; the server requires TLS |
| Inventory: "open-PR scan skipped: Could not resolve to a Repository" | `gh` is signed in with an account that can't see the repo: `gh auth status`, then `gh auth switch` |
| Inventory misses recent work | It only sees fetched refs: run `git fetch origin` first |
| `run_tests.sh` exits `76` | A Maven artifact isn't cached; request `net_build` and rerun with `--online` |
| A service has no test setup | `analyze` asks up front: approve a test-scoped dependency in `pom.xml` (`infra_edit`) or waive tests with an approved deviation |
| Hook denied an action | Read the reason; it names the allowed route (a script, an approval or a scope proposal). Don't retry in another form |

## Security notes

- Secrets stay out of the model's context: blocked reads, redacted config, keys read only inside
  scripts and passed to `psql` over stdin, scrubbed from error text, never in `events.jsonl`.
- Approvals are granted only through your own prompt (a `UserPromptSubmit` hook) or your own
  terminal. Claude can't run `approve.py` or edit approval files.
- Known issues in zarthi-app itself (outside this plugin; raise them with the codebase owners): the
  objectives trusted app key is committed in `application.yaml`, and `PostgraphileHelper` plus the
  client implementation log the `x-app-id` value at INFO level.

## Token cost

- Skills load only when used; reference files load on demand; only `hard-rules.md` (≤ 30 lines) is
  read every session.
- Tracing and replays run in agents with capped output (behaviour sheet ≤ 2 KB, ≤ 5 diffs); the
  reviewer targets ≤ 60k tokens using a legacy file map.
- Scripts print short summaries (`--json` / `--verbose` when needed); introspection is compact by
  default.
- Large classes are read in slices (search, then ≤ 150 lines at a time).

## Known limits

- Hooks enforce scope and process, not correctness. Behavioural equivalence comes from replays and
  review.
- Disabling the plugin or using bypass permission modes removes or weakens the guards; the scripts
  still re-check approvals.
- The Java method-level diff is a heuristic; files it can't parse fall back to "ask".
- REST write tests rely on the declared server commit, equivalent fixtures and snapshot SQL that
  covers all changed tables. The user applies any cleanup and can verify the reset with the plugin.
- Accuracy so far comes from one read-only pilot; more pilots (a write endpoint, an in-place service)
  are planned.

## Updating and uninstalling

```bash
claude plugin marketplace update zarthi-migration-marketplace     # pull the latest version
claude plugin uninstall zarthi-migration@zarthi-migration-marketplace --keep-data
```

Always uninstall with `--keep-data`: without it the data folder (config, ledger, approvals, audit
log) is deleted.

## Development

```bash
python3 -m unittest discover -s tests      # 282 tests, standard library only
claude plugin validate .                   # manifest and structure check
```

- `SPEC.md`: the binding design contract (formats, interfaces, exit codes, guard rules).
- `PILOT-REPORT.md`: results and fixes from pilot 1.
- `CHANGELOG.md`: version history.

Guard changes need a test in `tests/test_guard_*.py`; script changes need tests with fakes (no live
database or network in tests).

## Pilot results

Pilot 1 replayed an endpoint already shipped by hand (`GET /module/objective/meeting-details`):

- tracer: 11 of ~14 legacy behaviours correct, 2 flagged as open questions, 0 wrong claims;
- mapping: found a 1-call design (the hand version used 2) via live introspection;
- parity: 39/39 meetings identical to the legacy baseline across all 7 output fields;
- reviewer: 8 findings, 7 valid; 2 exposed plugin gaps, now fixed in 0.2.0.

Details: [PILOT-REPORT.md](PILOT-REPORT.md).
