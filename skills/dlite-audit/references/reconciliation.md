# Verification and scoped repairs

## Live checks

When the request covers a project-wide live check, DLite can read remote
metadata and return a local preview. Use only the applicable source.

```bash
python3 -m dlite.menubar.status_sync check --project-uid UID --source database
```

`database` reads registered Perlmutter worker pools across solvers.
`folders` checks eligible Perlmutter directories, logs and Slurm evidence.
`polaris` checks recorded PBS job IDs. These commands cover the project.
For a narrower request, select the requested cases from the resolved plan
before calling the reader. Keep the full project's ambiguity checks. If the
scope cannot be isolated, report that limitation.

Check the returned state, skipped counts, unreadable pools and unverified
worker activity. A worker claim alone cannot verify a running job. Do not
infer individual outcomes from an allocation's exit. Summarize locally and
keep full previews out of the conversation. The app's status buttons,
`refresh` and `poll` can **write** observations.

For a prepared case whose finish predates a catalog edit, DLite needs a
saved worker end and a later fresh check agreeing on pool, case, run path,
attempt, job identity and finish, with a dated start and exit code zero.
Both checks must follow the edit. Leave cases blocked by a retry, review,
checkpoint, ambiguity or insufficient evidence unresolved. Never change
timestamps to make a preview pass.

## Corrections

1. Identify the exact project, database, shared impact, approved UIDs and
   changes. Separate local catalog fixes from sidecar, registry and remote
   changes. If the request covers only diagnosis, stop after the proposal.
   Follow local backup instructions. For a shared bulk repair, offer a
   timestamped SQLite online backup if one has not already been agreed.
   Verify an authorized backup before proceeding.
2. For verified statuses, use DLite's preview and apply workflow. Inspect
   every `preview.records` UID, including unchanged labels that would save a
   new observation. Retain only approved records with their original evidence
   and row versions. Pass the scoped preview JSON on standard input to
   `python3 -m dlite.menubar.status_sync apply --project-uid UID --source database`
   using the preview's source. Recheck skipped rows before any retry.
3. For dates alone, use the checkout's `dlite.core.timing_evidence` helper
   with a scoped, current row and verified source in a transaction. Keep
   estimates labeled. A timing event should leave the operational row intact.
   For missing provenance, follow `agents/maintenance_protocol.md`. Confirm
   ownership and current evidence, validate the targeted packet with
   `python3 -m dlite.cli validate-packet PACKET` and review its full impact
   before an authorized import. A project refresh dry run counts sources
   only. Avoid replaying stale packets or editing production SQL by hand.
4. Re-run the same audit. Compare IDs, statuses, dates, attempt history,
   checkpoint fields, scientific assessments and relations with the baseline.
   Verify only intended records changed and report the actual counts,
   remaining gaps and any backup location. No simulation launch, file
   cleanup, job change or scientific reclassification is part of an audit.
