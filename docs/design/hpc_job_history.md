# HPC job history and simulation recovery

## Find missed launches

In **Simulations → Review folders → Check history**, choose Polaris,
Aurora or Perlmutter. Each check covers the authenticated account on
one site. Its results go to the local history cache. No simulation
folders, scripts, logs or outputs are opened.

- **Polaris and Aurora** select retained PBS jobs using `qselect -x -u`
  and fetch `qstat -x` records in batches of up to 256 IDs. Exact status
  checks reuse those records when available. The selection and detail
  budgets are three and five seconds on Polaris, and 20 and 14 seconds
  on Aurora. A queued or held job without a start stays out of history.
- **Perlmutter** uses one allocation-only `sacct` query, initially for 14
  days. Subsequent queries start six hours before the last complete check
  for this account, capped at 14 days. They exclude steps and jobs with
  no recorded start. The [Slurm accounting fields](https://slurm.schedmd.com/sacct.html)
  preserve array indices and distinguish requeues and reused job numbers.
  History is independent of the targeted `squeue` and `sacct` checks
  that reconcile known simulations.

The [history reader](../../dlite/menubar/status_sync_history.py) matches
receipts in the personal operations database by machine, scheduler, job ID,
root and submission time within two minutes. An unavailable receipt database
does not prevent discovery. The [local cache](../../dlite/core/hpc_history.py)
compares site-qualified roots across public catalogs, including
`target_run_directory` and `target_pool_root`. Only Polaris treats
`/grand/` and `/lus/grand/projects/` as alternate spellings of the same
prefix. Exact login homes, known folders and ambiguous Slurm launch
locations such as interactive-only and software directories stay in
history without creating routine suggestions. A missing job link alone
does not trigger review.

The Mac stores `folder_history.sqlite` in the DLite configuration directory.
The launch key in `hpc_jobs` includes site, owner, scheduler ID, submission
and start times, Slurm cluster and SLUID where available. `job_states`
stores only changes. `history_source` records check times, `account_homes`
stores home aliases and `folder_review` holds site and account decisions
and previews. The first write upgrades an existing cache in a transaction.
A partial check keeps prior launches, displays a warning and leaves the
last complete check time unchanged.

An hourly poll with an eligible project on the default site connection
can collect history once across the batch. A complete check is fresh for
five minutes. An incomplete check has a 30-second retry delay. Manual
Refresh can reuse an existing Polaris owner query. Prepared-only pulls,
database-only sync and local badge updates skip history queries. Use
**Check history** when there are no active targets.

## Review possible simulation folders

The goal is to help each user locate their own missing simulation folders.
Use the authenticated account on each site and compare its job history
with that user's accessible catalogs. Keep suggestions and review decisions
separate by site and account. A shared allocation name does not establish
ownership or DLite project membership.

In **Simulations**, the number to the right of the refresh arrow opens
**Review folders**. Its background is green while folders remain in the
list and gray at zero. Three jobs submitted from one path
produce one suggestion with three job IDs. Keep distinct launches in the
history. A directory can contain several cases. Show jobs without a usable
path in the job history without raising a folder alert.

1. **Detect automatically.** Reuse scheduler and database results. Compare
   the recorded submission directory and consistent output/error paths to
   known roots. Keep the source of each hint. Show a candidate
   only when the exact directory is absent from the catalog. No filesystem
   probes, log reads or additional scheduler queries for the badge.
2. **Review locally.** Show the folder name, job count and latest start.
   Expand a row for its full path, account, evidence and job IDs.
   **Job history** keeps all launches available separately.
   Opening the list reads cached data across projects.
   Offer **Inspect selected**, **Ignore** and **Later**. Keep seen and
   deferred items in the count until ignored or recovered. Resurface
   an ignored path only on materially new evidence, such as a newly
   identified case. Repeating a poll or resubmitting alone leaves it ignored.
3. **Inspect on request.** Read only known metadata files at selected paths,
   such as `datamak_pool.json`, `datamak_lite.json`, `pool_manifest.json`
   and `pool.db`. Use declared case directories and IDs to distinguish a
   submission folder from simulation folders. Report inaccessible, missing
   or ambiguous evidence. Do not traverse a filesystem or copy run outputs.
4. **Preview and confirm.** Show existing records to leave untouched,
   missing links to add, proposed new simulations and unresolved cases.
   Require a confirmed project for new simulations. Recheck for duplicates
   immediately before inserting approved records. Keep **Recover from files**
   on a known simulation for explicit status recovery.

The [inspection helper](../../dlite/menubar/folder_inspection.py) accepts
only cached paths under the matching account. It limits JSON files to
1 MiB each, `pool.db` to 64 MiB and pools to 512 cases. It reads an
immutable SQLite snapshot, which can omit recent WAL changes. Inspecting
shows metadata and proposed records. It does not refresh worker status.

[Confirmation](../../dlite/core/folder_recovery.py) rechecks the local
project and proposed insertions under a write lock. Missing records start
with unknown operational status. A matching full job ID on a target or a
verified receipt allows an append-only `hpc_job_link` event for that
entity in the registered project. A pool receipt alone creates no case
links. Recovery never replaces existing statuses or restart metadata.

## Proposed site records for a later phase

Keep a job inventory in each site's `operations.sqlite`, with a read-only
view of the combined history on the Mac. Keep unmatched jobs outside the
project catalogs. The [current submission records](../ARCHITECTURE.md#hpc-submission-records)
already track known targets. Use those as evidence instead of rewriting
receipts or forcing an unknown job into a project.

| Record | Contents |
| --- | --- |
| `hpc_jobs` | One identity per scheduler job. Keep site, scheduler, full native ID including array index, submission time when known, owner, account, name and original discovery source. Check for ID reuse before matching. |
| `hpc_job_links` | One distinct association per job, registered project, target kind, target UID and attempt where known. Record the basis for each link. A pool association alone establishes no worker starts. |
| Execution evidence | Reuse verified observations. Preserve distinct start and end times, resource use and later accounting facts as dated evidence. Distinguish a scheduler restart from a new submitted job. |

Resolve a target UID in its registered project database. Never use a
database-local integer as a cross-database identifier. One simulation may
span several jobs. One allocation may launch many simulations, and one
simulation may run more than once within that allocation.

Prefer an exact receipt or a worker claim carrying both job ID and case
identity. Treat submission directory, output paths, job name, account and
timing as clues. Even a unique submission path may name a shared launcher.
Store path source separately from the verified simulation directory. Leave
unknown fields empty. Do not retain raw environment variables or commands.

**Insert-only recovery.** Never update or replace an existing simulation,
status, checkpoint, receipt or link during backfill. A retry with unchanged
inputs must insert zero rows. Report conflicts for review. Keep routine
status reconciliation separate from historical imports.

For WEST 65683, a PBS finish for 8075316 and interrupted workers can both
be correct. Job 8075317 can appear in the job list even when the worker
table lacks the IDs needed to confirm individual attempts. Neither
allocation justifies creating 14 simulation records.

## Later milestones

- **Extended accounting and Jobs view.** Use `sbank` for older ALCF gaps and
  charges. Match accounting records to jobs already found in PBS before
  adding missing launches. Show launch history, queue time,
  elapsed time, resources and charges by site, project and allocation.
  Count each charge once. Label per-case shares as estimates. Provide
  date-bounded historical imports and review of unmatched jobs.
- **Targeted refinement.** Use exact step or worker records for
  unresolved attempts. Keep file recovery explicit and limited to the
  requested simulation.

## Resource budget

Keep the minute display reload local. Aim for one SSH session per site per
refresh and an hourly user-scoped scheduler query. Reuse that query for
discovery. Defer daily charge queries. On manual Refresh, check prepared
jobs for the selected project and site and read each linked pool database
once for all its registered cases. Reuse recent scheduler replies. Keep
unrelated worker databases closed. Resume after downtime from the last
successful interval with a small overlap for delayed accounting. Avoid
rechecking finalized jobs unless new evidence arrives. No compute jobs,
continuous polling, routine AI calls, directory scans or output transfers.

## Verification before rollout

Use disposable catalogs to test duplicate sources, repeated imports, shared
submission directories, job ID reuse, a requeued job, pool retries, a job
cancelled before launch, missing locations and unlinked projects. Verify
that every existing record remains unchanged. Check account isolation,
grouped paths, ignored suggestions and zero filesystem probes before an
inspection request. Count scheduler calls, pool
opens and transferred bytes for a selected pool and a repeated refresh.

## Facility guidance

- [ALCF PBS history](https://docs.alcf.anl.gov/running-jobs/working-with-pbs/)
  currently covers two weeks. [ALCF job scripts](https://docs.alcf.anl.gov/running-jobs/example-job-scripts/)
  explain what the submission directory means.
- [ALCF sbank-list-jobs](https://docs.alcf.anl.gov/account-project-management/allocation-management/not_in_nav/sbank-list-jobs/)
  supports filtering by user, job and time. Check the installed field list
  before assuming a path is available.
- [NERSC monitoring](https://docs.nersc.gov/jobs/monitoring/) describes
  `squeue`, `sacct` and the 31-day limit per accounting query.
  [Iris](https://docs.nersc.gov/iris/iris-for-users/) can supply additional
  job-step details for manual investigation.
