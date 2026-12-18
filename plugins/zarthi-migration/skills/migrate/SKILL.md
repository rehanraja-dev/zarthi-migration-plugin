---
name: migrate
description: Entry point for migrating a Zarthi legacy database-service endpoint to PostGraphile V5. Subcommands inventory, start, status, resume, next. Drives phases, approvals and the other migration skills.
---

# migrate

Read `${CLAUDE_PLUGIN_ROOT}/references/hard-rules.md` once per session before anything else.

**Script form.** Run every plugin script as one plain command with the exact path, e.g.
`python3 -I ${CLAUDE_PLUGIN_ROOT}/scripts/ledger.py status`. Shell scripts:
`${CLAUDE_PLUGIN_ROOT}/scripts/git_safe.sh ...`, `${CLAUDE_PLUGIN_ROOT}/scripts/run_tests.sh ...`.
Below, `ledger.py X` is short for that full form. No `;`, `&&`, `|`, redirects or `$(`.

**Drafts.** Write working files (scope JSON, sheet, reports, vars, SQL, commit message) to
`${CLAUDE_PLUGIN_DATA}/drafts/<service>/<slug>/`. Never write inside the ledger dir (hooks deny)
or into the app repo outside the manifest. Ledger files change only through `ledger.py`.

## Subcommands

### inventory
1. `git fetch` (sync the base daily).
2. `inventory.py [--service S] [--ref R]`. Show the summary: legacy, migrated, in-progress,
   proxied-elsewhere per service. Backlog comes from controller routing, not raw call counts.
3. Never offer an endpoint marked `in-progress (<ref or PR#/author>)`. Exception, only when the user
   asks for a pilot or replay of shipped work: `inventory.py --ref <pre-migration sha>
   --allow-in-progress` lists it as `legacy` with `replay; migrated on: ...`. Never use it for real work.

### start <service> <input>
Input: a REST endpoint, a DB function (name or signature), a GraphQL field, a document, a service
method, or a task CSV row — see `${CLAUDE_PLUGIN_ROOT}/references/function-centric.md`.
1. `git_safe.sh branch-check`. If it fails, stop: the user creates the personal branch
   `<task-branch>--<name>` (you cannot checkout).
2. Endpoint: `inventory.py --service <service>` must show it `legacy`. Function:
   `inventory.py --function <name>` column `start`: `yes` (`legacy`, `partial`, `function-backed`)
   → continue; `no` (`migrated`: only CRUD fields left) → stop; `ask` (`not-referenced`, `unknown`)
   → tell the user it may be reimplemented or called from SQL/triggers/frontend, check the catalog
   with `db_objects.py` (needs `db_read`) and wait. Never start one being migrated on another branch.
   `function-backed` = already called through its PostGraphile function field, logic still in
   PostgreSQL: it is **not** migrated, and the strategy stays the user's decision.
3. Endpoint: find the route in `dto/api/*Api.java` and the controller `@Override` method, then
   `ledger.py init <service> "<METHOD path>" --controller-file <F> --controller-method <M>`.
   Other inputs: `ledger.py init <service> --function|--gql-field|--document|--method|--csv ...`.
4. Continue with the `analyze` skill (it builds the invocation map).

### status
`ledger.py status` (`--all` for every endpoint). Report phase, pending approvals, open deviations,
ASSUMPTION count. Nothing else.

### resume
`ledger.py resume`. It prints the next step and compares HEAD with the recorded `base_sha`. If HEAD
moved off the base without a recorded reason, or the base is behind upstream, tell the user and wait.
Otherwise continue at the printed step.

### next
Run `resume`, perform exactly one step, and stop at the next approval moment or phase change.

## Phases (strict)
| phase | produced by | gate checked by `ledger.py set-phase` |
|---|---|---|
| planned | start | none |
| traced | analyze | `behavior-sheet.md` exists, non-empty |
| mapped | analyze | scope granted and applied, live mapping and feasibility complete, and a verified legacy baseline for each REST write scenario or a recorded waiver |
| implemented | implement | Fresh audit of the current diff passes |
| validated:parity-waived | validate | Recorded lead decision, clean audit, static checks and unit tests. Mixed units also need read replay. Live parity remains unverified |
| validated | validate | query endpoints only: `replay` VERIFIED + unit tests (or approved waiver) |
| validated:endpoint-parity | validate | REST writes: VERIFIED static checks, unit tests and endpoint comparison for every scenario. Mixed units also need read replay |
| validated:unit-only | validate | Unit tests and a reason. For writes with approved non-REST deviation, also static checks and read replay if mixed |
| validated:dev-mutation | validate | Writes with approved non-REST deviation: VERIFIED static checks, unit tests and direct dev mutation. Mixed units also need read replay |
| reviewed | review step below | evidence kind `review` |
| pr | report-and-pr (user runs `/zarthi-migration:report-and-pr`) | phase `reviewed` |
| done | user confirms merge | none |
| closed:no-change | separate terminal state (not a step above) | approved keep-function strategy + rationale, approved architecture exception, complete invocation map, explicit path scope, every in-scope path already calls the function through PostGraphile, verified no-change evidence, empty scope, parity `exempt-no-change` |

