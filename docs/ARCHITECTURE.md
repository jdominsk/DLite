# Datamak Lite Architecture

Datamak Lite catalogs simulations and analysis work. Its SQLite project view
connects runs, pools, datasets, restarts, artifacts, and decisions. Projects
can feed the catalog from their existing execution and analysis workflows.

## Components

- [Core](../dlite/core/) owns the catalog schema, project refresh, sidecar import,
  reporting, and project status and lineage queries.
- [Adapters](../dlite/adapters/) turn records such as folder inventories, figure
  audits, and pool metadata into catalog entries.
- The [CLI](../dlite/cli.py), [web GUI](../dlite/gui/), and [macOS app](../dlite/menubar/) expose
  project information. The app also records supported scheduler observations
  in the local catalog.

## Catalog and project discovery

The [catalog schema](../dlite/schema/dlite_schema.sql) stores entities,
relations, artifacts, metrics, and notes. A `datamak_lite.json` sidecar records
compact metadata near its source. The project profile supplies the sidecar
roots and other inputs that `refresh-project` imports into SQLite. The
[sidecar specification](design/sidecar_packet_v1.md) documents the packet
format, and the [design plan](design/design_plan.md) describes the data
model and lineage.

The Lite catalog uses the `project` entity type for registered projects and
`member_of` relations for direct membership. Initializing or refreshing an
older Lite catalog upgrades its `campaign` rows to `project` and its earlier
umbrella `project` rows to `project_group`. The upgrade preserves IDs and
relations. Older SQLite catalogs can be read before the upgrade.

New Lite profiles use `project_uid`, `project_name`, and `project_type`.
Registering a project writes `projects.json`. The reader accepts the older
`campaigns.json` format when the new index is absent. Packet schema version 2
uses `project` for registered projects. The importer still reads version 1
sidecars and preserves the distinction between registered projects and
umbrella groups.

### Project reads

The [catalog reader](../dlite/core/project_read.py) resolves an exact
registered UID or a profile, checks the registered identity and database
path, and opens an existing SQLite database read-only. The project row
must exist. An unregistered profile also works. A bare database path
selects the entire catalog without assigning the totals to a project.
Initialization and migration stay in explicit write workflows.

The selected project includes its own row and direct members. A catalog
with one matching project and no direct membership links retains its
legacy all-records view. A shared pool never implies project ownership of
its cases. The [coverage report](../dlite/core/project_coverage.py) counts
linked records one relation outside the view, distinguishing unassigned
records from records assigned elsewhere. It omits their identities.

CLI reports and web views stop at project boundaries. Dashboard simulation
details follow only visible results and archives. Machine storage totals
remain database-wide. Visibility controls discovery. Local file permissions
govern access. An explicit UID or profile can select a private project in
the full CLI. Discovery uses the registered visibility when a profile is offline.

### Desktop checks and project writes

[`doctor`](../dlite/core/doctor.py) returns local checks and suggested
actions to the CLI and the [Mac adapter](../dlite/menubar/doctor.py).
It uses project summaries or single-record evidence. It omits paths and
identifiers, skips private catalog contents and makes no network requests.
The app can supply a previous sign-in failure for the selected project.
An overall `ok` means no local action was flagged. Individual checks can
still be `unknown`.

Profile refreshes resolve relative sources from the physical profile.
Project report exports recheck registration and resolve links before
creating directories. An intentional external export needs
`--allow-external-output`. Profiles, registered databases and the index
remain protected. These checks apply to DLite commands. Other programs
control their own file writes.

[`import-packet --project-uid`](../dlite/core/packet.py) requires an
existing catalog. A preview checks targets and membership read-only.
An import checks registration and ownership again in the write transaction.
Only exclusive members may be edited, and new records need direct project
membership. Shared targets can be referenced for lineage. Legacy catalogs
that require a migration need a separate upgrade. The bare database command
retains catalog-wide scope. A profile refresh imports its configured
sources and its dry run counts those sources.

### Compact agent reads

