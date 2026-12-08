# Evidence

## Levels of a claim
- `VERIFIED`: backed by a source you can point to: `file:line` at a recorded sha, a query id, or
  `evidence/<file>#sha256` saved by a script.
- `ASSUMPTION`: anything else. Allowed, but it is listed as an open item in the final report and PR.

Record with:
```
python3 -I ${CLAUDE_PLUGIN_ROOT}/scripts/ledger.py add-evidence --claim "<claim>" --level VERIFIED|ASSUMPTION --source "<file:line|query-id|evidence/...>" [--kind replay|unit-tests|review|check|trace] [--file F]
```
`--file` copies F into the endpoint's `evidence/` and records its sha256.
Kinds gate phases: `implemented` needs a passing `audit_diff.py` record; `validated` needs a `replay`
entry at `VERIFIED`; `validated:unit-only` needs `unit-tests` plus `--reason`; `reviewed` needs `review`.
The scripts record their own evidence. `gql_replay.py` records read replay. `endpoint_parity.py`
records the legacy HTTP capture as `endpoint-baseline`, logs both captures with their hashes,
and records `endpoint-parity` VERIFIED after a passing comparison.

## Parity baseline strength (strongest first)
1. **Real legacy endpoint**: the legacy REST response for the same input on the same env, captured
   before the switch. ASSUMPTION: the user captures it (the plugin cannot call Zarthi hosts with
   curl) and saves it as JSON for `gql_replay.py --expect @file.json`.
2. **Read-only harness**: legacy Java code path executed against read-only data or recorded
   database-service responses, producing the legacy DTO.
3. **Emulated SQL baseline**: a `SELECT` reproducing the legacy JPA query, run through
   `sql_readonly.py` (`db_read`) and compared with `gql_replay.py --compare-sql @file.sql`.
State the level used in the report. A weaker level than available is a finding.

## Comparison rules
- Typed JSON comparison, NULL-safe. `null` ≠ `""` ≠ missing unless legacy collapses them (then
  record the collapse as a legacy behaviour, with source).
- Never psql `--csv`: NULL renders as "" and creates false mismatches.
- Key rows by id (`--key-path a.b.nodes --id-field inRecordId`). Order matters only when legacy
  defines an order; random or unstable legacy order is compared as a set and noted.
- Dates: database-service runs with `TimeZone.setDefault(UTC)`; SimpleDateFormat output is UTC with
  the JVM default locale. Compare rendered strings, not instants, when legacy returns strings.
- Numbers: watch scalar rendering (production fix: `Long priceInInr` where the server renders a string).

## Sampling
- Default `--sample 300` (`sample_size` in config). Full-population replays are slow
  (7,746 rows ≈ 40 min); a 300 sample has been sufficient.
- Always add edge inputs to the sample: empty result, single row, max page, null optional fields,
  unknown id, missing `user-id` header, user without access (RLS scope 2/3 tables).
- Pagination: replay page 1, a middle page and the last page; compare totals separately.

## Side effects
Any action that changed data on an env: `ledger.py record-side-effect` with env, what, ids, cleanup.
Direct GraphQL mutation tests need `write_test`. REST write captures need `endpoint_write`.
Both require a reversible cleanup plan and a `db_read` grant for before and after snapshots.
