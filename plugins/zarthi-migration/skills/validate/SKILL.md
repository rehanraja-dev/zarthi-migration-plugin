---
name: validate
description: Validate a migrated Zarthi endpoint for legacy parity at phase implemented. Compile, variable checks, unit tests, approved read-only replays, edge cases, regression, and for write endpoints the migrated-vs-legacy HTTP endpoint comparison; sets validated, validated:endpoint-parity or validated:unit-only.
---

# validate

Precondition: phase `implemented`. Script form and drafts dir as in `migrate`. Read
`${CLAUDE_PLUGIN_ROOT}/references/evidence.md`. Write endpoints: also `references/write-paths.md`.

Run the layers in order. On a failure: record the cause first
(`ledger.py add-evidence --level VERIFIED --kind check --claim "fail: <cause>" --source <evidence>`),
then fix within scope (back to `implement` rules), then rerun from layer 1. When several endpoints
are in scope, test all of them on dev and record every cause before fixing anything.

## Layer 1: compile + full service tests
`run_tests.sh <svc>` (offline; dead `POSTGRAPHILE_API_URL`). Exit 76 → request `net_build`, rerun
with `--online`. Heed the `@Nested` warning: those tests did not run.

## Layer 2: variables vs DTOs vs live schema
`check_variables.py --service <svc> --schema-env dev --json`. Zero findings for touched documents.

## Layer 3: unit tests
`run_tests.sh <svc> -Dtest=<NewTestClasses>`, then
`ledger.py add-evidence --kind unit-tests --level VERIFIED --claim "<n> tests pass: <classes>" --source "run_tests.sh <svc> -Dtest=..."`.
Unit tests mock PostGraphile: they prove wiring only.

## Layer 4: replay (read paths)
1. Choose the strongest baseline available and say which:
   1. **Real legacy endpoint**: legacy response JSON for the same input and env, supplied by the
      user (ASSUMPTION: captured outside the plugin). Used with `--expect @file.json`.
   2. **Read-only harness**: legacy code path run against read-only data or recorded
      database-service responses, producing expected JSON.
   3. **Emulated SQL baseline**: a single `SELECT` reproducing the legacy JPA query (allowlisted
      functions only, no `;`), used with `--compare-sql @file.sql`. Needs `db_read`.
2. Request approvals: `ledger.py request-approval net_read --env dev --summary "replay <doc>"`, and
   `db_read` if SQL is involved. Show each grant text. Wait.
3. Write inputs to drafts: `vars.json` (or a list of var sets), `expect.json` or `baseline.sql`.
4. Launch the `parity-runner` agent with: env, document name, vars file, baseline file and flag,
   `--key-path`, `--id-field`, `--sample` (config `sample_size`, default 300).
   **Many inputs, one run** (no hand-written harness):
   - Per-id endpoint: `--vars-list @vars.json --batch-key id` (one request per variable set).
   - Bulk: a draft document with the same selection over `allX`, then
     `--explode <nested.list.path>:p --project "id,p.field,p.rel.field" --id-field "id,p.id"`.
     Alias SQL columns with the same dotted names (`as "p.field"`); LEFT JOIN rows match an empty
     nested list.
   - Formatting done in Java (dates, joins, duration) is proved by unit tests; the replay proves the
     data the formatting starts from.
   **Record the app key** each replay ran under in the claim (service key, or caller key via a
   caller `X-App-Id`). When the endpoint uses the null-when-caller-sent rule, replay both paths.
5. `gql_replay.py` stores results in evidence and records the `replay` entry itself. Never
   hand-write a replay entry.

Comparison rules: typed JSON, NULL-safe; never psql `--csv`. Key rows by id. Compare as a set only
when legacy order is undefined (note it). Sample, never full population by default
(7,746 rows ≈ 40 min; 300 sufficed).

## Layer 5: edge cases
From the sheet's `E*` and `B*` items plus: empty result, single row, first/middle/last page and
totals, null optional fields, old rows with legacy-format data, unknown id, missing `user-id`,
with and without `x-user-id` on scope 2/3 tables, error outcomes (200 with nulls, 500, 502 as legacy).
Mandatory from the sheet's null-input list: missing id, null timestamps, null foreign ids
(`findById(null)` threw), null booleans into primitives, a referenced row hidden by RLS.
Run each as a replay case where possible; otherwise as a unit test, and mark the level. A case
neither replayed nor unit-tested is listed as open in the report (pilot 1, reviewer F8).

## Layer 6: regression
- Every document touched: other call sites still pass (`check_variables.py` call-site counts).
- Full service suite passed in layer 1.
- Shared helpers or DTOs touched: list their other users; replay one if read-only.

## Write paths (mutation or mixed endpoints)
Read `${CLAUDE_PLUGIN_ROOT}/references/mutation-validation.md`; it defines the three levels, their
tools, approvals and refusals. In short:
1. **Static** — `check_mutation.py` clean, evidence kind `static`.
2. **Unit/contract** — mandatory, never waived, evidence kind `unit-tests`. Reads the write
   depends on (and the read part of a mixed endpoint) are replayed read-only as above.
3. **Live dev mutation** — optional and disabled by default. Only when the user wants it and
   config allows it: register fixtures, a reversible cleanup plan and expected effects (including
   trigger effects), run `gql_mutation_test.py --plan`, show the plan, wait for `approve <id>`, then
   `--execute` from the main session (never a subagent). Refusal → set the suggested side state
   (`blocked:cleanup-not-defined`, `blocked:approval-required`) or stay at unit-only.

## Endpoint parity for REST writes
Read `${CLAUDE_PLUGIN_ROOT}/references/endpoint-parity.md`. For every scenario: confirm the
migrated fixture set is prepared (equivalent to the baseline set) and the service was built from
the current working tree. Pass the branch HEAD as the code ref,
then `endpoint_parity.py plan --role migrated --fixture-set <B> --target <t> --code-ref <HEAD> --json` →
show all migrated plans together via `ledger.py approval-plan` → wait for approval →
`endpoint_parity.py capture ...` (main session only) →
`endpoint_parity.py compare --scenario <S>`. A difference is a finding: record the cause, fix within
scope, prepare a new fixture set (never replay a used one), capture and compare again. Remind the
user to apply the printed cleanup plans. Unit tests and live GraphQL mutation tests do not
replace this comparison.

## Advance
- If the lead explicitly waives live parity, record `ledger.py parity-waiver` and report
  `validated:parity-waived` after static checks, unit tests and clean audit. State what remains
  unverified. For mixed units, complete the read replay.
- Query endpoint with a VERIFIED `replay` entry and all layers green: `ledger.py set-phase validated`.
- Query endpoint, no live replay approved: `set-phase validated:unit-only --reason "replay not approved"`.
- Mutation/mixed with a REST path in scope: `set-phase validated:endpoint-parity` (static +
  unit-tests + passing endpoint comparison for every scenario, + replay for mixed). `unit-only` and
  `dev-mutation` are refused for them.
- Mutation/mixed without a REST path (approved "endpoint parity not applicable" deviation):
  `set-phase validated:unit-only --reason "<why no live mutation>"` or `validated:dev-mutation`.
  `validated` is refused for write units.
- Live mutation failed: `set-phase failed --reason "<cause>"`, fix, then back to implemented.
- Env down (exit 75): `ledger.py set-phase blocked:db --reason "<what>"`; do not loop.

Next: review step in the `migrate` skill.
