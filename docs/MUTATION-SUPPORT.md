# Mutation support — architecture assessment and design (v0.3.0)

Status: assessment and design written **before** implementation (task phases 1–2). The
implementation section at the end records what was built.

## 1. Current state (v0.2.0) — how an endpoint moves through the plugin

`inventory.py` → `ledger.py init` → `analyze` (legacy-tracer → behaviour sheet; `introspect.py`;
feasibility; scope) → `implement` (documents, DTOs, service, switch; `check_variables.py`,
`audit_diff.py`) → `validate` (`run_tests.sh`, `gql_replay.py` vs `sql_readonly.py`) →
`migration-reviewer` → `report-and-pr`. Phases are moved only by `ledger.py set-phase`.

## 2. Where the plugin assumes a query (limitations)

| # | Location | Assumption / gap | Effect on mutations |
|---|---|---|---|
| L1 | `gql_replay.py:325` | Refuses `mutation`/`subscription` (exit 1) | No live evidence possible for writes — correct as a default, but nothing replaces it |
| L2 | `check_variables.py:582` | A mutation is only labelled "write path, not replayable" | No mutation-specific static checks: V5 `input:` object completeness, required input fields, payload selection, response DTO mapping |
| L3 | `check_variables.py` | Request DTO checked; **response DTO never checked** | Wrong payload field names deserialize to null silently (Jackson ignores unknown) |
| L4 | `ledger.py:238` | Reads `has_write_paths`, **nothing ever sets it** | `validated:unit-only` gate cannot distinguish query from mutation endpoints (bug) |
| L5 | `ledger.py` phases | Only `validated` / `validated:unit-only`; no static or live-mutation level | Mutation validation status not distinguishable from query validation |
| L6 | `inventory.py` | No read/write classification | Write endpoints look like read endpoints in the backlog |
| L7 | `analyze` skill / tracer | Writes captured as free text (`W*`) | No catalog evidence for triggers (`UPDATE OF` columns), function volatility, side effects |
| L8 | `sql_readonly.py` allowlist | Catalog functions (`pg_get_functiondef`, `pg_get_triggerdef`, …) rejected | Function bodies and trigger definitions cannot be inspected even read-only |
| L9 | `zmlib` approvals | `write_test` class exists, **no tool uses it** | The approval mechanism for a live write is unused |
| L10 | `validate` / reviewer / templates | Query-centric wording and checklists | Input/output mapping, side effects, transaction boundaries not reviewed or reported |

Why replay is refused (L1) and must stay refused: `gql_replay.py` is reachable under a batch
`net_read` approval (reusable for 4 h). A mutation sent through it would commit on the shared dev
database with no per-call approval, no fixture, no cleanup plan and no record of side effects. The
refusal is kept unchanged; mutations get a separate, stricter path.

Reusable mechanisms: approvals (class + endpoint + env + **action hash** + session binding,
single-use consumption), ledger evidence (`kind`, `level`, sha256 files), deviations with user
decisions, `record-side-effect`, side states, guard script gating (`guardlib` classifies plugin
scripts by approval class), `introspect.py` schema cache, `sql_readonly.run_query` (read-only
transaction, key via stdin, scrubbed errors).

## 3. Facts verified for the design

- PostGraphile V5 (live dev schema): CRUD mutations `create/update/delete<Table>(input: …)`
  return `<Op><Table>Payload { clientMutationId, <table>, query, <table>Edge }`; VOLATILE SQL
  functions become mutation fields taking one `input` object (function args + `clientMutationId`)
  and returning `<Fn>Payload`. Payload field names vary by function return type — **always read
  them from introspection, never assume V4 names**.
- The schema exposes ~1,111 non-CRUD mutation fields, including maintenance functions
  (`fnRegenerateStrictTriggers`, `zmZarthiV2Cleanup…`, `etl…`). A field existing proves nothing
  about safety.
- Legacy code calls functions from database-service native queries (e.g.
  `FROM app_roles_request_work(:ownerId)`); task-291 migrates functions by re-implementing them
  over native table documents.
- Function bodies can contain secrets (`app_view_requests_parent()` hard-codes an app key):
  any tool printing function source must redact.
- The custom nested-mutation plugin gives one transaction per request; separate root mutation
  requests are separate transactions. Whether several root fields in **one** mutation request share
  a transaction in this V5 setup is not verified → treated as ASSUMPTION and reported.

