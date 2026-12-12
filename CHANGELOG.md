# Changelog

All notable changes to Marvin Pilot are documented here.

## 1.1.0

- Prefer the database for accounts with stored database access. API-only accounts
  keep using the API. Set `config engine api` to opt out or use `--engine api` once.
  Browser approval now binds the engine and database destination.
- Share absence checks for independent database creates while verifying and
  journaling each conditional insert before sending the next.
- Rename one generated project occurrence without changing the recurring project.
- Combine compatible plans and resolve hierarchy across the whole preview.
  Preserve explicit zero-minute estimates.

- Support reviewed one-day echo completion with a linked successor and paired undo.

- Fill exact generated-occurrence series/date identity during compact draft preparation,
  using the selected document's live scheduled day rather than its ID prefix. Explicit
  identity is never silently corrected, and echo/coupled-feature guards remain active.

- Generate a standalone HTML snapshot for ordinary `visualize PLAN` runs and exit after
  opening it. Keep the local server for `--edit`, `--allow-apply`, the file chooser, or
  explicit live previews with `--serve`.

- Add a database engine with account-bound OS-keyring credentials,
  batched authoritative reads, per-document CAS bulk writes and receipt-backed recovery.
  Approval and impact limits remain unchanged. Recovery writes remain sequential.

- Add read-only `context search --live` for current categories/projects, with account
  verification, ranked candidates, hierarchy warnings, and no cache (#23).

- Label the unmodified preview Current state, including single-state and mobile views.

- Use action-first preview badges (Mark done, Delete, Rename, Move, Create, Edit) and an
  After applying heading. Receipt-backed applied views retain past-tense result labels.

- Autosave inline edits per title/subtask, merge independent tabs and local servers, and sync
  open previews without replacing focused text. Retain feedback across reloads/restarts, retry
  uncertain saves idempotently, and show a compact save status instead of Save/Discard controls.

- Allow create-revert when the only change is late assignment of the initial native CouchDB
  revision. All fields, known revisions, and later revisions retain conflict protection.

- Add opt-in `visualize --edit` with click-to-edit After titles and subtasks. Autosave exact-ID,
  text-only feedback (including unparsed Marvin syntax) for AI reconciliation and a second
  validated preview. No status/action changes, exclusions or subtask add/remove controls;
  the source plan stays unchanged and pending feedback cannot be applied (#18).

- Create an ordinary task already completed with operation-level `completedAt`, historical
  completion/subtask timestamps, history-day verification, and exact receipt-backed revert (#21).

- Distinguish proposed completion/Trash actions from current state, show history-day movement,
  and align toolbar buttons and completed checkmarks (#17).

- Explain misplaced ordering fields and support order-only compact drafts without `after` (#20).

- Preserve explicit null clears and before-value presence when refreshing a reviewed plan.

- Fix draft preparation and live refresh of ordered same-target operations, including
  backup-only projection and initial-only concurrency locks.

- Reuse running visualizer sessions for the same inputs and live-reload watched plans, context
  plans, backups, and receipts while preserving review state.
- Add optional `visualize --allow-apply` with account pinning, exact-file freshness checks,
  live preflight, explicit browser confirmation, CSRF protection, and the usual recovery receipt.
- Make Preview/Changes transitions atomic and preserve expansion, selection, filters, and scroll.

## 1.0.1 — 2026-09-18

- Fix the PyPI description's mascot image and documentation links by using public absolute URLs.
- Fix GitHub release asset upload when the publishing job runs without a checkout.

## 1.0.0 — 2026-09-18

First public stable release.

### Highlights

- Strict, account-pinned change plans with offline and live validation.
- Compact draft preparation and verified live context for Today and project workflows.
- Task, project, category, subtask, recurrence, and historical-completion changes.
- Hierarchical before/after visual review with operation filters and detail views.
- Interactive approval and configurable bounded unattended apply.
- Integrity-checked receipts with full and selective conflict-aware revert.
- Backup-powered historical project analysis without uploading backup data.

### Known limitations

- Marvin Pilot cannot preserve every coupled or undocumented Amazing Marvin feature.
- Pilot-managed deletion uses Marvin's permanent document API and depends on the private receipt
  snapshot for recovery; deleted items do not appear in Marvin's native Trash UI.
- Installation and live use require Python 3.11 or newer and an Amazing Marvin account with API
  access enabled.

Back up Marvin before first use. See the README safety model and contract-test runbook before
relying on Marvin Pilot for important workflows.
