# Write paths (load only when the endpoint inserts, updates or deletes)

## Classify first (`ledger.py classify`)
Record, with a `--source` citation, before mapping:
| Dimension | Values | How to tell |
|---|---|---|
| operation | query · mutation · mixed | legacy writes anything (JPA save/delete, `@Modifying`, a VOLATILE function) → mutation; reads + writes → mixed |
| write_kind | single-step · multi-step | one database-service write call vs several (or a loop) |
| write_mechanism | crud-mutation · function-mutation · reimplemented | target uses `create/update/delete<Table>`, a function mutation field, or re-implements a function over tables (task-291 style) |
| trigger_side_effects | yes · no · unknown | `db_objects.py --env dev triggers <table>` for every written table (`db_read`) |
| schema_mapping | existing · needs-investigation | the needed mutation field exists in the live schema with the right input/payload |

A mutation field existing in the schema does **not** make a function safe to call: the schema
exposes ~1,111 non-CRUD mutation fields, including maintenance functions. Read the function
(`db_objects.py function <name>`, secrets redacted), its writes, volatility and triggers.

## Mapping a function to a mutation (PostGraphile V5, verify in the live schema)
- A VOLATILE function becomes a mutation field with one `input` object (function arguments +
  `clientMutationId`) returning `<Fn>Payload`; payload field names depend on the return type —
  read them with `introspect.py --types <Fn>Input,<Fn>Payload`, never assume V4 names.
- CRUD: `update<Table>(input: { inRecordId, <table>Patch })`, payload `{ <table> { … } }`.
- Map every function parameter to an input field (types, nullability, defaults) and every value
  legacy read from the result to the payload selection and the response DTO.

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
Three levels (static → unit/contract → optional live dev mutation): see
`references/mutation-validation.md`. `gql_replay.py` keeps refusing mutations; reads the write
depends on are still replayed read-only. Several root mutation fields in one request: whether they
share a transaction is an ASSUMPTION until verified — record it, or split into separate documents
and treat the sequence as non-atomic (a user decision).
