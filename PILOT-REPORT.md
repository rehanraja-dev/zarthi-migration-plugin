# Pilot 1 — objectives `GET /module/objective/meeting-details/{id}/v0.0.1` (2026-12-08)

Replay of an endpoint already shipped by hand (PR #2072, now on `production-baseline`), from its
pre-PR commit `465ab3aadb`, in a separate worktree and a pilot-only plugin data dir. The plugin was
not installed as a Claude Code plugin; skills were followed by hand, scripts run directly, approvals
granted by the user in their own terminal with `approve.py`.

## Outcome

| Phase | Result |
|---|---|
| inventory | flagged the endpoint `in-progress` on newer refs (duplicate-work detection works) |
| traced | legacy-tracer (sonnet, ~48k tokens): ~85% of hand findings; gaps flagged as ASSUMPTION, none guessed; citations correct |
| mapped | live introspection found `SystemScheduledMeetingsParticipant.userByRefUsersInRecordId` → **1 GraphQL call** instead of PR #2072's 2, no `filter:` on ids |
| implemented | 1 document, 1 DTO, service methods, one-line controller switch; compiles; check_variables clean; audit_diff 0 violations |
| validated | **39/39 meetings identical** to the legacy SQL baseline on all 7 output fields (emulated baseline) |
| review | migration-reviewer (opus, ~151k tokens): 8 findings, 2 major → `hold:decision` |

Approvals used: `net_read`, `db_read`, `scope` (each granted by the user). No guard or gate was bypassed.

## Bugs found and fixed during the pilot
- `sql_readonly.py`: result wrapper `json_agg(t) FROM (...) t` returned a user column named `t`
  instead of rows (silent wrong output). Alias renamed; regression test added. Tests: 149 OK.

## Plugin fixes from the pilot — all 9 applied in 0.2.0 (155 tests OK, `claude plugin validate` passes)
1. `ledger.py set-phase validated|reviewed` must refuse while any deviation is `proposed` (reviewer F1).
2. Skipped unit tests must be a user decision (`hold:decision`), not an ASSUMPTION; `analyze` should
   detect a service without test dependencies up front and ask once (reviewer F5).
3. `legacy-tracer.md`: always read the entity/view behind each repository, follow
   `GenericWebClientService` + database-service `GlobalExceptionHandler` once, and list null-input
   cases (null ids, null booleans, null timestamps) (tracer gaps, reviewer F3/F4).
4. `validate`: replay the edge cases from the sheet (missing id, null times, null user id, hidden
   user) and the caller-`X-App-Id` path; record which app key each replay used (reviewer F8).
5. `gql_replay.py`: batch mode (variables list or bulk document + projection) — per-call replays do
   not scale; the pilot needed a hand-written harness.
6. `introspect.py`: compact output (hide connection argument lists).
7. Reviewer cost: ~151k tokens, partly because Grep/Glob were unavailable to it. Pass it the changed
   files' line ranges and the legacy file list; confirm its tool list.
8. README: the `approve.py` retype prompt; VPN note — TLS to the dev DB needed `utun` MTU ≤ 1200
   (TCP connected but the TLS handshake was dropped at 1500/1380; resets on reconnect).
9. `inventory.py`: `--allow-in-progress` for pilots/replays.

## Open decisions on the pilot endpoint (not plugin issues)
- D1 participant order (PK vs legacy physical order), D2 names from `users` under RLS vs the
  owner-level view — approve or reject.
- Unit tests for objectives require a test-scoped dependency in `pom.xml` (infra_edit).
- Shared code logs the app key at INFO (`PostgraphileHelper.java:27`, client impl) — raise with the lead.

## Next pilot
Run with the plugin installed (`/plugin marketplace add`, `/plugin install`) so hooks are live and
grants are `approve <id>` in chat; pick a write endpoint to exercise `validated:unit-only`.
