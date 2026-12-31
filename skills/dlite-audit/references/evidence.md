# Investigate only the relevant findings

Use commands below after `python3 -m dlite.cli`. With an unregistered profile,
replace `--project-uid UID` with its JSON path. These reads leave the catalog
unchanged. The CLI can record local usage metrics if the user enabled them.

## Missing or duplicate simulations

- `project-summary --project-uid UID` counts simulations by recorded label.
  Uppercase and lowercase labels can appear separately. Check omitted counts.
  `find-runs --project-uid UID --pool-uid POOL --state prepared` matches a
  raw label case-insensitively. Follow the cursor before claiming completeness.
- `project-coverage --project-uid UID --json` counts linked objects one step
  outside direct membership. A pool can span projects. Separate unassigned
  cases from those assigned elsewhere. Zero outside links cannot rule out
  an unlinked case or a missing import. Compare with the expected case list.
- In a legacy single-project catalog, all entities can be visible without
  explicit membership. The first direct project link or a second project can
  hide other records. Before changing membership, compare the visible UID
  sets for every affected project and establish ownership.
- Check pool path, case ID, run directory, machine and attempt before calling
  two entries duplicates. A shared input, a job serving multiple workers or
  a repeated name across pools is insufficient. Preserve distinct retries.

## Dates and operational status

The helper uses the dashboard's date reader. Its detail view gives UTC dates.

| Field | What it establishes |
|---|---|
| `activity_at` | Dated execution evidence described by `activity_source`. A start or progress record cannot establish a finish. |
| `observed_at` | When the status was checked. A check today can describe an old run. |
| `updated_at` | When DLite changed the record, including a recovered timing event. |

- `prepared_with_worker_end` means a matching worker end is recorded. Verify
  the outcome and look for newer work before recommending a status change.
- `stale_activity` uses the dashboard's observation time and review decision.
  A matching worker check or dated legacy status check can establish freshness
  without establishing progress. A check for an earlier attempt, an output
  timestamp or a catalog edit cannot refresh the current attempt.
- `estimated_activity` uses file or log modification evidence. Copies and
  postprocessing can move these dates. `completed_without_activity_date`
  means no usable activity date was found. Leave unknown dates empty.
- For a specific incident compare the same instant in UTC and the user's
  time zone. A later edit or poll alone is normal. Check which date the UI
  actually sorts by before proposing a data repair.
- Compare `observed_at` with the scoped `find-runs` and `restart` reads.
  A missing queue entry cannot establish completion.
- `invalid_metadata` means the simulation metadata could not be read as a
  JSON object. The helper skips its date and checkpoint checks. Identify
  the authoritative source before proposing a replacement.

## Attempts, checkpoints and provenance

Use `entity-evidence --project-uid UID --entity RUN --topic restart`.
Check `attempts_omitted`. Recent history can miss short attempts between polls.

- For `attempt_conflict`, match the current pool, case, worker, segment,
  attempt and job to the observation. Keep older checkpoints with their own
  attempts. Distinguish the donor's original checkpoint, the file actually
  loaded and the current attempt's saved restart. Verify the relationship
  from `lineage` and the source evidence. Preserve donor history.
- `partial_checkpoint` means only a path or only a saved step is recorded.
  `saved_ahead_of_completed` needs a same-attempt comparison. A completed
  step ahead of the saved step is normal. Filenames alone cannot prove
  availability or restartability. Check `files` and `archive` topics for
  history and restart exclusions before recommending recovery.
- `project-status --project-uid UID --json` gives catalog-wide attention
  categories within the project, including warnings, missing pool receipts,
  discovered folders and figure warnings. Inspect representative UIDs with
  the `lineage` topic or `report --project-uid UID --entity ENTITY`. Check
  input, simulation, analysis, plotted output and document links against
  the authoritative sidecars. A membership link alone proves no lineage.
