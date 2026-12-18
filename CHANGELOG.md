# Changelog

## 0.8.1 (code checks on the diff)

- `audit_diff.py` fails on GraphQL documents and `dto/graphql` classes left without a live caller:
  new ones nobody uses, and old ones whose last caller the change removed. Keeping one needs an approved deviation `unused file approved: <path>`.
- `audit_diff.py` warns about `get()` without a presence check, `BusinessException` without an error
  code, and reads of `*_universal` views. The reviewer resolves each warning.
- Fix: the end-of-turn audit now runs in every `validated` phase. It skipped `endpoint-parity`,
  `dev-mutation` and `parity-waived`.
- Example config: added `orders` and `cds`. Existing configs need the same entries added by hand.

## 0.8.0 (migration workflow and validation)

- Group concrete approvals by phase and reuse valid dev read grants. Record a lead-approved
  live parity waiver separately from passed parity.
- Check service readiness and equivalent starting fixtures before the first HTTP capture.
  Review dev table privileges and RLS for restore planning, and record an authorized restore
  owner when reusing writable data.
- Audit the current working diff and support approved local-only tests and test dependencies.
  Package and start a local service with a grant for its exact executable.
- Compare nested fixture IDs, recognize scalar mutation results and trace inline GraphQL
  callers in supported non-Java sources.
- Check the remote task parent before pushing a migration branch.

## 0.7.0 — 2026-12-08 (closed:no-change)

- New terminal state `closed:no-change` for a keep-function unit whose every in-scope path already
  calls the database function through PostGraphile. It is a separate end state, not a shortcut through
  mapped → implemented → validated → reviewed → pr, and stays distinct from `done`, `rejected` and
  `superseded`.
- Gate: user-approved keep-function strategy with rationale; approved architecture exception
  (`ledger.py record-exception`, scope grant); complete invocation map (no unknown/not-referenced
  status, no missing evidence); explicit path scope; no legacy, possibly-dead or unresolved in-scope
  path; verified no-change evidence (`ledger.py record-no-change`: path files unchanged since base by
  git, empty scope); no implementation evidence; endpoint parity `exempt-no-change` (no baseline).
- Reporting: `ledger.py closure-report` ("PostgreSQL-backed (approved exception)", "No Java
  reimplementation occurred", rationale, invocation evidence); `status` labels the unit;
  `status --all` and `inventory.py --function` show completion totals where an approved exception is
  never counted as Java-migrated.
- Tests: 17 new (282 total).

## 0.6.0 — 2026-12-08 (REST write parity)

- Require a verified legacy HTTP baseline for each REST write scenario before implementation.
- Add `endpoint_parity.py` to plan a capture, execute one approved dev HTTP request, compare
  the responses and before/after database effects, and verify fixture resets.
- Bind each single-use `endpoint_write` grant to the target, request, fixture set, code ref,
  snapshot and reversible cleanup plan. Capture also needs `db_read`.
- Add `validated:endpoint-parity` for REST writes with a passing comparison for every scenario
  for the current commit and in-scope working tree. Read-only replay and direct GraphQL mutation
  checks remain available.
- Record fixture use, comparison reports, evidence hashes and cleanup status in the ledger.
- Match each capture against the declared HTTP status. Scenarios without declared database
  effects require zero changes. Fixture reset verification binds to the original database configuration.
- Compare both sides of each changed database value, including nested JSON, and distinguish missing fields from null.
- Accept multiple explicit approval commands in one chat message, one command per line.

## 0.5.0 — 2026-12-08 (function-backed classification)

- Fix: a function called through its PostGraphile function field was reported `migrated` (only the
  transport had moved). New status **`function-backed`**: logic still in PostgreSQL, never migrated.
- `trace_callers.py`: per-path status `legacy | function-backed | migrated` from the document's root
  fields (new parser: aliases, `extend type` declarations, fragments, directives ignored); function
  field = the start function's own field (exact) or `function_field_patterns` (default `^app[A-Z]`,
  heuristic); CRUD names never count; unclassified fields stay `migrated` (no downgrade without
  evidence). Overall status adds `not-referenced` (no reference left: reimplemented or SQL/trigger/
  frontend caller — checked, never assumed). New fields `start_allowed` (yes | no | ask),
  `function_backed_paths`, `function_fields`, `logic_in_database`.
- `inventory.py --function`: `start` column and legend; `start --function` accepts legacy, partial and
  function-backed, refuses migrated, asks for not-referenced/unknown.
- `ledger.py`: `set-invocation` stores per-path status and refuses a `migrated` map for a function
  unit; a function-backed path makes any unit need the strategy decision; `status` lists
  function-backed paths; `decide-strategy` explains what each choice means for those paths. Strategy is
  still never chosen automatically; invocation, path-scope and approval gates unchanged.
- Config: `function_field_patterns`. Tests: 18 new (235 total).

## 0.4.0 — 2026-12-08 (function-centric discovery, strategy decision)

