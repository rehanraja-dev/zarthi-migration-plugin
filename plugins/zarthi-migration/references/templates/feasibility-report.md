# Feasibility: <unit id: fn:… | METHOD path | doc:… | method:…> (<home service>)
Base sha: <sha> · Style: <parallel|in-place> · Env introspected: <env> (<date>)
REST endpoint(s): <list | none (optional)> · Verdict: <feasible | feasible with deviations | hold:decision | blocked:db>

## Invocation map (omit for a single-path endpoint unit)
| path | entry kind | entry / route | mechanism | services (db access → callers → API) | confidence | in scope? |
|---|---|---|---|---|---|---|
| P1 | <event-consumer> | <Class#method / route> | <database-service> | <database → objectives → -> | <exact/heuristic> | yes/no |
Status <legacy|function-backed|partial|migrated|not-referenced|unknown> · function-backed: <ids, fields> · possibly dead: <ids> · shared documents: <name (n call sites)> ·
unknown: <missing evidence>

## Strategy (units using a database function) — the user decides
Anatomy: validations/`RAISE` <…> · lookups <…> · writes <table: columns, order> · nested functions <…> ·
SECURITY DEFINER <yes/no> · volatility <…> · triggers <…>
| criterion | keep-function | reimplement-java |
|---|---|---|
| KT-doc fit | | |
| atomicity | | |
| security context (definer vs app-key RLS) | | |
| error message parity | | |
| triggers (`UPDATE OF`) | | |
| nested function | | |
| other callers (drift) | | |
| parity risk / effort | | |

## Mapping (per legacy call)
| call | document (new/existing, call sites) | root field / args | condition vs filter | DTOs | status |
|---|---|---|---|---|---|
| C1 | <name>.graphql (new) | <allX(condition:{...})> | condition | <Req>/<Resp> | VERIFIED <evidence> |

## Schema gaps
- <missing field/filter/orderBy> → <Java fallback (fetch-all) + volume estimate> | <hold>

## Views and computed columns (omit if none)
- <view> → <column>: <how reproduced> — <evidence>

## Security context
- Tables + service-key scope: <t: 1|2|3> (<VERIFIED db_read id | ASSUMPTION>)
- appId: <null (caller sends X-App-Id) | service key> — <source>
- Without `x-user-id`: <behaviour>

## Write path (omit if read-only)
- Legacy transaction boundaries → mutation documents; nested limits hit? triggers `UPDATE OF`?
- Atomicity change: <none | describe → deviation>

## Proposed deviations
- D<n> <summary> — why legacy behaviour cannot be kept

## Risks
- <performance (filter on ids, 30 s timeout), volume, env drift>

## Proposed scope (sent with `ledger.py propose-scope`)
- allow_paths: <new .graphql files>
- allow_globs: <dto/graphql/<feature>/**, src/test/**>
- service_classes: <file> → allowed_methods <[...]>, allow_new_methods <true|false>
- controller_switch: <true|false>

## ASSUMPTIONs (open items)
- <claim> — how to verify
