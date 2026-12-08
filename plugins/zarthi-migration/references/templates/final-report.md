# Migration report: <unit id> (<home service>)
Branch: <branch> · Base: <base_ref>@<base_sha> · HEAD: <sha> · Phase: <phase>
Unit: <endpoint | function | gql-field | document | service-method> · REST endpoint(s): <list | none>
Function: <name(signature) | n/a> · Strategy: <keep-function | reimplement-java | n/a> (<rationale>)
Entry: <overall entry kind> · Paths changed: <ids> · Remaining legacy: <ids> · Possibly dead: <ids>
Services: <db access / document owner / API / callers> · Access mechanism before → after: <…>

## Summary
<2–3 sentences: what changed, style, documents added, controller switch yes/no.>

## Changes
| file | kind (document / DTO / service / controller / test) |
|---|---|

## Behaviour parity
| behaviour (sheet id) | evidence level | result | evidence |
|---|---|---|---|
| B1 | real legacy endpoint / read-only harness / emulated SQL / unit only | pass/fail | evidence/<file>#<sha8> |

Replays: <env>, sample <N> of <population>, <pass>/<total>; edge cases: <list>.
Unit tests: <run_tests.sh summary line>.

## Mutation section (mutation/mixed endpoints only)
- Classification: <operation> · <write_kind> · <write_mechanism> · triggers <yes/no/unknown>
- Database function(s): <name(signature)> | none · GraphQL field(s): <mutation_fields>
- Document / operation: <file> / <OperationName> · Java path: <controller → service → client call>
- Input mapping: <param → input field (type, nullability)> · Output mapping: <payload field → DTO field>
- Side effects: <tables, trigger effects (UPDATE OF …), external calls>
- Transaction assumptions: <one request / several requests; multi-root-field ASSUMPTION>
- Validation phase <phase> · live test <plan hash, fixtures and cleanup status or reason pending>
- REST write evidence for each scenario <env, code refs, fixture sets, legacy and migrated capture hashes, comparison hash, normalization, cleanup status>
- Outstanding approvals: <list> | none

## Review
Reviewer findings: <count> (<resolved>/<open>); re-derived behaviours: <ids> — <match?>.

## Approvals used
| id | class | env | granted_by | summary |
|---|---|---|---|---|

## Side effects on shared envs
- <env, what, ids, cleanup status> | none

## Deviations
- D<n> <summary> — <approved|rejected|proposed (OPEN)>

## Open items
- ASSUMPTION: <claim> — <how to verify>
- <proposed deviation awaiting decision>
- <validated:unit-only reason, if so>