The [agent reads](../dlite/core/agent_read.py) and
[evidence queries](../dlite/core/entity_evidence.py) use the same read-only
snapshot and membership rules. They reject bare databases and projects
marked private in the registry or profile. No schema or status changes are
required. These commands never refresh, open recorded artifacts, or contact
workers or schedulers. The CLI limits each JSON response to 16 KiB and
reports an error instead of truncating identifiers or paths.

- `find-projects` matches a substring of a UID or name, returning up to five
  candidates and the total. It searches the registry without inferring
  ownership from a working directory or selecting a default.
- [`recent-runs`](../dlite/core/recent_runs.py) searches public registrations
  or a single exact `--project-uid`. It opens one read-only snapshot per
  resolved database and deduplicates shared entities within that database.
  `project_uid` is the first visible owner in UID order. Shared rows also
  include `project_uids`. The query skips private project rows and lists
  unavailable registrations by UID only. A project filter limits membership
  before any pool group is built.
- `project-summary` counts all visible entity types. Operational and
  scientific counts cover only runs, simulations and simulation segments.
  The ten most frequent labels per group are shown. A corresponding
  `*_omitted` field counts rows with other labels when present. Attention
  uses raw operational labels before dashboard review decisions. Outside
  counts flag membership gaps without returning external identities.
- `find-runs` filters by exact operational label ignoring case and by direct
  pool membership within the selected project. Results are in UID order.
  The [shared helpers](../dlite/core/run_evidence.py) distinguish an active
  label from an observation. The stale flag covers observations older than
  24 hours and remote activity lacking an observation time. Undated active
  cases can overlap with stale cases. The job ID can be the last recorded ID.
- `entity-evidence` returns one topic. Failure gives log references and
  leaves the cause unknown. Restart includes recorded activity, checkpoint
  path and saved step. Files distinguish planned artifacts. Lineage shows
  direct links other than membership, with both endpoints in scope. Archive
  checks recorded HPSS source and verification evidence using the dashboard
  rules. A historical archive can exclude restart files.

Project discovery returns five rows per page. Run and evidence pages default
to ten. For `recent-runs`, `--limit` accepts 1–50. A page can be shorter to
fit the byte budget. A single oversized row is an error. Repeat the same query with
`--cursor` set to the returned `next_cursor` until it is null. Each page
uses a new snapshot, so concurrent changes can shift offsets.

### Recent activity and pool summaries

For simulations, `project-summary`, `find-runs`, restart evidence and
`recent-runs` use the same last check as the dashboard. This includes
legacy dates and matching worker observations. Timing receipts are read
in batches within the selected snapshot. A file modification or catalog
write alone cannot establish a fresh status check. Packet and restart
guards still use their own verified evidence.

`recent-runs` sorts newest first by `activity_at`. Estimates carry
`activity_estimated` and `activity_source`. Use `--order-by observed_at` to
rank status checks or `--order-by updated_at` for catalog changes. Unknown
dates come last. Ties use the project and entity UIDs. A status poll or
metadata edit alone cannot raise a run in the default order.

`--machine`, `--code` and `--state` filter runs case-insensitively. State
matches the recorded operational label. The [shared reader](../dlite/core/simulation_summary.py)
uses recorded execution sites, including explicit laptop targets. A single
visible parent pool can supply a missing machine. A pool hint alone never
adds a membership. `job_id` may be historical. `current_job_id` excludes
last-job hints.

With `--group-by pool`, standalone runs retain their own rows. Each populated
pool with matches gets one row. A member linked to several visible pools
contributes once to each. `matched_count` and the three latest dates cover
matching cases. The case supplying the activity date also supplies its
source and estimate flag. `total`, raw `counts`, `stale_count`, `dismissed_count`
and sorted `machines` and `codes` cover the full visible pool. Unknown sites
and codes are omitted from the lists.

