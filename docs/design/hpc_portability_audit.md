# DLite HPC portability audit

23 December 2026 · Developer app and Python workflows

**Verdict.** DLite can share project identity, worker evidence and review
decisions across sites. The current implementation cannot onboard a machine
by learning its scheduler alone. Site names determine which operations run,
and a working directory has different meanings across launches.

Reviewed `flowcept` at `9e62079` plus the local history and recovery
prototype. Compared the corresponding preparation and refresh changes on
`main` at `12c06e7`. The new history UI is local to the Developer checkout.
Only the Perlmutter calibration below used live remote access for this audit.

## P2 update, 23 December 2026

[Owner history and folder review](hpc_job_history.md) now cover all
three supported sites. A maintainer can calibrate another machine using
the procedure below and commit its scheduler reader, time limits and
fixtures. No user needs to supply a shell command at review time.

| Site | Live read-only reader check | Started launches |
| --- | --- | ---: |
| Polaris | Retained PBS jobs with seven working directories | 13 |
| Aurora | Three PBS IDs, including one queued and one held without a start | 1 |
| Perlmutter | Slurm allocations with 19 working directories | 111 |

Aurora's first preview was incomplete. Its successful owner selection
took 9.35 seconds and the detail lookup took 7.06 seconds. The reader
now has separate site budgets. Replaying Polaris and Perlmutter results
in a disposable history cache produced no duplicate launches or states.
No live simulation folders were inspected or imported.

The P1 preview matched one registered Polaris run and 70 Aurora cases.
Perlmutter accounting showed a completed allocation for a pending record
whose local edit was later than the recorded finish. P1 retained the
catalog status. P2 records the launch independently. The earlier findings
below describe each stage before P2.

## P1 update, 23 December 2026

