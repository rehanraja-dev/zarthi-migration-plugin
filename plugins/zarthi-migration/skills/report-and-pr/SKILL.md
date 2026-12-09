---
name: report-and-pr
description: Build the final Zarthi migration report and PR body from the ledger, commit user-chosen files with git_safe.sh, and push after approval. User-invoked at phase reviewed.
disable-model-invocation: true
---

# report-and-pr

Precondition: phase `reviewed`. Script form and drafts dir as in `migrate`.
A `closed:no-change` unit has no PR: its report is `ledger.py closure-report` ("PostgreSQL-backed
(approved exception)", no Java reimplementation). Never present it as a migration or count it as
Java-migrated in a summary.

## 1. Collect from the ledger
`ledger.py status --json`. Take: endpoint, style, `base_sha`, phase history, evidence (claims,
levels, kinds, sources, hashes), approvals used, deviations with status, side effects. Do not use
memory or chat history as a source; the ledger is the record.

## 2. Final report
Fill `${CLAUDE_PLUGIN_ROOT}/references/templates/final-report.md` into `drafts/.../final.md`.
- Parity table: one row per behaviour id in the sheet, with the evidence level used.
- Open items, mandatory:
  - every evidence entry with level `ASSUMPTION`;
  - every deviation with status `proposed` and rejected deviations that still affect behavior;
  - any endpoint parity waiver, its decision reference and the missing verification;
  - the `validated:unit-only` reason, if that was the phase;
  - side effects without completed cleanup;
  - reviewer findings still open.
- Mutation or mixed endpoints: fill the template's mutation section from the ledger's
  `classification`, `mutation_fields`, `mutation_test` and evidence — database function(s), GraphQL
  field, document and operation, input/output mappings, side effects (incl. triggers), transaction
  assumptions, validation level reached (`ledger.py status`), deviations, outstanding approvals.
  For REST writes, also include each scenario's legacy capture, migrated capture and comparison
  hashes, environment, code refs, fixture sets, normalization and cleanup status.
Attach: `ledger.py add-evidence --kind check --level VERIFIED --claim "final report" --source "report-and-pr" --file <drafts>/final.md`.

## 3. PR body
Fill `references/templates/pr-body.md` into `drafts/.../pr-body.md`. Same open items. No AI
attribution: no `Co-Authored-By`, "Generated with", "Claude", "Anthropic" or
`noreply@anthropic.com` anywhere (config `attribution_patterns`).

## 4. Choose files
1. `audit_diff.py --endpoint <svc>/<slug>` (must exit 0).
2. `git status`. Show the changed files. Ask the user which files to commit, in full sentences.
3. Commit only the files the user names. Never add unrelated files.

## 5. Commit
1. `git_safe.sh branch-check` (personal branch `<task-branch>--<name>`, never base, development or
   production).
2. Write the commit message to `drafts/.../commit-msg.txt`: plain prose, what and why, no attribution.
3. `git_safe.sh commit --message-file <drafts>/commit-msg.txt -- <path1> <path2> ...`
   It rejects attribution lines and paths outside the manifest unless listed explicitly.
4. Show the staged list it prints.

## 6. Push (approval moment)
1. `ledger.py request-approval push --summary "push <branch>"`. Show the grant text. Wait for
   `approve <id>`.
2. `git_safe.sh push` (never `--force`; consumes the approval).

## 7. Pull request
Confirm the task branch with `git_safe.sh pr-base-check`. If the user requests an early
review while validation is open, use a draft PR with the blocker described and keep the ledger
at its actual phase. Target the task branch. Give the user the body path and:
`gh pr create --base <task-branch> --head <branch> --title "<title>" --body-file <drafts>/pr-body.md`
Run it only if the user asks you to (the guard will ask too).

## 8. Advance
After the PR exists: `ledger.py set-phase pr`. After the user confirms the merge:
`ledger.py set-phase done`.
