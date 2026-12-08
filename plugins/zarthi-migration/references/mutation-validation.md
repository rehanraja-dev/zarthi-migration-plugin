# Mutation validation (load for endpoints classified mutation or mixed)

[Endpoint parity](endpoint-parity.md) is required for units with a REST write path. Capture the
legacy HTTP response before implementation and compare it with the migrated response and
database effects before setting `validated:endpoint-parity`.

The ledger records the following validation levels for direct GraphQL and unit tests as
evidence and `ledger.py status` shows the level reached (`not-validated → static → unit-only →
dev-mutation`; query endpoints show `replay`).

| Level | What | Tool | Approval | Evidence kind | Phase it allows |
|---|---|---|---|---|---|
| 1 Static | Syntax, operation type and name, root fields on `Mutation`, V5 `input:` argument, required input fields, variable types, request DTO ↔ variables (names, nullability), payload selection, response DTO ↔ selection, multiple root fields, maintenance denylist | `check_mutation.py <doc> --dto … --response-dto … --schema-env dev` (needs a schema cache from `introspect.py`) | none (local) | `static` | — |
| 2 Unit/contract | Mocked PostGraphile: success mapping, GraphQL error → legacy outcome, null/empty payload, request construction (variables), DTO (de)serialization, each step failing in a multi-step write, legacy response parity | `run_tests.sh <svc> -Dtest=…` | none (`net_build` if online) | `unit-tests` | `validated:unit-only` (with static; plus `replay` for the read part of a mixed endpoint) |
| 3 Live dev mutation | One real mutation on registered fixtures, before/after snapshot diff vs declared effects | `gql_mutation_test.py --plan`, then `--execute` | single-use `write_test` for the exact plan + `db_read` | `dev-mutation` | `validated:dev-mutation` |

For a write unit without a REST path, the ledger requires an approved non-applicability deviation
before either `validated:unit-only` or `validated:dev-mutation`. Unit tests are required for writes. A query replay (`validated`) is refused for mutation and
mixed endpoints: it proves nothing about writes.

## Level 3 is disabled by default
`gql_mutation_test.py` refuses (exit 78, "blocked") unless **all** hold:
1. config `live_mutation_validation.enabled: true` (default false) — only the user edits config;
2. env in `allowed_envs` (default `["dev"]`), GraphQL host in `allowed_hosts`, and neither env name
   nor URL contains `prod`/`stag` — staging and production are never targets;
3. the document is exactly one mutation operation; every root field is in the manifest's
   **scope-approved** `mutation_fields` and none matches the maintenance denylist;
4. fixtures are registered (`ledger.py register-fixture --table T --id ID --marker ZMIG-TEST-<date>`)
   and every id in the variables is a registered fixture;
5. a **reversible** cleanup plan is registered (`ledger.py set-cleanup --file F --reversible yes`)
   and unchanged since; none or irreversible → `blocked:cleanup-not-defined`;
6. expected side effects are declared (`ledger.py add-expected-effect …`), including trigger effects
   found with `db_objects.py triggers <table>`;
7. a single-use `write_test` approval whose hash covers document, variables, env, host, fixtures,
   cleanup plan, expected effects and snapshot SQL. Missing or different → exit 77,
   `blocked:approval-required`. Changing anything after approval invalidates it.

Flow: `--plan` (no network) creates the approval request and prints exactly what the user approves
→ the user types `approve <id>` → `--execute`: snapshot (read-only SQL) → mutation once → snapshot →
diff vs expected effects → evidence (`dev-mutation` only on an exact match with no GraphQL errors)
→ side effect recorded. **Cleanup is printed, never executed**; the user applies it. A failure
suggests `set-phase failed`.

Never assume a mutation can be rolled back because it is a test. If safe cleanup cannot be
guaranteed, refuse Level 3. For REST write units, the endpoint-parity gate still applies.

## Who may run what
- The main session only runs `gql_mutation_test.py --execute`; the Bash guard denies it to every
  subagent (parity-runner stays read-only).
- `gql_replay.py` keeps refusing mutations, whatever approvals exist.
- Deliberately not provided: automatic cleanup, rollback dry runs of legacy SQL, staging or
  production execution, live calls from tests.
