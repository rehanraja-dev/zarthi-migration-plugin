# Pitfalls (from production fix commits)

## Documents and variables
- **Scalar mismatch**: `[String!]` passed where the argument is `[RecordId!]`; `Long priceInInr`
  where the server renders a string. `check_variables.py --schema-env dev` catches type drift.
- **Variable names ≠ DTO fields** broke 5 endpoints (PR #1217). The shared document had 12 call
  sites (5 broken, 7 healthy), so the fix added new documents instead of renaming. Never rename or
  edit a shared document; the edit guard asks when a document has >1 Java call site.
- **Stale schema**: committed `postgraphile-v5/schema.graphql` was last updated in July and lacks
  e.g. `Request.userByOwner`, which deployed documents use. Introspect live (`introspect.py --env dev`).
- **Env drift**: dev vs stage schema drift has caused production fixes. Before PR, run
  `introspect.py --env dev --diff-env <other>` for the types the document uses (each env needs `net_read`).
- **filter on ids is slow**: `BigIntFilterPlugin` / `CastFilterTypesToTextPlugin` cast id columns
  to text. `filter:` on ids takes 5–12 s vs `condition:` ~0.3 s. Production uses `filter:` 393× vs
  `condition:` 46×, so copying existing docs spreads the slow form. Objectives WebClient read timeout is 30 s.
- **Missing filter/orderBy** in the schema for a field: filter/sort/paginate in Java (fetch-all) and
  record the volume risk in the feasibility report.
- **Mutations in "read" documents**: `check_variables.py` flags `mutation`/`subscription`;
  `gql_replay.py` refuses them.

## Behaviour parity
- **Pagination and random order**: legacy page boundaries, total counts and tie order must match.
  If legacy order is unstable, say so; any tie-break you add is a deviation.
- **Null fallbacks**: legacy Java may map null to `""`, `0`, `false` or an empty list in Java. Copy
  that mapping exactly, including where it does not happen.
- **Legacy data backward compatibility**: old rows with null or legacy-format values must still
  render as legacy did. Include old rows in the sample.
- **View replacement**: replacing a view with base tables can silently change computed values
  (`usage.total_price` NULL in all 48,275 dev rows shipped as ₹0.00). See `patterns/view-replacement.md`.
- **Partial data with errors** can count as success: null-check ids before using them.
- **Duplicate `x-app-id`**: passing an appId when the caller already sent `X-App-Id` → RLS returns
  0 rows. See `zarthi/security-context.md`.
- **Legacy error shape**: errors returned as 200 with null fields must stay that way (adapter rule).

## Code review findings (PRs #3717, #3718; `audit_diff.py` checks them)
- **Unused files**: the document and DTOs of the old function call, left behind when the migration removed
  their last caller. The audit fails on them, and on new ones nobody uses. DTOs that only use each other are unused too.
- **`get()` without `isPresent()`**: an optional request field that is absent throws. Check presence
  first, then return what legacy returned for a missing value.
- **Missing error code**: `new BusinessException(message)` has a null code. Pass the code and status
  legacy returned.
- **`*_universal` views** (e.g. `users_universal`) skip RLS. Read the relation legacy read: switching
  a base table to the view, or the view to its base table, changes who can see the rows.

## Validation
- Unit tests mock PostGraphile: wiring proof only, never parity proof.
- psql `--csv` renders NULL as "": false mismatches. Use typed JSON.
- Surefire default excludes skip `@Nested` test classes: the tests silently do not run.
  `run_tests.sh` warns; prefer flat test classes.
- `mvn -o` may miss the surefire JUnit provider: exit 76, rerun with `--online` after `net_build`.
- Full-population replays are slow (7,746 rows ≈ 40 min); a 300 sample sufficed.
- Test all endpoints in scope on dev first and record every cause before fixing anything.