The [two-step workflow](../ARCHITECTURE.md#two-step-hpc-refresh) now covers
all three supported sites. Projects sharing the same SSH destination share
the scheduler check. Independent `sync` reads only the site database.
Unchanged evidence is omitted between confirmations.

| Capability after P1 | Polaris | Aurora | Perlmutter |
| --- | --- | --- | --- |
| Registered job follow-up | PBS active and retained | PBS active and retained | Slurm queue and targeted accounting |
| Reconcile and sync independently | Yes | Yes | Yes |
| User-wide history and folder review | PBS | Pending | Pending |

Local fixtures exercised the streamed login program with temporary
catalogs on both ends, including retries, mixed projects, separate
accounts and reused job IDs. Live verification of the P1 scheduler
commands is still pending. The earlier findings below describe the
implementation at each audit milestone.

## P0.5 update, 23 December 2026

For the three supported sites, [account setup](../ARCHITECTURE.md#account-setup-and-recorder-updates)
uses the login identity from an existing quota or status connection.
Users can enable the recorder and future updates once per site and account,
defer setup, or revisit it from Storage. The same consent can be given
through the CLI. New batches prepared with the updated DLite skill use
`./submit.sh` on PBS and Slurm. Direct scheduler commands remain unchanged.
Adding another site still requires maintainer calibration and reviewed
commands. No new history reader or folder search is part of onboarding.

## P0 update, 23 December 2026

The Developer checkout now uses the same reviewed [site definitions](../../dlite/tools/dlite_submit.py)
for preparation, login hosts and scheduler selection. The recorder and its
two tables were verified on Polaris, Aurora and Perlmutter through the
app's SSH configuration. Each login host passed an isolated registration
test. The test rejected an unprepared target, accepted a registered target
and kept one row after a retry. No jobs were submitted.

| Operation after P0 | Polaris | Aurora | Perlmutter |
| --- | --- | --- | --- |
| Recorded preparation and submission | PBS | PBS | Slurm |
| Manual and hourly checks | Worker databases, exact IDs and receipts | Worker databases, exact IDs and receipts | Worker databases, active Slurm jobs and receipts |
| Independent site reconciliation and catalog import | Yes | Pending | Pending |
| Owner history and folder review | PBS, batched | Pending | Pending |

For a selected simulation, DLite checks the related worker database and
preparations for that project, site and SSH destination. The hourly planner
selects eligible work and still checks preparations when no worker qualifies.
Receipt matching and worker checks share a scheduler response per source.
Slurm queue absence leaves the previous status intact. Complete PBS history
checks can exceed 256 jobs. Directory matching still requires a complete,
unambiguous result within the original limit. Folder searches remain explicit.

After P0 the next steps were shared two-step reconciliation (P1) and
history and recovery (P2). A maintainer can calibrate a site and
commit the reviewed commands and tests. Keep credentials, account names and
local SSH options out of the repository.

## Capability map before P0

| Operation | Polaris | Aurora | Perlmutter | Another site |
| --- | --- | --- | --- | --- |
| DLite preparation and recorded submission | PBS | PBS | Slurm, helper unavailable at its expected location during the trial | Site rejected |
| Manual check of a selected registered worker DB | Yes | Yes | Yes | Conditional on recorded SSH destination, schema and scheduler evidence |
| Hourly worker DB refresh | Eligible pools | Preparation records only | Eligible pools | No automatic source |
| Check prepared targets in the selected project and site | Yes | Yes | Yes, when registered | No |
| Check known standalone allocations | PBS | PBS on selection | Active Slurm queue, with matching identity and directory | Partial manual support |
| Reconcile site observations, then pull the site DB independently | Yes | No | No | No |
| Owner launch history, folder badge, inspection and confirmed import | PBS prototype | No | Audit preview only | No |

These are code capabilities. Installed helper versions and live site ledgers
were not established for all three machines. Preparation records a project
event first and can retry a failed site registration. Only a DLite submission
wrapper checks that preparation. Native submissions can bypass recording.
A submitted allocation, a worker claim and a finished simulation are distinct.

## Evidence and priority before P0

1. **Make scheduled checks agree with manual checks.** In disposable
   [submission fixtures](../../tests/test_dlite_submission_sync.py) with
   mocked scheduler responses, an Aurora pool with one active worker yielded
   one preparation check, zero worker checks and zero scheduler calls hourly.
   Manual selection returned one worker observation. A Perlmutter standalone
   simulation with a site receipt and no local job ID or log showed the same
   gap. Manual review found the pending allocation. The [app source
   list](../../dlite/menubar/Dashboard.swift#L181), [Aurora
   dispatch](../../dlite/menubar/status_sync.py#L580) and [automatic
   filter](../../dlite/menubar/status_sync.py#L74) implement different choices.
   Slurm queue absence alone cannot determine the outcome of a finished job.
2. **Separate site identity from scheduler behavior.** Site tables in the
   [submission tool](../../dlite/tools/dlite_submit.py#L22), [registration
   reader](../../dlite/menubar/status_sync_prepared.py#L12) and [SSH
   configuration](../../dlite/menubar/remote_quota.py#L15) duplicate the
   same three sites. A fourth site failed preparation in a disposable test.
   [Registration](../../dlite/adapters/job_preparation.py#L9) uses a fixed
   host while [selection](../../dlite/menubar/status_sync_plan.py#L165)
   can honor a different SSH destination. One site and authenticated account
   must identify both ends of a sync. Use the same native job ID parser
   throughout. The [submitter](../../dlite/tools/dlite_submit.py#L201)
   accepts PBS IDs such as `12[3].server` that the preparation and receipt
   readers reject.
3. **Remove Polaris routing assumptions before sharing history.**
   [Reconciliation](../../dlite/menubar/status_sync_submissions.py#L310)
   names Polaris, and the [site store](../../dlite/menubar/status_sync_store.py#L52)
   embeds PBS. [History](../../dlite/core/hpc_history.py#L63) accepts only
   Polaris and tracks freshness per machine, despite job and decision rows
   having owners. [Inspection](../../dlite/menubar/folder_actions.py#L21)
   always connects to Polaris and [import](../../dlite/core/folder_recovery.py#L141)
   stamps Polaris. Enabling extra buttons alone could misroute inspection.
   Keep site and owner on every selection, preview and confirmation.
4. **Avoid losing a busy account's history.** With 257 synthetic PBS IDs,
   directory discovery followed by history produced zero jobs and an
   incomplete result. History first returned all 257 in two detail batches.
   The [shared snapshot](../../dlite/menubar/status_sync_polaris.py#L187)
   reuses a capped selection. Collect the bounded batches once, then limit
   directory matching separately. Track complete checks separately from
   partial attempts. Automatic inventory also requires eligible Polaris
   work and skips explicit SSH host overrides. A site-level scheduled check
   is needed to discover jobs when no known runs remain active.
5. **Keep ordinary checks inexpensive.** Manual selection expands to
   unambiguous members of the same registered worker database on the same
   destination. Hourly plans filter eligible cases. Routine checks avoid
   directory scans and log searches, though [receipt matching](../../dlite/menubar/status_sync_submissions.py#L22)
   and scheduler discovery can resolve path components on the remote filesystem.
   Keep path comparison lexical after validating site aliases. Preserve
   the submitted path. Retain explicit inspection and insert-only confirmation.
6. **Check branch parity.** The Developer [worker reader](../../dlite/menubar/status_sync_remote.py#L76)
   also supports `runs.case_dir` and current Slurm claim-event matching.
   That fallback is absent from the reviewed `main` revision. A pool with
   only this layout may behave differently between builds.

## Perlmutter calibration

Read-only trial on 23 December around 09:42 UTC. The sample covered the
authenticated user's preceding 14 days. One allocation query and a current
queue check were followed by a targeted accounting query for ten ambiguous
records. No simulation directories, logs, job scripts or outputs were opened.
No allocations were requested. No project, site or app history rows were
written by the trial.

| Observation | Consequence for onboarding |
| --- | --- |
| Slurm 25.11.9 exposed `sacct`, `squeue`, `Cluster`, `User`, `JobID`, `JobIDRaw`, `SLUID`, times and `WorkDir`. | Use the Slurm reader, preserve array indices, exclude step rows and distinguish requeues using the available identity fields. |
| The default Python reported 3.6.15. Explicit Python 3.11 worked with SQLite. | Probe the interpreter used by each helper. The streamed status reader needs Python 3.9 or newer. |
| A June 2026 legacy machine profile reported success. The submission helper and operations DB were unavailable at the checked DLite and legacy locations. | Enable read-only history independently of site recording. Verify the deployed recorder separately. |
| The login home and its physical spelling differed. Home accounted for 56 starts. | Learn both home spellings once per account. Preserve these launches in history and exclude the exact home directory from recovery. Never discard all subdirectories of home. |

The [NERSC monitoring guide](https://docs.nersc.gov/jobs/monitoring/)
documents the allocation query and the 31-day query limit. The
[Slurm accounting reference](https://slurm.schedmd.com/sacct.html)
describes duplicate records, job identity, steps and working directories.
The 14-day pilot window also fits [ALCF PBS history](https://docs.alcf.anl.gov/running-jobs/working-with-pbs/).
Check actual retention separately on each new site.

| Evidence | Count |
| --- | ---: |
| Slurm allocation records | 128 |
| Cancelled before a recorded start | 17 |
| Distinct starts with valid times | 111 |
| Running at the comparison time, also present in the queue | 1 |
| Distinct working directories of started jobs | 19 |

| Working directory classification | Paths | Starts |
| --- | ---: | ---: |
| Direct match to a public DLite simulation or pool directory | 16 | 45 |
| Additional explicit match in site-qualified `target_pool_root` metadata | 1 | 5 |
| Account home | 1 | 56 |
| Software tree referenced by executable and template metadata | 1 | 5 |

All ten launches from the two paths requiring further review were named
`interactive`. Several job IDs appeared against different simulation paths
in the local catalog. The interactive allocation's working directory can
therefore be a poor guide to where its cases executed. The software tree
remains an ambiguous hint. The sample established **no confirmed missing
simulation folder**. It cannot establish that every simulation is recorded.

## Proposed learning phase for each site and account

1. **Identify the site.** Read an existing [machine profile](../../dlite/tools/datamak_hpc_acceptance.py#L707)
   when available. Verify the SSH endpoint, authenticated owner, cluster,
   scheduler commands, usable fields, interpreter, known DLite locations
   and home aliases. Record each capability as observed, unavailable or
   untested. Do not assume Slurm when a scheduler is unknown.
2. **Calibrate on metadata.** Take a bounded owner-only history sample.
   Compare current queue identities with accounting. Test the site-specific
   job IDs and timezone. Compare normalized working directories against
   explicit site-qualified simulation and pool paths, including
   `target_run_directory` and `target_pool_root`. Treat conflicting paths
   as unresolved. A job name or a shared path cannot establish a case.
3. **Preview the difference.** Keep every proven launch in history. Suppress
   registered roots and exact account homes. Keep shared launch and software
   directories in history when evidence is ambiguous. Show a folder alert
   only for a plausible uncataloged simulation location. Require explicit
   selection for bounded metadata inspection and confirmation before adding
   records. Keep existing records unchanged.
4. **Reuse the result.** Persist a reviewed site definition separately from
   account-specific facts. Recheck capabilities after a host, owner or
   scheduler change. Use one owner query per site across projects, an
   overlapping incremental accounting window and targeted checks of active
   jobs. Preserve prior observations on partial failures and deduplicate
   unchanged evidence. Keep acceptance results documentary.

Use Perlmutter as the Slurm reference and Aurora as the check that the PBS
reader works independently of Polaris. The original calibration was read-only.
The later P0 installation is described above.
