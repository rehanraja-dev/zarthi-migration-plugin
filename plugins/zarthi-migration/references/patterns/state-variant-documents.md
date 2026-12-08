# State-variant documents

## Rule
When legacy behaviour branches on state (status, presence of an optional entity), write **one
document per state variant** and choose the document in Java. Do not branch inside one document
(`@include`/`@skip` tricks, optional nested inputs that change meaning).

## Production example (CDS)
`backend/services/cds/src/main/resources/graphql-documents/`:
```
cds-revoke-access-step-1-planned-draft.graphql
cds-revoke-access-step-1-planned-draft-wo-actionable.graphql
cds-revoke-access-step-1-planned-complete.graphql
cds-revoke-access-step-1-planned-complete-wo-actionable.graphql
cds-revoke-access-step-1-complete.graphql
cds-revoke-access-step-1-complete-wo-actionable.graphql
```
Objectives follows the same naming, e.g. `actionable-complete-via-actionable.graphql`,
`actionable-complete-wo-actionable.graphql`, `actionable-draft-wo-actionable.graphql`.

## Why
- Each variant has a fixed variable set, so `check_variables.py` can verify it against one DTO.
- Nested writes skip explicit nulls; a variant without the optional part avoids sending them.
- A shared document edited for one branch can break other call sites (PR #1217).

## How
1. From the behavior sheet, list the legacy branches that change what is read or written.
2. Name files `<feature>-<step>-<state>[-wo-<optional>].graphql`; operation name in PascalCase of
   the same words. ASSUMPTION: operation-name casing follows the existing files you read.
3. One request DTO per variant unless the variable sets are identical.
4. Java picks the `DOC_` constant with the same condition legacy used, in the same order.
5. Add each new file to `allow_paths` in the scope proposal.

## Do not
- Do not add a variant legacy cannot reach.
- Do not merge variants that legacy treats differently, even if the queries look alike.