All validated phases, `reviewed` and `pr` also need every deviation decided.

**closed:no-change** (keep-function unit with nothing to change; `references/function-centric.md`):
`ledger.py record-exception --summary "..."` (scope grant) → `ledger.py record-no-change --claim
"..." --source "<file:line>"` (checks the path files are unchanged since base and the scope is empty)
→ `ledger.py set-phase closed:no-change` → `ledger.py closure-report`. It is reported as
"PostgreSQL-backed (approved exception)", never as Java-migrated, and never walks the
mapped → implemented → validated → reviewed → pr phases. No PR (nothing changed).
Side states from any phase: `hold:decision`, `blocked:db`, `blocked:approval-required`,
`blocked:cleanup-not-defined`, `failed`, `rejected`, `superseded`
(`ledger.py set-phase hold:decision --reason "<why>"`). `ledger.py status` shows the operation
(query/mutation/mixed) and the validation level reached.

**Scripts, not the model, record transitions.** You only call `ledger.py set-phase <phase>`; the
script checks the gate and writes history. If it refuses, produce the missing evidence. Never edit
`manifest.json` or work around a gate.

## Review step (validated → reviewed)
1. Write `git diff <base_sha>` output for the changed files to `drafts/.../diff.patch` (Write tool).
   For in-place style, also save each rewritten legacy file from `git show <base_sha>:<file>` to
   `drafts/.../legacy/`.
2. Build the legacy file map from the behavior sheet's `file:line` citations: each legacy file with
   the line range of every method on the path (controller, service, database-service
   controller/service/repository/entity, `GlobalExceptionHandler`). Launch the
   `migration-reviewer` agent with: endpoint id, the `audit_diff.py` warnings, manifest path, behavior sheet path, diff path,
   legacy snapshot dir (if any), `base_sha`, changed files, and that map (keeps it near 60k tokens).
3. Save its findings to `drafts/.../review.md`, then
   `ledger.py add-evidence --kind review --level VERIFIED --claim "review: <n> findings, <m> open" --source "migration-reviewer" --file <review.md>`.
4. Blocker or major findings: fix within scope, rerun `validate`, review again.
5. `ledger.py set-phase reviewed`.

## Approval plans

Reuse valid reads. Group existing approval IDs with `ledger.py approval-plan <ids...>`
so the user can approve a phase in one reply.
1. Plan/scope after analyze (`propose-scope` → grant → `apply-scope <id>`).
2. `net_read` per env before `introspect.py` / `gql_replay.py`.
3. `db_read` per env before the first read. Reuse it for snapshots, fixture preflight and catalog checks.
4. Protected edits (`contract_edit`, `shared_client_edit`, `infra_edit`, `db_object_edit`): the guard
   asks. A migration should almost never need them; explain why first.
5. `net_build` when `run_tests.sh` exits 76.
6. `write_test` before any live dev mutation: single use, for the exact plan printed by
   `gql_mutation_test.py --plan` (`references/mutation-validation.md`). Disabled unless the user
   enabled it in config; never for staging or production.
7. `endpoint_write` for each baseline or migrated HTTP capture. Show the JSON plan, wait for its
   single-use grant, and confirm `db_read` for the before/after snapshots. See
   `${CLAUDE_PLUGIN_ROOT}/references/endpoint-parity.md`.
8. Deviation decisions (`set-deviation <id> approved|rejected` needs `scope`).
9. `push`, after `git_safe.sh pr-base-check` verifies the current task parent.
10. `local_service` for the executable JAR, profile and loopback port if a service launch is needed.

The script prints the id and the exact grant text. Show it verbatim. The user types
`approve <id>` (or `deny <id>`) in chat, or runs `python3 <plugin>/scripts/approve.py grant <id>`
in their own terminal. Then stop. Never type the grant, never run `approve.py`, and never assume a
grant until the hook reports `approval <id> (<class>) granted until <time>`.
Details: `${CLAUDE_PLUGIN_ROOT}/references/approvals.md`.

## Exit codes
`0` ok · `1` findings · `2` usage · `75` env unavailable: report, `set-phase blocked:db --reason`
if DB/VPN, no retry loops · `76` needs `net_build` · `77` approval missing or expired.

## Guard denials
A deny or ask from a hook is a rule, not an obstacle. Read the reason, follow the suggested path
(plugin script, approval, scope proposal). Never retry the same action in another form.
