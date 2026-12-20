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

Run and evidence pages have up to ten rows. Repeat the same query with
`--cursor` set to the returned `next_cursor` until it is null. Each page
uses a new snapshot, so concurrent changes can shift offsets.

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
location requires a matching project, pool, root and database in the remote
`datamak_pool.json`. Folder checks use registered paths and scheduler or log
evidence. Polaris checks use exact recorded PBS IDs.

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

## Tests

The [Lite tests](../tests/) cover the catalog, imports, pool state transitions,
and app status handling. The [test runner](../tests/README.md)
discovers these tests by default and can filter them by filename.