The CLI, web view and Mac dashboard keep `recorded_status` separate from
the member badge and scheduler state. Dismissed and stale members have
distinct badges. A current running member wins. Otherwise all badges
must agree in state and title, or the result is mixed. Success synonyms
share a badge. Interrupted and crashed cases have different titles.
A pool without visible cases has no derived badge. The dashboard merges
members across selected projects by database and UID before display filters.
These summaries never write status transitions or scientific decisions.

### Packet imports

The [packet importer](../dlite/core/packet.py) validates the JSON and
checks external targets under the same SQLite write lock as the update.
One packet is one transaction. When the caller already has a transaction,
a savepoint isolates the packet and leaves the final commit to the caller.
A project refresh can import several independent packets and other sources.
Earlier successful sources remain committed if a later packet fails.

The [repository](../dlite/core/repository.py) compares existing records
before writing. Replaying the same values leaves row IDs, timestamps and
SQLite sequences unchanged. File observations can change if a local
artifact changes. Direct repository writes still commit individually when
the caller has no transaction open.

For a matching entity UID, the importer preserves an omitted path or
description and merges metadata by top-level key. An incompatible type,
a different nonempty path or a conflict between two explicit scientific
decisions rejects the packet. Candidate and unknown defaults preserve the
existing scientific status. A preparation receipt cannot reset an observed
run to its initial state. The dashboard owns its synchronized status and
review fields, including a reopened review. For other timestamped scheduler
observations, only newer evidence can supersede the recorded status and job.
The status vocabulary and database schema are unchanged.

The [restart helper](../dlite/core/restart.py) keeps a run's checkpoint path
and saved step with the job and attempt that produced them. A status check
for the same attempt preserves progress. A different job or attempt starts
without inherited progress. When a path or step changes on its own, the
other field becomes unknown. Before replacing a checkpoint, DLite records
the previous evidence in a `checkpoint_superseded` event in the same
transaction as the packet import or dashboard sync.

A newer scheduler check cannot promote separately dated stale progress.
A protected dashboard status can receive newer checkpoint evidence if the
packet identifies the same job or attempt and neither ID conflicts. Rejected
updates preserve matching restart artifacts, metrics and links while allowing
distinct historical records. These rules do not reconstruct previously mixed
records or establish the order of two undated reports.

## Optional local provenance

This section describes the `flowcept` branch. Its paths are relative to
the documentation directory in that checkout.

Flowcept recording (`flowcept.md`) uses the project profile for consent and
existing `execution_provenance` artifacts for local workflow references.
The menu-bar helpers use the policy reader (`../dlite/core/flowcept_policy.py`)
without importing Flowcept. The gateway (`../dlite/tools/flowcept_gateway.py`)
uses the optional adapter (`../dlite/adapters/flowcept.py`) in a separate process.
The adapter rechecks the workspace and policy for each event and writes
only to an existing project or member simulation. Capture never changes
run status, scientific status, membership or the registry default.

## HPC submission records

### Account setup and recorder updates

DLite gets the authenticated owner from the existing SSH status or quota
session. A local [tracking preference](../dlite/core/job_tracking.py) in
`$DLITE_HOME/job-tracking/` belongs to that owner and site. Ordinary checks
perform no extra login for discovery. **Later** saves a local deferral.
**Enable** or the CLI's `job-tracking --enable-for OWNER` streams the
[installer](../dlite/tools/install_recorder.py) and bundled recorder to the
configured site. The installer verifies the owner again before writing,
creates missing operations tables and installs the recorder under
`~/.dlite/bin/`. A successful response saves consent locally.

For each changed recorder release, append the exact file digest to
`RECORDER_RELEASES`. The User updater tracks the recorder sources as well
as the menu-bar directory. On a subsequent successful connection, an
opted-in account with an older release can receive the update. Each
update rechecks consent and the remote account. The installer only replaces
recognizable earlier releases. It leaves modified, newer and symlinked
files alone. These checks run during installation only. Stopping automatic
updates leaves registered jobs and existing launchers intact.

### Preparation and submission

