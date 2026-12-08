# Behavior sheet: <METHOD path> (<service>)
Base sha: <sha> · Controller: <file>:<line> `<method>` · Legacy entry: <bean>.<method> (<file>:<line>)

## Inputs
- B1 <body field / header> → <default if absent> — <file:line>

## Database-service calls (in order)
| # | legacy call (path) | request DTO | response DTO | fields used | source |
|---|---|---|---|---|---|
| C1 | POST <path> | <Dto> | <Dto> | <fields> | <file:line> |

## Behaviours
- B2 <branch/condition> → <outcome> — <file:line>
- B3 <ordering/paging rule> — <file:line>
- B4 <null handling per output field> — <file:line>

## Error outcomes
- E1 <trigger> → <status + body> (quirk? 200-null / NPE-500 / 502) — <file:line>

## Writes and side effects (omit if read-only)
- W1 <table/entity, columns, transaction boundary, order> — <file:line>

## Formats
- <field>: <date/number format, timezone UTC?> — <file:line>

## Open questions
- Q1 <ASSUMPTION or unknown> — why it matters
