# Write paths (load only when the endpoint inserts, updates or deletes)

## Transaction model
- Legacy: database-service (JPA). `@Transactional` remains only in requests (4 places). Read the
  legacy write sequence and note which writes legacy made atomic and which it did not.
- PostGraphile: `GenericNestedMutationsPlugin` gives **one transaction per mutation request**.
  67 production documents in 8 services use nested writes. Several separate documents = several
  transactions = non-atomic. Mirror legacy atomicity; if you cannot, it is a deviation for the user.
- Nested-write limits: self-relation cycles are cut; MAX_DEPTH 3; explicit nulls are **skipped** in
  nested inputs (root inserts accept explicit null). A legacy write that sets a nested column to
  null needs a separate step or a root-level write. See `patterns/nested-writes.md`.

## Triggers and patches
- JPA saves a full row (`UPDATE` of every column). PostGraphile sends a minimal patch. Triggers
  declared `UPDATE OF <col>` fire differently. List triggers on every written table (ask for
  `db_read` before querying the catalog) and compare which columns legacy touched.
- Columns legacy wrote implicitly (audit columns, defaults overwritten by full-row save, version
  fields) must be written explicitly if legacy changed them.

## Order of operations
1. Validate everything before the first write: inputs, existence checks, permission checks, every
   read the write depends on. A failure after a partial write leaves data legacy would not leave.
2. Preserve legacy order of writes and side calls (Kafka, email, other services).
3. Reproduce legacy responses on failure (status, body), including the legacy quirks.

## Feasibility questions for the report
- Which legacy writes are in one JPA transaction? Can one mutation document cover them (depth ≤ 3,
  no needed explicit nulls in nested inputs, no self-relation cycle)?
- Which triggers fire on legacy vs on the patch? Any `UPDATE OF` difference?
- Is non-atomic execution acceptable? Only the user decides (`hold:decision` until then).
- RLS for writes: does the service key have write scope on every table? (`zarthi/security-context.md`)

## Validation of write endpoints
- `gql_replay.py` refuses mutations. Parity for writes is: unit tests on the mapping and call order,
  plus read-only replay of every read the write depends on.
- Target phase is `validated:unit-only` with `--reason "write path; no live write approved"`.
- A live write test needs a `write_test` approval (single use), a cleanup plan written before the
  run, and `ledger.py record-side-effect` with env, ids and cleanup afterwards.
- Never write to stage or production. ASSUMPTION: dev is the only env for live write tests.