[Job preparation](../dlite/core/job_preparation.py) records one
`job_prepared` event for a registered pool or standalone target in the
project database, then registers the same identity in the site's
`prepared_jobs` table. A site registration is keyed by machine, scheduler,
project, target kind and target UID. It stores the root and preparation
time. A retry reuses the committed event. Preparation and status checks
use the same [login destination](../dlite/core/hpc_sites.py) and
[site definitions](../dlite/tools/dlite_submit.py). The event records
confirmation as soon as registration succeeds. Retrying registration
preserves any previously verified submission details. DLite submission
wrappers check the registration and working directory before calling PBS
or Slurm, including for targets staged before the recorder upgrade.

For a new batch, `prepare-job --batch-script NAME` checks that one named
file and stages an executable `submit.sh` during the registration request.
The wrapper supplies the registered site, scheduler, project and target,
then forwards the operator's arguments and batch filename. An identical
script is reused. A different script is preserved and preparation reports
the conflict. No native scheduler command or shell configuration changes.

Every manual selection and hourly poll checks preparations for the relevant
project, site and SSH destination. The event's `last_check` receives the
verified receipt and available allocation state. A confirmed missing
registration clears that evidence. An unreachable site leaves it intact.
Pool members retain their individual worker statuses.

The standalone [submission script](../dlite/tools/dlite_submit.py) calls
the scheduler once and writes a row after acceptance. Each site has its own
`$DLITE_HOME/operations.sqlite`, defaulting to `~/.dlite/operations.sqlite`.
The `submissions` table identifies a job by machine, scheduler and job ID.
It records project, target type and UID, root, UTC submission time and the
dependency, node count and walltime when available. It stores no raw command
line. Recording an existing ID again is idempotent for the same target.
If bookkeeping fails after acceptance, stdout still carries the job ID and
stderr gives a record-only recovery command. The script never retries a submission.

The Mac remains the project catalog. On a status check, the [login reader](../dlite/menubar/status_sync_submissions.py)
looks up recent receipts only for registered targets on the selected machine
and matches project, UID, type and directory. The [batch reader](../dlite/menubar/status_sync_batch.py)
groups requests by machine and SSH destination. Worker claims, receipt
IDs and exact catalog IDs across projects share a scheduler query. Each
project receives only evidence matching its own targets. The preparation record
can retain a short PBS ID or array parent. A live check requires a full
server-qualified ID and, for an array, the exact element index.
A unique live job takes priority over a dependent
successor. The dashboard dates pending cases by submission and displays
recorded dependent IDs separately. A receipt alone cannot establish live
scheduler state, and a running allocation alone cannot establish a worker claim.

The pool's own database still owns claims, finishes, and restart paths.
New worker tables should include a nullable `job_id TEXT` field. The shared
claim helper fills it in the claim transaction. Existing tables are read
without migration. A claim with no matching scheduler job stays unconfirmed.
The central schema and operational status vocabulary are unchanged.

### Two-step HPC refresh

Manual selection identifies the site database and each linked worker
database. All unambiguous project cases in those worker databases are in
scope. The site database can also supply fresh observations for other
eligible runs without contacting their workers. Reading a site's stored
allocation status never triggers a folder search. Explicit
`--recover-folders` on a selection permits inspection of registered logs
or legacy PBS segment directories only for the selected cases. Routine
checks retain the last verified status when evidence is insufficient.

Manual and hourly checks use the same project, site and pool identities.
The hourly check includes interrupted pool cases and filters out reviewed
and completed cases after checking for ambiguous identities.

1. **Reconcile on the login host.** On Polaris, Aurora and Perlmutter,
   the [site store](../dlite/menubar/status_sync_store.py) commits verified
   submission links, allocation states in `job_observations` and case
   evidence in `run_observations` together in `operations.sqlite`.
   A conflicting receipt blocks reassignment. Missing confirmation
   invalidates the corresponding observation for import while preserving
   its timestamp. A terminal allocation can settle a uniquely matched
   standalone simulation. Worker outcomes still come from the pool.
