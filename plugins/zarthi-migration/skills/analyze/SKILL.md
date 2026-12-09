---
name: analyze
description: Trace a legacy Zarthi migration unit (REST endpoint, DB function, GraphQL field, document or service method) and map it to PostGraphile V5. Behavior sheet, invocation map, strategy, feasibility, scope.
---

# analyze

Precondition: active unit at phase `planned` (`ledger.py status`). Script form and drafts dir
as in the `migrate` skill. Hard rules: `${CLAUDE_PLUGIN_ROOT}/references/hard-rules.md`.
Non-endpoint unit or a unit using a DB function: also read `references/function-centric.md`.

## 1. Trace legacy (phase planned → traced)
0. Invocation map (every unit; mandatory unless it is an endpoint unit): `trace_callers.py
   <same start input> --ref <base_sha> --json` → drafts, then `ledger.py set-invocation --file <map.json>`.
   Read the heuristic links it cites before relying on them; `unknown` paths stay unknown.
1. Launch the `legacy-tracer` agent. Give it: service, the unit (endpoint + controller, or the
   function / method and the invocation map path), `base_sha`, and the template path
   `${CLAUDE_PLUGIN_ROOT}/references/templates/behavior-sheet.md`.
2. Check its sheet: every behaviour cites `file:line`; spot-check two citations with Read
   (offset/limit). Unknowns go under "Open questions" as ASSUMPTION. Do not fill gaps by guessing.
3. Write the sheet to `drafts/.../behavior-sheet.md`, then:
   `ledger.py add-evidence --kind trace --level VERIFIED --claim "behavior sheet" --source "<controller file:line>" --file <drafts>/behavior-sheet.md`
   Record each open question: `ledger.py add-evidence --level ASSUMPTION --claim "<q>" --source "<file:line>"`.
4. `ledger.py set-phase traced`.

## 1b. Test setup check
Check the service's `pom.xml` for a test-scoped test dependency (e.g. `spring-boot-starter-test`)
and whether `src/test/java` exists. If either is missing, unit tests need an `infra_edit` to
`pom.xml`. Ask now, once, in full sentences: approve the pom edit, or waive unit tests with
`ledger.py add-deviation --summary "tests waived: <reason>"` (the user approves it). `set-phase
validated` refuses without unit-test evidence or an approved waiver.

## 2. Classify and write-path decision
Always run `ledger.py classify --operation query|mutation|mixed [--write-kind …] [--mechanism …]
[--triggers …] [--schema-mapping …] [--db-functions …] --source "<file:line>"` (unclassified counts
as query; after `mapped` a change needs a `scope` grant).
If the sheet has any `W*` entry (insert, update, delete, function call with writes, side effect):
1. Read `${CLAUDE_PLUGIN_ROOT}/references/write-paths.md`, `references/patterns/nested-writes.md`
   and `references/mutation-validation.md` now.
2. With `db_read` granted: `db_objects.py --env dev triggers <table>` for every written table,
   `db_objects.py --env dev function <name>` for every function legacy calls (secrets redacted),
   `db_objects.py --env dev functions --like <prefix>%` to see volatility and GraphQL exposure.
3. Record triggers, `UPDATE OF` columns and function writes in the sheet (`W*`) and as evidence.
Read-only endpoint: skip 1–3.

## 3. Live schema mapping
1. `ledger.py request-approval net_read --env dev --summary "introspect <types> for <endpoint>"`.
   Show the grant text; wait for `approve <id>`.
2. `introspect.py --env dev --types T1,T2,...` for every type, Condition, Filter, OrderBy and input
   type you need. Never trust `postgraphile-v5/schema.graphql` (stale). Exit 75 →
   `ledger.py set-phase blocked:db --reason "<env unreachable>"` and stop.
