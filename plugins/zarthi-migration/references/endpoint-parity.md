# Endpoint parity for write units (v0.6.0)

A write unit (classification `mutation` or `mixed`) reached through a REST endpoint is migrated only
after its **real legacy HTTP response** was captured, and validated only when the **migrated
endpoint** returns the same response and the same database side effects. Unit tests and direct
GraphQL mutation tests (`gql_mutation_test.py`) are supporting evidence; they never substitute.

A fixture is the set of starting records for one scenario. A revoke-access test, for example,
needs a request, the links to revoke and sometimes an existing actionable step. The legacy
request can delete links or advance the step. Prepare a second set with the same starting
conditions, or arrange for an authorized operator to put the first set back.

## When it applies (`zmlib.parity_status`)
| status | when | effect |
|---|---|---|
| `required` | write unit; endpoint unit, or a `rest-endpoint` path in scope | baseline before code edits and `mapped`; `validated:endpoint-parity` only |
| `exempt-no-change` | strategy `keep-function` and every in-scope path already function-backed | no code change, nothing to compare |
| `not-applicable-approved` | write unit, no REST path in scope, user approved a deviation starting `endpoint parity not applicable:` | `validated:unit-only` / `validated:dev-mutation` as before |
| `not-applicable-unapproved` | same without the deviation | code edits and `mapped` refused |
| `not-required` | query unit | unchanged (read-only replay) |

## Declare (analyze, before the scope proposal)
From the behavior sheet and the function anatomy (`db_objects.py function` / `triggers`):
```
ledger.py parity-scenario --id B9 --expect "200 success" --request <req.json> --effect actionables:insert --source "S:2589"
ledger.py parity-fixture-set --name B9-A --scenario B9 --role baseline --fixture requestId=101 --marker ZMIG-<date>-A
ledger.py parity-fixture-set --name B9-B --scenario B9 --role migrated --fixture requestId=201 --marker ZMIG-<date>-B
ledger.py parity-snapshot --file <snap.sql>
ledger.py parity-write-tables --tables t1,t2 --source "db_objects function/triggers evidence"
ledger.py parity-normalization --file <rules.json>
ledger.py set-cleanup --file <cleanup.sql> --reversible yes
```
- **Scenarios**: one per behaviour/error outcome to prove (success, each reproducible `E*`). An
  outcome that cannot be produced safely becomes a deviation the user decides. Start `--expect`
  with the exact HTTP status. With no `--effect` entries, the snapshots must show zero database
  changes. Declare each required effect for success cases that write data.
- **Request template** (JSON): `{"method","path","headers","body"}` with `{{fixture.KEY}}` and
  `{{config.dev_user_uuid}}` only. Every id in the body must be a value of the fixture set.
  Secrets never go in the template: an auth token comes from the env var named in
  `endpoint_parity.auth.env_var` at call time and is redacted in evidence.
- **Fixture sets** use numeric IDs or UUIDs. Keep the writable records separate and name
  their fixture keys with `--write-key KEY`; read-only lookup IDs can be shared. When several
  migrated sets exist, pass `--paired-set NAME` when planning and capturing the baseline.
- **Recovery**: if writable records are shared, run `endpoint_parity.py recovery-check` using
  the existing dev read grant to see the configured login's table grants and active RLS. Confirm
  the exact cleanup with someone who can restore the rows, then record their confirmation
  with `ledger.py parity-recovery --scenario S --owner NAME --source REF`. This records what
  the operator confirmed. The check itself uses only the catalog and cannot confirm effective
  write access through RLS or predict trigger behavior.
- **Snapshot SQL**: one read-only `SELECT` (UNION ALL allowed) returning `zmig_table`, `zmig_id` and
  the row (a `zmig_row` json column or plain columns), with `{{fixture.KEY}}` placeholders. It must
  name every table written by the function, its nested functions and triggers (`write_tables`).