## 4. Design

### 4.1 Classification (analyze)
`ledger.py classify` records, with evidence:
`operation` = query | mutation | mixed · `write_kind` = none | single-step | multi-step ·
`write_mechanism` = crud-mutation | function-mutation | reimplemented | none ·
`trigger_side_effects` = yes | no | unknown · `schema_mapping` = existing | needs-investigation ·
`db_functions` = names. Unclassified endpoints default to `query` (backward compatible).

### 4.2 Read-only catalog inspection — `db_objects.py` (db_read)
`functions` (name, volatility, args, returns, writes detected in body, exposed as GraphQL mutation
per schema cache), `function <name>` (definition, **secrets redacted**), `triggers <table>`
(timing, events, `UPDATE OF` columns, function), `policies <table>` (RLS). Single SELECTs through
`sql_readonly.run_query`; catalog functions added to the allowlist.

### 4.3 Level 1 — static validation: `check_mutation.py` (no network, no DB)
Built on `check_variables` (parser, schema cache, DTO reader). For each document: operation type,
name, root fields exist on `Mutation`; V5 `input:` argument present; required input-object fields
provided; variable types vs schema (reused); request DTO vs variables (reused) plus nullability
(primitive vs nullable); **response DTO vs payload selection** (missing/extra fields, nested classes);
multiple root fields (transaction ASSUMPTION flagged); empty payload selection; maintenance-function
denylist. Also checks query documents' response DTOs (shared value, no behaviour change for queries).

### 4.4 Level 2 — unit and contract validation
Mandatory for mutation endpoints (no waiver): mocked PostGraphile success, GraphQL error →
legacy outcome, null/empty payload, request construction (variables), DTO (de)serialization, each
step failing in multi-step writes, legacy response parity. Evidence kind `unit-tests`.

### 4.5 Level 3 — optional live dev mutation: `gql_mutation_test.py` (disabled by default)
Refuses unless **all** hold, checked by the script itself (and gated by the Bash guard):
1. `live_mutation_validation.enabled` is true in config (default false);
2. env is listed in `allowed_envs` (default `["dev"]`), its GraphQL host is in `allowed_hosts`,
   and neither env name nor URL contains `prod`/`stag`;
3. the document is exactly one mutation operation; root fields are in the manifest's
   `mutation_test.allowed_fields` and match no denylist pattern;
4. fixtures registered in the ledger, and every id value in the variables is a registered fixture;
5. a cleanup plan is registered (file + sha256); none → refuse with `blocked:cleanup-not-defined`;
6. expected side effects declared;
7. a single-use `write_test` approval whose action hash covers document, variables, env, host,
   fixtures and cleanup plan (`--plan` creates the pending approval and prints what the user
   approves). A missing/mismatched approval → refuse with `blocked:approval-required`;
8. snapshot SQL (read-only, `db_read`) runs before and after; the row diff is compared with the
   expected effects; side effects are recorded; **cleanup is printed, never executed**.

### 4.6 Ledger
Phases add `validated:dev-mutation`; side states add `blocked:approval-required`,
`blocked:cleanup-not-defined`, `failed`. `status` shows `validation_level`
(not-validated | static | unit-only | dev-mutation | replay). Gates for mutation/mixed:
`validated` refused; `validated:unit-only` needs static + unit-tests (+ replay for mixed) + reason;
`validated:dev-mutation` needs static + unit-tests + dev-mutation (+ replay for mixed); all need
decided deviations. Query gates unchanged. `has_write_paths` replaced by the classification.

### 4.7 Agents, skills, references, report
parity-runner stays read-only (explicitly forbidden to run `gql_mutation_test.py`).
migration-reviewer gets a mutation checklist. New `references/mutation-validation.md` (levels,
approvals, refusals); `write-paths.md` extended (classification, side effects, transactions);
skills point to them instead of duplicating rules. Report/PR templates gain a mutation section.

### 4.8 Deliberately not enabled
Automatic cleanup execution; rollback dry runs of legacy SQL (a write attempt, even if rolled
back, with sequence/notify side effects); staging/production execution; mutations from
`gql_replay.py`; any live call from tests.

## 5. Implementation record
See CHANGELOG 0.3.0 and the final report.