3. Per legacy call `C*` in the sheet:
   - Look for an existing document (Grep `graphql-documents/`). Reuse only if it already returns
     exactly what is needed. Shared document needing a change → new document (PR #1217 lesson).
   - Id columns: `condition:` when the Condition type has the field; `filter:` only when it does not.
   - Legacy branches on state → one document per variant: `references/patterns/state-variant-documents.md`.
   - Legacy reads a view → `references/patterns/view-replacement.md` (every computed column).
   - Table chosen at run time → `references/patterns/dynamic-tables.md`.
   - Missing filter/orderBy → Java fallback (fetch-all); estimate volume; note the 30 s timeout.
4. If another env matters (stage), compare with `introspect.py --env dev --diff-env <env>` (needs
   `net_read` for that env too).

## 4. Security context
Read `${CLAUDE_PLUGIN_ROOT}/references/zarthi/security-context.md`. Decide and cite:
- appId: `null` when the caller sends `X-App-Id`, else the service key; compare with the class convention.
- Behaviour with and without `x-user-id` (`x-skip-permission: true` when absent).
- Service-key RLS scope per table. Verifying needs `db_read` (ask; the user may decline). Without
  it, record the scope as ASSUMPTION.
- Columns legacy hid per role: PostGraphile does not enforce node permissions; keep the Java check.

## 5. Feasibility report
Fill `${CLAUDE_PLUGIN_ROOT}/references/templates/feasibility-report.md` into
`drafts/.../feasibility.md`. Verdict, mapping, schema gaps, security, write path, deviations, risks,
proposed scope, ASSUMPTIONs. Attach it:
`ledger.py add-evidence --kind check --level VERIFIED --claim "feasibility report" --source "analyze" --file <drafts>/feasibility.md`
For each behaviour legacy has that you cannot keep: `ledger.py add-deviation --summary "<what and why>"`.

## 6. Scope proposal (approval moment)
Write the smallest scope that covers the plan to `drafts/.../scope.json`:
```json
{"allow_paths": ["backend/services/<svc>/src/main/resources/graphql-documents/<new-doc>.graphql"],
 "allow_globs": ["backend/services/<svc>/src/main/java/**/dto/graphql/<feature>/**",
                 "backend/services/<svc>/src/test/**"],
 "service_classes": {"<path>/<X>GraphqlService.java": {"allowed_methods": ["<m>"], "allow_new_methods": true}},
 "controller_switch": true}
```
- `controller_switch: true` only for parallel style. In-place: list the service class with the
  methods being rewritten; `allow_new_methods` for adapter methods.
- Mutation endpoints: add `"mutation_fields": ["<rootMutationField>", …]` — the only fields the
  documents may call and the only ones a live dev test may execute.
- Never list contract, shared-client, infra or SQL paths.

For local-only verification, include `local_test_pom: true` for the standard test starter
and `local_test_sources: true` for scratch tests in the service's test directory.

Run `ledger.py propose-scope --json-file <drafts>/scope.json`. Show the user: verdict, scope,
proposed deviations, ASSUMPTIONs, then the printed grant text `approve <id>`. Stop.

## 6b. Strategy and path scope (units using a DB function / several paths)
- Fill the feasibility template's strategy section from the function anatomy (`function-centric.md`),
  then stop: the user decides via `ledger.py decide-strategy keep-function|reimplement-java
  --rationale "..."` (scope grant). Never pick it yourself.
- `ledger.py set-path-scope --in <paths this migration changes>`; the rest stay recorded as legacy.

## 6c. Legacy endpoint baseline (write units with a REST path in scope)
`ledger.py status` shows `endpoint parity required` for them. Read
`${CLAUDE_PLUGIN_ROOT}/references/endpoint-parity.md`, then, before any implementation:
1. Declare scenarios (success + each reproducible `E*`), request templates, two equivalent fixture
   sets per scenario (baseline A, migrated B), snapshot SQL covering every written table (function,
   nested functions, triggers: `parity-write-tables` from the `db_objects` evidence), normalization
   rules and a reversible cleanup plan (`ledger.py parity-*`, `set-cleanup`). The user prepares the
   fixture records; never create them yourself.
2. Prepare the local service built from the base commit. Use the approved package/launcher
   workflow if needed. Preflight fixture recovery before the baseline. Plan all baseline calls
   with `endpoint_parity.py plan --role baseline ... --code-ref <base_sha> --json`, then show
   them together using `ledger.py approval-plan`. After approval, capture from the main
   session. If access prevents verification and the lead explicitly waives it, record the
   waiver with `ledger.py parity-waiver` and retain the unverified status.
3. Write paths with no REST entry in scope: ask the user to approve a deviation starting
   `endpoint parity not applicable: <entry kind, why>`; without it the unit cannot proceed.
Production edits and `mapped` require a baseline per scenario or a recorded waiver for the
scope. Approved local-only test setup can happen earlier.
`keep-function` on paths that already call the function needs no baseline (nothing changes).

## 7. After the grant
Deviations must be decided before `validated`: ask the user to approve or reject each one now
(`set-deviation <id> approved|rejected` needs a `scope` grant). The ledger refuses `validated`,
`reviewed` and `pr` while any deviation is still `proposed`.
1. `ledger.py apply-scope <id>`.
2. `ledger.py set-phase mapped`.
3. Verdict needs a user decision (non-atomic write, unreproducible column, deviation) →
   `ledger.py set-phase hold:decision --reason "<question>"` instead, and ask in full sentences.

Next: `implement` skill.