- **Normalization rules** (fixed before the baseline; changes afterwards need a `scope` grant):
  `{"response": [{"path": "$.result.actionableId", "kind": "generated-id"}],
    "db": [{"table": "actionables", "column": "request_id", "kind": "fixture-id"},
           {"table": "actionables", "column": "created_at", "kind": "timestamp"}]}`.
  Kinds: `generated-id` (consistent one-to-one mapping, shared with inserted-row pairing),
  `fixture-id` (baseline fixture value ↔ migrated fixture value), `timestamp` (same format). There is
  no `ignore`: excluding a field is a deviation. For a JSON column, add a path relative to
  that column, for example `{"table":"users","column":"in_ref_master_request_id","path":"$.Select[*]","kind":"fixture-id"}`.
  This maps only the selected positions. The comparison still reports changes to list membership,
  length, order and other fields. Every applied normalization is listed in the report.

## Capture (approval `endpoint_write`, single use, main session only)
1. `endpoint_parity.py plan --scenario B9 --role baseline --fixture-set B9-A --target local --code-ref <base_sha> --json`
   → show the sanitized plan. Group the phase's planned IDs with `ledger.py approval-plan`.
   A read-only `endpoint_parity.py preflight` takes the same scenario/role arguments and uses
   the existing dev read grant. Capture repeats the check. For a separate pair the preflight
   checks both starting snapshots before the legacy request can run.
2. `endpoint_parity.py capture ...same args...` (needs `db_read` for the snapshots).
   Pre-snapshot → (migrated role: pre-state must equal the baseline's under the fixture mapping,
   else refused) → approval consumed and fixture set marked used → **one** HTTP call (no retry, no
   redirect; timeout = `indeterminate`, set still used) → post-snapshot → evidence file (sanitized
   request, status, headers, full body, raw-body sha256, env, target, code ref, pre/post state,
   changes, declared effects) + ledger entry (`endpoint-baseline` for a captured baseline) + side
   effect. **Cleanup is printed, never executed**: the user applies it.
- **Where it runs**: use a local service with the configured dev database. When no local
  URL is configured, the plugin can read the service's declared server port. It checks the
  loopback port before a capture. Use `run_tests.sh <svc> --package` and `run_service.py plan`
  to prepare an approved local launch, then use `run_service.py start` with the same arguments.
  Start the baseline build from the unit's base commit (`--code-ref` = `base_sha`) and build
  the migrated version from the current working
  tree (`--code-ref` = HEAD). The migrated plan includes a content fingerprint of uncommitted
  in-scope files. Rebuild and capture again if you change those files before validation.
  Confirm the target is running the stated build before approving.
- **Reuse of a set**: only after the user resets it and `endpoint_parity.py verify-reset
  --fixture-set X` confirms exact equality with the recorded pre-state using the original database
  configuration and scenario definition.

## Compare
`endpoint_parity.py compare --scenario B9` → JSON + Markdown report in `evidence/`, `endpoint-parity`
VERIFIED only on a pass. Checks: HTTP status; allowlisted headers (`endpoint_parity.header_allowlist`);
body strictly (exact keys both ways; null, missing, `""`, `[]`, `{}` all differ; no number/string
coercion; list order); database changes (inserted rows paired per table in id order, updates per
column, deletes), all under the explicit rules; declared effects present in both runs.

## Gates
- Guard: app-code edits (manifest paths, service classes, controller) are denied while a baseline is
  missing; `capture` needs a granted `endpoint_write` and never runs in a subagent; `curl` stays denied.
- `set-phase mapped` refuses without a captured baseline for every scenario.
- `validated:endpoint-parity` needs `static`, `unit-tests`, `endpoint-parity` VERIFIED and a passing
  comparison for every scenario (+ `replay` for a mixed unit's read part); `validated:unit-only` and
  `validated:dev-mutation` are refused while parity is required.

## When the lead waives live parity

Record the lead's explicit decision with `ledger.py parity-waiver --lead NAME --source REF
--reason REASON` and approve the exact scope request. The recorded waiver can unblock
implementation without a baseline. After static checks, unit tests and a clean audit, use
`validated:parity-waived` and report live parity as unverified. Mixed units still need read
replay. Keep the scenarios and cleanup status in the PR, including any live writes already made.
