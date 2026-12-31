# Verification and scoped repairs

## Start locally

Use `python3 -m dlite.cli doctor --project-uid UID` for the registered
project. For a missing record, check membership and the original sidecar
with [the evidence guide](evidence.md). For an old observation, identify
the affected run and last matching check. Neither finding establishes
that a job stopped or a login expired.

## Preview an authorized live check

Check the exact project, database, site and run UIDs. Recheck after a
switch. For selected runs, use the registered database from
`python3 -m dlite.cli resolve-project UID --field database` and the
recorded machine ID. Supply the selection on standard input yourself.

```sh
python3 -m dlite.menubar.status_sync preview --project-uid UID --source selection
```

```json
{"database_path":"ABSOLUTE_DATABASE_PATH","machine":"SITE","run_uids":["RUN_UID"]}
```

The preview reads remote metadata. The site summary can also include
project registration checks and cached observations for other cases.
Report the selected UIDs separately. This summary has no apply payload.
Avoid `refresh-selection` for a limited repair because it can also import
other observations. The app's refresh actions, `poll`, `sync` and
`reconcile` can write data.

Only for a requested project-wide check, use the applicable supported
source. For example, this checks the default worker database source.

```sh
python3 -m dlite.menubar.status_sync check --project-uid UID --source database
```

Inspect the returned state, skipped counts, unreadable pools and unverified
worker activity. On `connect_required`, ask the user to sign in through
their usual connection and repeat the same preview. Never request a
credential. For `unavailable`, report the missing evidence and the message.
A claim alone cannot establish progress. Keep full previews local.

For a prepared case whose finish predates a catalog edit, DLite needs a
saved worker end and a later fresh check agreeing on pool, case, run path,
attempt, job identity and finish, with a dated start and exit code zero.
Both checks must follow the edit. Leave cases blocked by a retry, review,
checkpoint, ambiguity or insufficient evidence unresolved.

## Apply only an authorized correction

1. Confirm the affected UIDs, shared impact and intended changes. Stop after
   the proposal for a diagnostic request. Never widen a check to get a repair.
2. If `check` returned a `preview`, inspect every `preview.records` UID,
   including unchanged labels that would save observations. Retain only
   approved records, preserving their original evidence and row versions.
   Pass that scoped preview on standard input to
   `python3 -m dlite.menubar.status_sync apply --project-uid UID --source database`
   using the original source. Recheck skipped rows before retrying.
3. For missing provenance, follow the [packet import guide](../../dlite/references/maintenance.md#import-into-a-registered-project).
   Avoid hand edits to SQL or dates, replaying stale packets and broad refreshes.
4. Re-run the same audit. Compare UIDs, statuses, dates, attempt history,
   checkpoint fields and relations against the baseline. Report records
   saved separately from labels changed. Leave jobs and scientific judgments
   untouched.

If no supported correction fits the authorized scope, leave the data intact.
Offer a short report with aliases for projects, sites and runs, the check,
observed time, discrepancy, unknowns and next step. Omit personal details,
absolute paths, credentials and raw logs. Let the user review it before sharing.