- `trace_callers.py`: function-centric, invocation-path-aware discovery from any start (function,
  signature, GraphQL field, document, service method, REST endpoint). Walks up across services via
  `PATH_` constants; entry kinds (rest-endpoint, service-to-service, event-consumer, scheduled-job,
  background-worker, unknown …); mechanism per path; partial-migration status; possibly-dead legacy
  paths; qualifier-type check so same-named methods on other beans are not callers. Verified on real
  code (`app_roles_request_work`, `app_requests_update_status_to_active`).
- `ledger.py`: units of kind endpoint | function | gql-field | document | service-method (REST endpoint
  optional; pre-0.4.0 manifests read as endpoint units); `init` from any start incl. task CSV rows;
  `set-invocation`, `set-path-scope`, `decide-strategy keep-function|reimplement-java` (user decision,
  scope grant); gates: `traced` needs an invocation map for non-endpoint units, `mapped` needs a decided
  strategy for function units, live paths and a path scope; unknown paths hold instead of inventing.
- `inventory.py --function / --functions-csv`: function backlog (legacy | partial | migrated | unknown).
- Guard: shell metacharacters are checked outside quotes only (`grep -E "a|b"` allowed; `$(`/backticks
  still refused inside double quotes); `trace_callers.py` is a local script.
- New `references/function-centric.md`; analyze/migrate skills, tracer, reviewer, feasibility and final
  report templates updated (invocation map, strategy comparison, optional REST endpoint).

## 0.3.0 — 2026-12-08 (mutation support)

- Design: `docs/MUTATION-SUPPORT.md` (assessment of 10 query-only assumptions, design, safety model).
- `check_mutation.py` (Level 1, static): mutation root fields, V5 `input:` argument, required input
  fields, input-object vs DTO fields, payload selection, response DTO mapping, multi-root-field
  transaction ASSUMPTION, maintenance-function denylist, nullability.
- `gql_mutation_test.py` (Level 3, live dev mutation): **disabled by default**; dev-only allowlisted
  host; scope-approved `mutation_fields`; registered fixtures; reversible cleanup plan; declared
  effects; single-use `write_test` bound to the exact plan; snapshot diff; cleanup printed, never run.
- `db_objects.py`: read-only catalog inspection (functions, definitions with secrets redacted,
  triggers incl. `UPDATE OF`, RLS policies); catalog functions added to the `sql_readonly` allowlist.
- `ledger.py`: `classify`, `register-fixture`, `set-cleanup`, `add-expected-effect`; phase
  `validated:dev-mutation`; side states `blocked:approval-required`, `blocked:cleanup-not-defined`,
  `failed`; validation level in `status`; mutation gates (no waiver of unit tests for writes);
  `mutation_fields` scope key; fixes the never-set `has_write_paths` flag.
- Guard: `check_mutation.py` local; `db_objects.py` needs `db_read`; `gql_mutation_test.py --execute`
  needs a granted `write_test` and is denied to every subagent.
- Skills, agents, references and report template updated; new `references/mutation-validation.md`.
- `gql_replay.py` still refuses mutations (unchanged).

## 0.2.0 — 2026-12-08 (pilot 1 fixes)

- `ledger.py`: `validated`, `reviewed` and `pr` refuse while any deviation is `proposed`;
  `validated` needs unit-test evidence or an approved `tests waived: …` deviation.
- `gql_replay.py`: batch mode (`--vars-list`, `--batch-key`), `--explode PATH:alias`,
  `--project`, composite `--id-field a,b`; SQL columns may use the same dotted aliases.
- `introspect.py`: compact output by default (connection args folded, many-to-many shortcuts
  counted); `--full` for everything.
- `inventory.py`: `--allow-in-progress` for pilots/replays of shipped work.
- `sql_readonly.py`: result-row alias can no longer collide with a user column (silent wrong output).
- Guard: `git show|log -p|diff` need a pathspec excluding config/secret files; credential stores
  (`.git/config`, `.netrc`, `~/.m2/settings.xml`, gh hosts, …) are secret paths.
- `legacy-tracer`: read entity/view per repository, trace `GenericWebClientService` and
  `GlobalExceptionHandler`, list null-input cases.
- `analyze`: test-setup check up front; deviations decided before `validated`.
- `validate`: batch replay recipes, record the app key per replay, mandatory null-input cases.
- `migration-reviewer`: legacy file map input, ~60k token budget.
- README: `approve.py` retype prompt; VPN/TLS MTU troubleshooting.

## 0.1.0 — 2026-12-08

Initial version.

- Skills: `migrate`, `analyze`, `implement`, `validate`, `report-and-pr` (user-invoked only).
- Agents: `legacy-tracer`, `parity-runner`, `migration-reviewer`.
- Hooks: edit, Bash and read guards; session start summary; stop audit; prompt-based approvals.
- Scripts: ledger, approvals, config, inventory, introspection, variable checks, read-only replay
  and SQL, diff audit, offline test runner, safe git.
- References: hard rules, write paths, pitfalls, evidence, approvals, patterns, Zarthi context,
  templates.
