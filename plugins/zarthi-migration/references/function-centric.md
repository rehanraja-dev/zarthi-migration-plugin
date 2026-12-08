# Function-centric units (load when the work starts from anything other than a REST endpoint,
# or when the unit uses a database function)

A database function may have no REST endpoint: it can be reached through another service's internal
code, an event consumer, a scheduled job, a background worker, or directly in SQL. The REST endpoint
is **optional metadata**, never a prerequisite.

## Start from any input
`ledger.py init <home-service>` with exactly one of: `"<METHOD path>"` · `--function <name>
[--signature "<types>"]` · `--gql-field <field>` · `--document <name>` · `--method
[svc:]Class#method` · `--csv <file> --row N` (column `function`; optional `signature`, `service`,
`assignee`, `task`). Backlog per function: `inventory.py --function F` / `--functions-csv FILE`.

## Invocation map (`trace_callers.py`, read-only git)
Run with the same start input (`--function`, `--gql-field`, `--document`, `--method`, `--endpoint`;
`--ref <base>` for the committed state) and `--json` into drafts, then `ledger.py set-invocation
--file <map.json>`. It walks **up** from every reference (SQL in database-service repositories,
documents using the GraphQL field, `DOC_` constants, raw GraphQL strings) through callers,
database-service routes and `PATH_` constants across services, to the entry points.

Per path: hops (`file:line`), entry kind (`rest-endpoint`, `service-to-service`, `internal-service`,
`event-consumer`, `scheduled-job`, `background-worker`, `direct-database-access`, `unknown`),
mechanism (`postgraphile`, `postgraphile-raw`, `database-service`, `raw-sql`), confidence
(`exact` constant/string links, `heuristic` method-name links), services (db access, document owner,
API, callers). Summary: `multiple-entry-points`, status, shared documents, **possibly dead** paths
(end at code nobody calls, e.g. a kept legacy method in the parallel style).

Status describes where the **logic** lives, not only the transport. Per live path: `legacy`
(database-service / raw SQL), `function-backed` (a PostGraphile call whose root field is a database
function field: the start function's own field = exact; `function_field_patterns`, default
`^app[A-Z]` = heuristic), `migrated` (data/CRUD root fields only; an unclassified field is never
downgraded without evidence). Overall: one category → its name; several → `partial`; no reference
→ `not-referenced` (reimplemented, or reached from SQL/triggers/views/frontend: check, never
assume); no live path → `unknown`. `function-backed` is **never** migrated: start accepts it, and
`set-invocation` refuses a `migrated` map for a function unit. A function-backed path makes the unit
use a database function, so `mapped` needs the strategy decision even for an endpoint unit.

Rules:
- Never invent a path or endpoint. A path without an entry point is `unknown` with the missing
  evidence; it becomes an ASSUMPTION open item. Check the catalog (`db_objects.py function`, triggers)
  when no Java reference exists — the caller may be another function, a trigger, a view or the frontend.
- Verify heuristic links by reading the cited lines before relying on them.
- The service that owns the invocation, the one exposing an API, the internal callers and the
  document owner may all differ; record each (`services`).
- Shared documents or GraphQL fields with several callers: add a new document, never change the
  shared one (call sites counted repo-wide).

## Path scope
`ledger.py set-path-scope --in P1,P3 [--remaining P2]` before `mapped`. Paths not in scope are
recorded as remaining legacy (partial migration is a valid, reported state). Evidence and review
cover every path in scope; reports list the remaining ones. Changing scope after `mapped` needs a
`scope` grant. One unit may change several services; it ships as one PR unless the user says otherwise.

## Strategy decision (units that use a database function)
Keep calling the function (`keep-function`) or move its orchestration into Java with standard
PostGraphile CRUD (`reimplement-java`) is the **user's decision**:
`ledger.py decide-strategy <choice> --rationale "..."` (needs a `scope` grant; `mapped` refuses
without it). Do not assume either. The KT doc places CRUD in PostGraphile and business logic in Spring
and forbids new functions as workarounds; task-291 re-implements functions over native documents —
but an existing function may still be kept for parity reasons. Prepare the decision with:

1. **Function anatomy** from `db_objects.py function <name>` (secrets redacted): validations and
   `RAISE` messages, lookups (e.g. user resolution), each write (table, columns, order), nested
   function calls, `SECURITY DEFINER`, volatility, triggers on written tables (`db_objects.py triggers`).
2. **Comparison** in the feasibility report (template section), with this function's facts:
   KT-doc fit · atomicity (one function transaction vs several CRUD requests vs one nested request
   within depth 3) · security context (`SECURITY DEFINER` skips RLS vs app-key RLS in Java) · error
   message parity · trigger differences (`UPDATE OF`) · the nested function (decide it too) · other
   callers (two implementations can drift if other paths keep calling the function) · parity risk/effort.
3. `set-phase hold:decision --reason "strategy decision needed"` and ask in full sentences.

After the decision: **keep-function** → documents call only that function field (in
`mutation_fields`); parity = input/output mapping and error text. Paths already `function-backed`
need no code change under keep-function (only legacy paths in scope move); under reimplement-java
they are the paths that change. **reimplement-java** → every
anatomy step maps to Java or a CRUD document; atomicity, RLS and error parity are explicit review
checks; any atomicity loss is a deviation the user approves. Never create or modify database
functions (`*.sql` edits need `db_object_edit`).

## Closing a keep-function unit with nothing to change (`closed:no-change`, v0.7.0)
When every in-scope path is already `function-backed`, keep-function means no code change. Close
the unit as its own terminal state instead of simulating mapped → implemented → … → done:
1. `ledger.py record-exception --summary "<the exception to the logic-in-Spring direction, why>"`
   (user scope grant).
2. `ledger.py record-no-change --claim "<why nothing changes>" --source "<file:line>"`: refused unless
   every in-scope path is PostGraphile + function-backed, the scope is empty and git shows the path
   files (hops + documents) unchanged since the unit base.
3. `ledger.py set-phase closed:no-change` re-checks everything: approved keep-function strategy with
   rationale, approved exception, complete invocation map (no unknown/not-referenced status, no
   missing evidence, map traced for this function), explicit path scope, no legacy, dead or unresolved
   in-scope path, no implementation evidence, no proposed deviation, parity `exempt-no-change`.
4. `ledger.py closure-report`: status "PostgreSQL-backed (approved exception)", an explicit "no Java
   reimplementation occurred", the rationale and the invocation evidence. Inventory and
   `status --all` count it separately and never as Java-migrated.
`closed:no-change`, `done` (Java/CRUD migration merged), `rejected` and `superseded` stay distinct.
