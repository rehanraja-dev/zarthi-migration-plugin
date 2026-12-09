# Hard rules (always apply)

1. Port only what legacy does. Never add, fix or "improve" behaviour. Legacy quirks (200 with null
   fields, NPE→500, 502 on decode failure) are reproduced, not fixed. Any difference is a deviation:
   `ledger.py add-deviation`, then the user decides.
2. Reuse active dev read grants within their migration, environment and session. Gather new
   requests with `ledger.py approval-plan <ids...>` and show one plan for the phase. The user
   grants the listed actions. Every live write still uses its own exact single-use approval.
3. Never print, log, copy or put in argv any secret (app trusted key, passwords, tokens). Read config
   with `config_get.py`; never open `application*.yml|yaml|properties` or `~/.pgpass`.
4. Every claim is VERIFIED (file:line, query id, evidence hash) or labelled ASSUMPTION. ASSUMPTIONs
   go to the report as open items.
5. Use the approved migration scope. Include `local_test_pom` and `local_test_sources` in the
   scope if you want scratch tests or the test-scoped Spring Boot starter. Keep those files out of commits.
6. Phase changes only via `ledger.py set-phase`; never edit ledger files by hand.
7. Introspect the live schema per env (`introspect.py`); committed `postgraphile-v5/schema.graphql` is stale.
8. Prefer `condition:` over `filter:` on id columns (filter casts ids to text: 5–12 s vs ~0.3 s).
9. Never rename or edit a shared `.graphql` document (>1 call site); add a new document instead.
10. Document variables must match DTO field names and schema types; run `check_variables.py`.
11. No `Map` request/response DTOs except dynamic tables (`executeRawQuery` + `DynamicGraphQLParserService`).
12. Never build a cache; PostGraphile already has a Redis query cache with CDC invalidation.
13. Unit tests mock PostGraphile: they prove wiring, not parity. Parity needs replay evidence.
14. Compare as typed JSON, NULL-safe. Never psql `--csv` (NULL renders as "").
15. One plain command per Bash call. No `;`, `&&`, `|`, redirects or `$(`. Git writes via `git_safe.sh`.
16. No AI attribution in commits or PRs. Commit only files the user chose. Push needs approval.
17. Use `git_safe.sh pr-base-check` before preparing a PR. Check the latest task parent and
   reapply only the migration commits on a fresh branch if the parent was rewritten.
18. Record blocked or incomplete dev tests and their cause. Use a draft PR while evidence is
   pending, or record a lead-approved waiver with its decision reference.
19. Run live writes in the main session on approved dev targets with registered fixtures and a
    reversible cleanup plan. A direct GraphQL mutation uses `gql_mutation_test.py --execute` and
    its exact `write_test` grant. A REST write uses `endpoint_parity.py capture` and its exact
    `endpoint_write` grant. Each grant is single-use. Both scripts require `db_read` for snapshots.
    Schema reads never authorise writes.
20. For REST writes, capture legacy HTTP evidence before changing production code. Check the
    planned pair of starting records and the cleanup plan before the first write. When the lead
    explicitly approves proceeding without live parity, record the waiver and report
    `validated:parity-waived` with live parity unverified.
