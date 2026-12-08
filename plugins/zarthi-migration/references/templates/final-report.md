# Migration report: <METHOD path> (<service>)
Branch: <branch> · Base: <base_ref>@<base_sha> · HEAD: <sha> · Phase: <phase>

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
