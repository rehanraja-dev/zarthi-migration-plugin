# Nested writes

`GenericNestedMutationsPlugin` lets one mutation document create/update a parent and related rows
in **one transaction per mutation request**. 67 production documents in 8 services use it.

## Limits
- Self-relation cycles are cut (a table referencing itself cannot nest into itself).
- MAX_DEPTH 3.
- Explicit nulls are **skipped** in nested inputs; root inserts accept explicit null.

## Example shape
Objectives raise-problem builds one nested input: request + `requestsProblemByTheirRefRequestsRecordId`
(RequestModuleGraphqlService.java:454-466, document `objective-create-problem-request`). Then it
runs follow-up writes (attachments, group) as separate calls: those are separate transactions.

## Rules
1. Put all writes legacy made atomic into one mutation where the limits allow.
2. If a nested column must be set to null, use a root-level write or a separate step; note the
   atomicity change as a deviation.
3. Use a state-variant document instead of optional nested parts (`state-variant-documents.md`).
4. Validate everything before the first mutation (`../write-paths.md`).
5. After the mutation, null-check returned ids (partial data with errors can count as success).
6. Minimal patch vs JPA full-row update: check `UPDATE OF` triggers (`../write-paths.md`).

## Request DTO
Nested input DTOs are hand-written Lombok classes mirroring the input type names from the live
schema (`introspect.py --env dev --types <InputType>`). Field names equal schema field names.
Explicit-null semantics: Jackson include settings decide whether null fields are sent. ASSUMPTION:
check the existing DTO's Jackson annotations before relying on either behaviour.