2. **Sync to the Mac.** The reader opens the committed records read-only
   and matches machine, scheduler, project, run UID and source identity.
   The Mac rechecks freshness, membership, row version and attempt evidence.
   A separate `sync` uses neither scheduler commands nor worker files.
   The catalog stores a digest of verified evidence in `remote_status_sync`.
   A matching digest suppresses a repeat transfer, including when only
   the polling time changes. Progress, checkpoint and attempt changes
   still transfer. DLite requests a fresh confirmation for ongoing work
   after 12 hours, ahead of the dashboard's one-day freshness limit.

#### Scheduler evidence

[Polaris and Aurora](../dlite/menubar/status_sync_polaris.py) query
`qstat -x` for exact PBS IDs. Only Polaris also searches the login user's
retained jobs for missing links. It requires the registered working
directory or matching default PBS output and error paths on the submission
host. A partial result, competing live jobs or more than 256 selected IDs
prevents directory inference. Owner history can use the same selection
in batches of 256 under a shared time budget. An incomplete check keeps
verified launches and allows retry after 30 seconds. A complete inventory
is fresh for five minutes. A verified inferred Polaris pool database is
linked once as a `pool_database` artifact.

[Perlmutter](../dlite/menubar/status_sync_slurm.py) checks the login
user's exact Slurm IDs with `squeue`. After a successful queue check,
only missing allocations with a receipt or a registered standalone
target need `sacct`. Queries use batches of up to 256 IDs within an
eight-second accounting budget. The reader rejects duplicate allocations,
job steps, conflicting directories, owners and inconsistent dates.
A previously verified standalone finish can be reused when the receipt,
allocation and simulation still agree. A settled pool allocation needs
no repeat accounting lookup. An active worker claim that predates a
reused job number stays unconfirmed.

The [menu-bar helper](../dlite/menubar/README.md) supports both phases
independently. Its `preview` uses scoped copies in an in-memory site
database and stops before the local write. The older `check` and `apply`
pair retains its source-specific preview format.

### Owner history and folder review

The [history reader](../dlite/menubar/status_sync_history.py) runs on
the login host for one authenticated account. Polaris and Aurora use
PBS owner selection. Perlmutter uses an allocation-only Slurm query with
a 14-day initial window and a six-hour overlap after a complete check.
An hourly batch shares history across eligible projects on the default
site connection. Manual folder history checks select one site explicitly.
The badge reads the local cache only.

[Folder history](../dlite/core/hpc_history.py) is separate from the
project and site databases. The first write upgrades the old cache's
unique launch key in a transaction, preserving job IDs, state links and
review decisions. It distinguishes site, owner, full scheduler ID, submit
and start times, plus Slurm cluster and SLUID when present. Only changed
states append observations. An incomplete response retains earlier jobs
and the last complete check time.

[Recovery](design/hpc_job_history.md) binds suggestions and previews to
the machine and owner. Inspection rechecks the login account. Confirmation
rechecks the selected project and proposed insertions. Existing statuses,
inputs and restart records remain unchanged. A history record cannot
authorize an import or a status change.

## Remote observations and attempts

The [simulation clock reader](../dlite/core/simulation_times.py) separates
execution activity (`activity_at`), status observation (`observed_at`) and
last local record modification (`updated_at`). Use an explicitly dated
submission, start, progress or finish for the activity date. Repeated checks
preserve known progress for the same attempt. A worker's generic row update
time alone cannot establish activity. Unknown dates stay empty.

Recovered dates use `simulation_timing` events in the existing project
database. Each event records its source, timestamp and available case,
job and attempt identity. The dashboard reads these events once per database.
A saved timing record contributes to the displayed database modification
date while leaving the simulation row and status transition checks intact.
An output or log modification time is a labeled fallback estimate. It cannot
establish a finish, a status check or a restart. No schema changes are needed.

