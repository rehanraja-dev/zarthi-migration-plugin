# Approvals

The model can request approvals. Only the user can grant them.

## Request
```
python3 -I ${CLAUDE_PLUGIN_ROOT}/scripts/ledger.py request-approval <class> [--env dev] [--summary "<≤140 chars>"] [--action-hash H]
```
The script prints the id and the exact text the user must type. Show that text to the user
verbatim and stop until they answer. Scope proposals use `ledger.py propose-scope --json-file F`,
which creates a pending `scope` approval.

## Grant (user only)
1. In chat, send `approve <id>` or `deny <id>`. To handle multiple requests, put each command
   on its own line. Inline backticks are optional. Keep the message limited to approval commands.
   The `UserPromptSubmit` hook records each decision. A message containing prose or conflicting
   commands for one ID leaves the approvals pending.
2. In the user's own terminal: `python3 <plugin>/scripts/approve.py grant <id>` (also `list`,
   `deny`, `revoke`). The Bash guard always denies `approve.py` when Claude runs it.

Expiry: `approval_ttl_minutes` (default 240). Scripts re-check approvals and consume single-use ones.

## Classes
| class | covers | reuse |
|---|---|---|
| `scope` | plan approval at `planned`; any later allowlist change; deviation approve/reject | single use |
| `db_read` | read-only SQL via `sql_readonly.py`, one endpoint + env + session | until expiry |
| `net_read` | GraphQL queries via `introspect.py` / `gql_replay.py`, one endpoint + env + session | until expiry |
| `contract_edit` | one exact edit to `backend/shared/**/dto/api/**`, `backend/shared/**/dto/model/**`, `*-apis.yml` | single use |
| `shared_client_edit` | one exact edit to WebClient classes, `postgraphile-client-common`, `spring-services-core` | single use |
| `infra_edit` | one exact edit to `postgraphile-v5/**`, `pom.xml`, `application*`, CI, Docker, k8s, helm | single use |
| `db_object_edit` | one exact edit to `*.sql`, `db/migration/**`, `functions/**`, `policies/**` | single use |
| `push` | one `git_safe.sh push` | single use |
| `net_build` | `run_tests.sh --online` (public Maven artifacts) | until expiry |
| `write_test` | one direct GraphQL mutation with a recorded cleanup plan | single use |
| `endpoint_write` | one legacy or migrated HTTP call bound to the displayed plan, target, fixture set, code ref, snapshots and cleanup | single use |

Edit classes bind to `action_hash` = sha256 of `file_path + "\0" + old + "\0" + new` (Write: of the
full new content). A changed edit needs a new approval.

Run `endpoint_parity.py plan ... --json` and show the sanitized plan before asking the user for
`endpoint_write`. Capture also requires `db_read` for the database environment in that plan.

## Exit codes that mean "ask"
- `77` approval missing or expired: request it, show the grant text, wait.
- `76` offline build miss: request `net_build`, then rerun `run_tests.sh <service> --online`.
- `75` environment unavailable (VPN, DB, git ref): report it; consider `set-phase blocked:db`. Do not retry in a loop.

## Always blocked (no approval exists)
- Edits/writes into the ledger dir, the plugin root, `.claude/settings*`, secret paths.
- Reading `application*.yml|yaml|properties`, `.env*`, `*.pem`, `~/.pgpass` (use `config_get.py`).
- `psql`, `curl`, `wget`, `ssh`, `docker`, `kubectl`, direct `mvn`, `java -jar`, `spring-boot:run`.
- `git push|reset|checkout|commit|add|stash|...` directly (use `git_safe.sh`); `rm`, `sed`, `cp`, ...
- Compound shell commands (`;`, `&&`, `|`, `>`, `$(`, backticks, `&`, newlines).
- Mutations or subscriptions through `gql_replay.py`.
Why: each of these can change shared state, leak a secret or bypass the ledger.
