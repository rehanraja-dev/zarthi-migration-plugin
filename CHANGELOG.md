# Changelog

## 0.2.0 — 2026-12-08 (pilot 1 fixes)

- `ledger.py`: `validated`, `reviewed` and `pr` refuse while any deviation is `proposed`;
  `validated` needs unit-test evidence or an approved `tests waived: …` deviation.
- `gql_replay.py`: batch mode (`--vars-list`, `--batch-key`), `--explode PATH:alias`,
  `--project`, composite `--id-field a,b`; SQL columns may use the same dotted aliases.
- `introspect.py`: compact output by default (connection args folded, many-to-many shortcuts
  counted); `--full` for everything.
- `inventory.py`: `--allow-in-progress` for pilots/replays of shipped work.
- `sql_readonly.py`: result-row alias can no longer collide with a user column (silent wrong output).
- Guard: `git show|log -p|diff` need a pathspec excluding config/secret files; credential stores
  (`.git/config`, `.netrc`, `~/.m2/settings.xml`, gh hosts, …) are secret paths.
- `legacy-tracer`: read entity/view per repository, trace `GenericWebClientService` and
  `GlobalExceptionHandler`, list null-input cases.
- `analyze`: test-setup check up front; deviations decided before `validated`.
- `validate`: batch replay recipes, record the app key per replay, mandatory null-input cases.
- `migration-reviewer`: legacy file map input, ~60k token budget.
- README: `approve.py` retype prompt; VPN/TLS MTU troubleshooting.

## 0.1.0 — 2026-12-08

Initial version.

- Skills: `migrate`, `analyze`, `implement`, `validate`, `report-and-pr` (user-invoked only).
- Agents: `legacy-tracer`, `parity-runner`, `migration-reviewer`.
- Hooks: edit, Bash and read guards; session start summary; stop audit; prompt-based approvals.
- Scripts: ledger, approvals, config, inventory, introspection, variable checks, read-only replay
  and SQL, diff audit, offline test runner, safe git.
- References: hard rules, write paths, pitfalls, evidence, approvals, patterns, Zarthi context,
  templates.
