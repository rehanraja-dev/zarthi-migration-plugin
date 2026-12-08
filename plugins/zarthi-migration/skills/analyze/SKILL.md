---
name: analyze
description: Trace a legacy Zarthi endpoint and map it to PostGraphile V5. Produces behavior sheet, live schema mapping, security context, feasibility report and scope proposal. Use at phase planned.
---

# analyze

Precondition: active endpoint at phase `planned` (`ledger.py status`). Script form and drafts dir
as in the `migrate` skill. Hard rules: `${CLAUDE_PLUGIN_ROOT}/references/hard-rules.md`.

## 1. Trace legacy (phase planned → traced)
1. Launch the `legacy-tracer` agent. Give it: service, `"<METHOD path>"`, controller file + method
   (from the manifest), `base_sha`, and the template path
   `${CLAUDE_PLUGIN_ROOT}/references/templates/behavior-sheet.md`.
2. Check its sheet: every behaviour cites `file:line`; spot-check two citations with Read
   (offset/limit). Unknowns go under "Open questions" as ASSUMPTION. Do not fill gaps by guessing.
3. Write the sheet to `drafts/.../behavior-sheet.md`, then:
   `ledger.py add-evidence --kind trace --level VERIFIED --claim "behavior sheet" --source "<controller file:line>" --file <drafts>/behavior-sheet.md`
   Record each open question: `ledger.py add-evidence --level ASSUMPTION --claim "<q>" --source "<file:line>"`.
4. `ledger.py set-phase traced`.

## 1b. Test setup check
Check the service's `pom.xml` for a test-scoped test dependency (e.g. `spring-boot-starter-test`)
and whether `src/test/java` exists. If either is missing, unit tests need an `infra_edit` to
`pom.xml`. Ask now, once, in full sentences: approve the pom edit, or waive unit tests with
`ledger.py add-deviation --summary "tests waived: <reason>"` (the user approves it). `set-phase
validated` refuses without unit-test evidence or an approved waiver.

## 2. Write-path decision
If the sheet has any `W*` entry (insert, update, delete, side effect), read
`${CLAUDE_PLUGIN_ROOT}/references/write-paths.md` and `references/patterns/nested-writes.md` now.
Read-only endpoint: skip both.

## 3. Live schema mapping
1. `ledger.py request-approval net_read --env dev --summary "introspect <types> for <endpoint>"`.
   Show the grant text; wait for `approve <id>`.
2. `introspect.py --env dev --types T1,T2,...` for every type, Condition, Filter, OrderBy and input
   type you need. Never trust `postgraphile-v5/schema.graphql` (stale). Exit 75 →
   `ledger.py set-phase blocked:db --reason "<env unreachable>"` and stop.
3. Per legacy call `C*` in the sheet:
   - Look for an existing document (Grep `graphql-documents/`). Reuse only if it already returns
     exactly what is needed. Shared document needing a change → new document (PR #1217 lesson).
   - Id columns: `condition:` when the Condition type has the field; `filter:` only when it does not.
   - Legacy branches on state → one document per variant: `references/patterns/state-variant-documents.md`.
   - Legacy reads a view → `references/patterns/view-replacement.md` (every computed column).
   - Table chosen at run time → `references/patterns/dynamic-tables.md`.
   - Missing filter/orderBy → Java fallback (fetch-all); estimate volume; note the 30 s timeout.
4. If another env matters (stage), compare with `introspect.py --env dev --diff-env <env>` (needs
   `net_read` for that env too).

## 4. Security context
Read `${CLAUDE_PLUGIN_ROOT}/references/zarthi/security-context.md`. Decide and cite:
- appId: `null` when the caller sends `X-App-Id`, else the service key; compare with the class convention.
- Behaviour with and without `x-user-id` (`x-skip-permission: true` when absent).
- Service-key RLS scope per table. Verifying needs `db_read` (ask; the user may decline). Without
  it, record the scope as ASSUMPTION.
- Columns legacy hid per role: PostGraphile does not enforce node permissions; keep the Java check.

## 5. Feasibility report
Fill `${CLAUDE_PLUGIN_ROOT}/references/templates/feasibility-report.md` into
`drafts/.../feasibility.md`. Verdict, mapping, schema gaps, security, write path, deviations, risks,
proposed scope, ASSUMPTIONs. Attach it:
`ledger.py add-evidence --kind check --level VERIFIED --claim "feasibility report" --source "analyze" --file <drafts>/feasibility.md`
For each behaviour legacy has that you cannot keep: `ledger.py add-deviation --summary "<what and why>"`.

## 6. Scope proposal (approval moment)
Write the smallest scope that covers the plan to `drafts/.../scope.json`:
```json
{"allow_paths": ["backend/services/<svc>/src/main/resources/graphql-documents/<new-doc>.graphql"],
 "allow_globs": ["backend/services/<svc>/src/main/java/**/dto/graphql/<feature>/**",
                 "backend/services/<svc>/src/test/**"],
 "service_classes": {"<path>/<X>GraphqlService.java": {"allowed_methods": ["<m>"], "allow_new_methods": true}},
 "controller_switch": true}
```
- `controller_switch: true` only for parallel style. In-place: list the service class with the
  methods being rewritten; `allow_new_methods` for adapter methods.
- Never list contract, shared-client, infra or SQL paths.

Run `ledger.py propose-scope --json-file <drafts>/scope.json`. Show the user: verdict, scope,
proposed deviations, ASSUMPTIONs, then the printed grant text `approve <id>`. Stop.

## 7. After the grant
Deviations must be decided before `validated`: ask the user to approve or reject each one now
(`set-deviation <id> approved|rejected` needs a `scope` grant). The ledger refuses `validated`,
`reviewed` and `pr` while any deviation is still `proposed`.
1. `ledger.py apply-scope <id>`.
2. `ledger.py set-phase mapped`.
3. Verdict needs a user decision (non-atomic write, unreproducible column, deviation) →
   `ledger.py set-phase hold:decision --reason "<question>"` instead, and ask in full sentences.

Next: `implement` skill.