The [sync plan](../dlite/menubar/status_sync_plan.py) scopes each case to
its registered project and machine. The hourly plan filters after resolving
identities so even a hidden duplicate keeps a match ambiguous. Perlmutter
worker databases can identify a case by `runs.run_dir`, `cases.out_dir` or
`runs.input_path` together with its case ID. Inferring a missing `pool.db`
location requires a matching project, pool, root and database. A legacy PBS
`datamak_pool.json` missing the pool UID also needs the matching manifest or
import packet and exact case inputs. For legacy workers without a job column,
the reader can verify a PBS ID in the current segment's log header against
the case claim, worker and timestamps. Only a checkpoint from that segment
with its index file can supply the interrupted case's restart path. Folder
checks use registered paths and scheduler or log evidence.

The app checks worker rows before folders. A worker claim that lacks Slurm
confirmation can produce a temporary warning. Only verified evidence passes
through the [status update](../dlite/menubar/status_sync_apply.py), which
rechecks local row versions and timestamps before applying changes.

When a pool finish predates a catalog edit, a `prepared` simulation can
advance to `SUCCESS` only if two checks after that edit agree. The saved
`worker_end` event and a fresh pool read must match the pool, case, run
directory, numeric attempt, job identity and finish time. The worker must
report a start after registration and exit code zero. Evidence of another
attempt, a checkpoint, a local status review or a later preparation blocks
the correction. Apply checks the events again inside the transaction.
The worker finish remains the activity date.

The [attempt recorder](../dlite/core/attempt_history.py) maintains one
`remote_attempt` event per observed execution identified by attempt, job
or start time in the same transaction as the status update. Repeated polls
update that event. A retry keeps the prior attempt's checkpoint in history.
`completed_step` describes progress and `saved_step` describes checkpoint
evidence. Neither establishes file availability. The app and compact
restart reads expose up to five recent attempts, subject to the compact
response limit. No new status names or database schema changes are needed.

## Allocation-local SQLite pool runtime

The [pool runtime](../dlite/core/pool_runtime.py) provides reusable state transitions
for worker pools that adopt it.

- Atomically claim `PENDING` and `INTERRUPTED` rows.
- Recover stale `RUNNING` rows as restartable `INTERRUPTED` rows while
  preserving simulation files.
- Classify completion from the launcher exit code and explicit walltime-stop
  marker.
- Retain stdout and stderr as diagnostic records.

The [PBS walltime monitor](../dlite/tools/datamak_pbs_walltime_monitor.py) stops new
claims and creates each application's clean-stop file before PBS walltime.
Application wrappers map the stop file to a clean restart write. The
[pool preflight](../dlite/tools/datamak_pool_preflight.py) validates the named shell
and Python scripts and required runtime files before launch. Versioned
launchers supply their matching preflight inputs explicitly.

### Individual worker handoffs

A launcher opts in by calling `initialize_workers` once under the pool lock.
This adds `runs.restart_path` if absent and creates `worker_control` in the
allocation-local pool database. The project catalog schema stays unchanged.
Unmodified pools keep their existing claim and completion rules.

The [handoff command and launcher interface](../skills/dlite/references/pools.md#prepare-workers-for-individual-handoffs)
use the scheduler job, worker number, current run and a unique stop path
per claim. A request reserves one available successor and records
`HANDOFF_REQUEST` in the same transaction. Manual requests prefer `PENDING`
over `INTERRUPTED`, then use the lowest row ID. Ordinary claims keep ID
order and skip other workers' reservations. The manager signals only
committed requests whose paths match its active workers.

A clean manual stop records the restart path and `FINISH` together. The
old case is `INTERRUPTED` and held for this allocation. Its control row
has a null stop path. The same worker takes its reserved successor on its
next claim. A nonzero exit or missing evidence for a reported stop yields
`CRASHED` and releases the reservation. Normal completion remains `SUCCESS`.
The allocation-wide stop and deadline take precedence over another claim.

## Tests

The [Lite tests](../tests/) cover the catalog, imports, pool state transitions,
and app status handling. The [test runner](../tests/README.md)
discovers these tests by default and can filter them by filename.
