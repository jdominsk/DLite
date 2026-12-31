# DLite Task Backlog

Last updated: 2026-12-31

This file is the prioritized engineering backlog and working upgrade log for the repository.

## How To Use This File

- Consult the [DLite architecture guide](docs/ARCHITECTURE.md)
  before changing pipeline behavior.
- Add new upgrade proposals to the "Upgrade Intake Log" section first, then group them by feature once scoped.
- For each upgrade, capture the motivation, likely files, workflow/status contracts touched, and validation plan.

## Upgrade Intake Log

- [ ] **Priority · Let researchers use DLite without debugging it.**
  Recorded 2026-12-31 (`dlite_change_desktop_autonomy`). A researcher
  using only the distributed skills should be able to set up DLite, find
  the right project, monitor work, trace files and recover from common
  problems without reading source code or editing a database.
  Adapt only DLite procedures from personal guidance. Keep solver
  expertise, scientific interpretation, site policies and local settings
  outside the shared skills.

  **Implemented locally on 2026-12-31.** The shared skills and
  [setup guide](agents/setup.md) now cover both routine use and audits.
  Project selection, report destinations and scoped packet imports check
  the intended project. The CLI `doctor` and Mac **Check DLite** use the
  same local diagnostics. Job submission stays with the operator.

  **Verification on `flowcept`.** All 114 targeted tests passed, including the
  [desktop trials](docs/design/desktop_autonomy.md#results-on-the-existing-desktop).
  A temporary Developer build passed signature verification and the bundled
  diagnostic matched the CLI. A one-run `project-summary` response (363 bytes)
  plus the shared skill (2,758 bytes) cost about 892 input tokens using
  the local 3.5 bytes per token estimate, down from 914. The CLI path adds
  no DLite tool definitions. This excludes assistant host instructions.

  **Mac upgrade on 2026-12-31.** The [User app trial](docs/design/desktop_autonomy.md#mac-user-upgrade)
  passed from published `08f87cd` to local `main` app revision `43976af`.
  The updater installed both fixes in one bundle swap. The app could read
  the projects before the CLI update. The CLI and app checks agreed afterward.
  Nine planner and recovery tests and six desktop workflow tests passed.

  **Remaining.** Confirm the graphical relaunch and actual loading of the
  shared skills during normal use. A fresh installation is outside this trial.

- [x] **Bugfix · Separate restart lineage from execution-pool membership.**
  Recorded 2026-12-30 (`dlite_change_status_sync_pool_lineage`).
  In [`_read_plan`](dlite/menubar/status_sync_plan.py), a simulation's
  typed `member_of` pool relation and `pool_uid` agree on its current
  execution pool, while `parent_pool_uid` identifies the restart donor.
  At `flowcept` revision `7e71602`, counting the donor as a second pool
  caused refresh to skip a running case. Ignoring the donor in memory
  restored the correct database and a PENDING → RUNNING preview.

  The planner now accepts one in-project pool from the typed relation
  or explicit current UID. Both must agree when present. Conflicting or
  unresolved references block worker, folder and PBS checks. No legacy
  marker distinguishes a donor-only record from an execution assignment,
  so that record stays unresolved. Standalone runs retain their own checks.
  Status names and apply-time revalidation are unchanged.

  On `flowcept`, 85 status-sync and Slurm tests and 10 related checks passed offline.
  [Disposable catalogs](tests/test_dlite_status_sync_plan.py) cover donors
  in the same or another project, unregistered and identical donors, and
  invalid membership. Manual and hourly checks use the current pool's
  site, SSH account, database and worker. Preview and apply confirmed
  PENDING → RUNNING while preserving the donor UID.

- [x] **Scope pool and attempt reads to the selected catalog rows.**
  The [offline SQLite comparison](tests/benchmarks/README.md#sqlite-query-and-index-comparison)
  found no consistent benefit from either candidate index. Binding only
  selected IDs reduced the one-case lookup from 4.24 to 1.13 ms in the
  1,000-case fixture. Tests cover the five-attempt cutoff, direct membership,
  private neighbors, no-op replay and read-only legacy catalogs without
  events. Database schema and journal settings are unchanged.

- [x] **Keep reviews and timing receipts tied to the displayed attempt.**
  An older attempt's nested sync can no longer override the displayed job,
  hide a matching worker check or resume polling after Dismiss. The original
  sync stays recorded. Both new regressions and the packet, restart, clock,
  compact read, pool and dashboard tests passed.

- [x] **Record the execution site on newly recovered catalog entries.** Folder
  recovery now records the verified site as `target_machine` alongside the
  legacy field on new pools and cases. Existing metadata is untouched and
  historical job IDs stay in events. Folder recovery and restart tests passed.

- [x] **Match freshness to the current attempt.** A contradictory sync
  loses its check time and activity credit. Independent checks survive.
  Compatible worker receipts can supply dates without claiming a job.
  Tests cover replay of protected checkpoints, local copies in remote
  pools and explicit laptop execution. All focused evidence, snapshot
  and replay checks passed on disposable catalogs.

- [x] **Preserve dismissals when historical job hints change.** New
  reviews record the current job separately from the display ID. A
  historical hint or worker timestamp alone leaves a dismissal in place.
  A new current job or fresh scheduler evidence still reactivates work.
  All 13 simulation review tests passed, including legacy records,
  pool saves and polling eligibility.

- [x] **Share site definitions without changing the login recorder.**
  Local site capabilities now select job, status and quota routes.
  Search-only names carry no managed services. Focused offline tests
  checked aliases, quota formats, isolated reader source, Swift routing,
  recorder integrity and the two app update path lists.

- [x] **Install the CLI in a virtual environment.** The `datamak-lite`
  distribution provides `dlite` using the same entry point as
  `python3 -m dlite.cli`. The offline [packaging check](tests/packaging_check.py)
  passed for editable and wheel installs outside the checkout, including
  legacy aliases, database initialization, streamed readers and the
  pinned standalone job recorder.

- [x] **Consistent simulation checks across compact reads.** Project
  summaries, run pages and restart evidence now include legacy check
  dates and scoped worker observations, including event-only terminal
  rows. The 50 focused read, timing and review tests passed on temporary
  catalogs, including legacy schemas and private neighbors.

- [x] **Keep Dismiss consistent with the status badge.** On 2026-12-29
  the dashboard and review actions began using the same status checks,
  including legacy timestamps and matching worker observations. Single
  and pool saves recheck eligibility inside the transaction. A newly
  active member invalidates an outdated pool review before any writes.
  All 19 review and timing tests passed with temporary catalogs, including
  a worker check arriving after preview and a log timestamp alone.

- [x] **Recent simulations and shared pool summaries.** On 2026-12-29
  `main` gained cross-project `recent-runs` and paginated `find-projects`.
  The CLI, web view and Mac dashboard share [pool summaries](docs/ARCHITECTURE.md#recent-activity-and-pool-summaries).
  Matching members determine rank. All visible members determine the
  badge and counts. Laptop recognition works without a local job recorder.
  Recorded pool headers, status transitions and the schema are unchanged.
  All 116 focused tests passed and Swift typechecking succeeded. On a
  12-case fixture, the distributed skill plus compact CLI response took
  about 915 estimated tokens for project status and 930 for a grouped GX
  search at 3.5 bytes per token.

- [x] **Mac app · Fix Relaunch to Update and keep an installer log.**
  On 2026-12-27 a temporary macOS test reproduced the 30-second timeout
  with the updater from `4a74ff45`. Swift waited for the pipe to close
  while Python waited for Swift to quit. `AppUpdate.swift` now reads through
  the first newline. `app_update.py` records progress and failures in the
  [installer log](dlite/menubar/README.md#developer-and-user-builds).
  Eight focused tests passed. With temporary signed bundles the helper
  survived parent exit, swapped the bundles and requested a relaunch.
  The test intercepted `open`. A live menu-bar relaunch remains unverified.

- [x] **Mac app · Summarize each pool from its simulations.** On 2026-12-25
  both project views gained a shared pool badge in `Dashboard.swift`.
  A current running member takes priority. Otherwise the badge shows the
  common status or Mixed. Filters hide rows without changing the summary.
  Scheduler states stay separate. No catalog or status transitions changed.
  Native Swift checks passed 13 status combinations and a shared pool
  across filtered projects. The two successful Barnes Rowley cases showed
  Completed without a linked job, and a hidden running case kept another
  pool Running under the Finished filter.

- [x] **Mac app · Show scheduler status for pools and switch to a job list.**
  On 2026-12-25 the Developer build gained **By project** and **By job**
  under Simulations. The scheduler view keeps waiting, held and running
  allocations separate from worker progress. The local history cache adds
  a per-site `scheduler_snapshot` table. Folder recovery still requires a
  recorded start. No project schema or run status changes. Checked the
  native selection model, live PBS records on Aurora and Polaris, and
  simulated Slurm replies. Moving the status filters onto the toolbar
  reduced its height from 48 to 20 pt. At the default window width,
  offscreen SwiftUI checks showed inline counts for 15 and 16 jobs and
  a menu for 1,334 jobs. The browser dashboard remains a separate idea.

- [ ] **Cross-platform DLite dashboard** · Idea recorded 2026-12-25
  (`dlite_change_cross_platform_dashboard`). Let users monitor simulations
  from a browser on Windows, Linux and macOS. Extend `dlite/gui/app.py` with
  a read-only view of the same Python scheduler data used by the Mac app.
  Keep **By project** as the default and offer **By job** grouped by machine.
  Show pool membership separately from job state and preserve filters when
  switching views. Check that a pending parent and its held successor appear
  as one pool with both states and two separate jobs. Keep scheduler outcomes
  distinct from simulation progress.

- [x] **Support a clean handoff from one pool worker to a waiting case.**
  On 2026-12-23 the [shared runtime](docs/ARCHITECTURE.md#individual-worker-handoffs)
  and `pool-handoff` CLI gained per-claim checkpoint requests, exclusive
  reservations and allocation-local holds. The project catalog and status
  vocabulary are unchanged. All 15 focused pool runtime tests passed.
  A local two-worker exercise with the WEST launcher and simulated solver
  exits also confirmed a selective switch followed by a global stop.
  No live workload was used for this validation.

- [x] **P2 · Extend history and review to Aurora and Perlmutter.**
  On 2026-12-23 [Review folders](docs/design/hpc_job_history.md) gained a
  site selector and one count across supported sites. Owner-scoped PBS and
  Slurm checks retain distinct launches and skip repeated status rows.
  The local cache upgrade preserves review decisions. Inspection and
  insert-only recovery remain separate explicit actions. All 166 targeted
  tests passed, including cache migration, ID reuse, incomplete replies,
  account changes and mixed-site recovery. The signed Developer build
  decoded the existing cache. [Live read-only checks](docs/design/hpc_portability_audit.md)
  found 13 starts on Polaris, one on Aurora and 111 on Perlmutter.
  No live folders were inspected or imported. Extended accounting and
  `sbank` remain deferred.

- [x] **P1 · Share two-step status checks across supported HPC sites.**
  On 2026-12-23 the [site workflow](docs/ARCHITECTURE.md#two-step-hpc-refresh)
  added independent preview, reconciliation and import on Aurora and
  Perlmutter. The dashboard batches projects by site and SSH destination.
  Perlmutter uses the queue and targeted accounting for exact IDs.
  Verified evidence is deduplicated between confirmations. Allocation
  exits stay separate from worker outcomes and file recovery stays
  explicit. The project schema and status vocabulary are unchanged.
  All 175 targeted tests passed using temporary catalogs and mocked
  schedulers. The Developer build passed the signature and packaged
  helper checks and relaunched with normal hourly sync. P1 validation
  did not run a live reconciliation or backfill.

- [x] **P0.5 · Set up tracking once per account and use one submission command.**
  On 2026-12-23, [job tracking](docs/ARCHITECTURE.md#account-setup-and-recorder-updates)
  added an inline Enable or Later offer to successful status and quota
  connections, account controls in Storage, and a CLI setup path.
  Recorder updates follow consent and verify the account again. The
  [DLite skill](skills/dlite/references/pools.md) uses
  `prepare-job --batch-script NAME` for new PBS and Slurm batches. It
  registers the target locally and remotely, then stages `./submit.sh`
  without replacing a different script. The operator retains launch control.
  All 96 targeted Python tests passed with disposable catalogs, mock SSH
  and fake schedulers. Swift checks covered duplicate offers, deferral,
  reopening, enablement, updates and demo mode. Both signed bundles passed
  a packaged setup check with a temporary login. Only Developer was
  relaunched. No live account preferences, jobs or run folders changed.

- [x] **P0 · Make job recording and refresh work on all three supported sites.**
  On 2026-12-23 the [portability update](docs/design/hpc_portability_audit.md)
  aligned login destinations for registration, selection and hourly checks.
  Aurora now checks eligible workers and PBS jobs. Perlmutter also checks
  standalone submissions with only a site receipt. Each reader reuses the
  scheduler reply for matching receipts. Polaris can collect history beyond
  256 IDs while keeping ambiguous directory matches out of the catalog.
  The 257-ID test used one selection and two detail queries in either order.
  All 172 targeted tests passed. The signed Developer app was rebuilt
  and relaunched with hourly sync. The recorder and both operations tables
  were installed or updated and verified over SSH on all three sites.
  Temporary databases confirmed missing-registration rejection and one
  preparation after two registrations. Existing submission counts were
  unchanged. No live submissions, folder inspections or backfills ran.
  The [submission contract](docs/ARCHITECTURE.md#hpc-submission-records)
  applies to previously staged targets too.

- [x] **Audit HPC portability and try read-only Perlmutter onboarding.**
  The [audit](docs/design/hpc_portability_audit.md) covers preparation,
  selection, hourly checks, two-step sync and folder recovery. Disposable
  tests reproduced missed automatic checks on Aurora and Perlmutter and
  the PBS history limit when discovery runs first. A Perlmutter sample
  found 111 starts across 19 working directories. Seventeen matched
  catalog metadata, one was home and one was a software tree. The audit
  left the app, site installation and catalogs unchanged.

- [x] **Review possible missing Polaris simulation folders.**
  On 2026-12-23, [Review folders](docs/design/hpc_job_history.md) added a
  local per-account PBS inventory and review queue. Match both Grand
  path spellings locally. Flag only paths without a registered simulation
  or pool. Keep all launches in the collapsed history. Inspect only
  selected metadata. Require
  project confirmation to insert missing records or verified links.
  New records start with unknown status. Existing records are unchanged.
  All 79 targeted tests passed. Developer preview found 13 launched jobs,
  six known paths with unlinked jobs and one unmatched path. Two replays
  in a disposable cache added zero jobs, observations or repeat alerts.
  The preview did not inspect any simulation directories or import records.
  Restored the refresh arrow and placed the folder count to its right.
  The badge stays green while folders remain and turns gray at zero.
  All 11 recovery tests passed after simplifying the list. The local
  cache now has 13 launches across seven known paths and no suggestions.
  The Developer build passed signature verification and relaunched.
  Site-side inventory and `sbank` remain later work.

- [x] **Adopt the DLite home and settings on `main`.**
  The CLI, menu bar and standalone tools use the DLite settings and
  support legacy paths. Setup and newly generated pool instructions point
  to the active `dlite` skill. Pool metadata and existing files are unchanged.
  The launcher reads the display version from `VERSION`. On 2026-12-21,
  25 focused tests, Swift type-checking and the shell syntax check passed.
  Both branches resolved the same registry and returned identical project
  lists in the CLI and menu-bar reader.

- [x] **Register jobs before submission and refresh related databases.**
  On 2026-12-23, `prepare-job` added a project event and a matching site
  registration for pools and standalone jobs. DLite submission wrappers
  require the site record. Manual Refresh reads each selected pool database
  for all linked cases and checks prepared targets across the project and
  site. Hourly checks include preparations on Polaris, Aurora and Perlmutter.
  Routine checks leave simulation logs and output folders alone. Use
  **Recover from files** on an individual simulation for legacy evidence.
  Swift type-checking and 136 targeted tests passed on `main`. The 130
  tests on `flowcept` also passed, covering registration retries, submission,
  filtered and hourly reads, cached observations and explicit recovery.
  A local dry run resolved the WEST 65683 H-mode pool. The earlier WEST
  preview below used legacy file recovery. No live registration or sync ran.

- [x] **Recover missing Polaris jobs during manual and hourly checks.**
  On 2026-12-23 the [two-step refresh](docs/ARCHITECTURE.md#two-step-hpc-refresh)
  added pool discovery and PBS reconciliation on the login host, followed
  by a scoped import into the Mac project database. The two steps can run
  independently. Worker databases, launchers and local status names stay
  unchanged. The signed Developer dashboard's read-only WEST 65683 preview
  recovered two missing submissions and matched 28 cases, including 13
  running, 13 interrupted with distinct checkpoint paths and two pending.
  All 85 targeted tests passed. Disposable databases covered both write
  phases, including a retry without worker or scheduler access. Live
  databases were left unchanged.

- [x] **Record pending PBS and Slurm submissions before a worker starts.**
  The [submission tool](dlite/tools/dlite_submit.py) records accepted IDs
  in a site database. [dqsub](dlite/tools/dqsub) provides a PBS command
  that preserves scheduler arguments and the caller's working directory.
  The menu bar checks receipts and the scheduler together and preserves
  worker confirmation for running cases. See the
  [data model](docs/ARCHITECTURE.md#hpc-submission-records). Tests cover
  mocked submissions, missing and mismatched receipts, dependency chains,
  worker claims, and the dashboard's read, preview and save sequence.

The following three entries document the `flowcept` branch at the time
the HPC changes were brought over to `main`.

- [x] **Switch the local Developer app and Flowcept interpreter to DLite (Phase 4).**
  The dashboard prefers `~/.local/share/dlite/flowcept-venv` and can
  still find an existing legacy environment. The launcher takes the
  display version from `VERSION`. On 2026-12-21, all five hook-panel tests
  passed. The rebuilt Developer app passed signature verification and
  returned the same project IDs after the switch. The seven standard
  commands matched the gateway preview. Codex controls trust and only
  an actual recorded event can confirm capture.

- [x] **Use DLite settings while retaining existing registries (Phase 3).**
  The CLI, menu-bar source and standalone tools recognize the new settings.
  The skill checks `~/.config/dlite/lite.json` first. Existing installations
  retain a single active home during migration. Discovery moves no data
  and leaves project formats, status semantics and live hooks unchanged.
  On 2026-12-21, 25 focused path, updater, hook, catalogue and acceptance
  tests passed. Swift type-checking and launcher syntax checks passed.
  An existing literature test emitted a SQLite connection warning.

- [x] **Read worker pools that store simulation directories in `runs.case_dir`.**
  The Perlmutter reader skips waiting claims. For a running case without a
  job ID, it checks the latest claim for the same run, worker and timestamp,
  then asks Slurm to confirm the job. Existing layouts keep their status
  rules. Seven remote reader tests passed, and a live check matched eight
  cases across two pools without changing either pool database.

- [x] **Make catalog audits repeatable without adding routine lookup overhead.**
  The optional [DLite audit skill](skills/dlite-audit/SKILL.md) separates
  local findings, live previews and authorized corrections. Four targeted
  tests cover shared and legacy catalogs, timing evidence, restart conflicts,
  pagination and scope. A synthetic replay found all 50 prepared simulations
  with recorded worker ends and left the workspace unchanged. The entry
  and summary used 2,442 bytes (about 698 tokens at 3.5 bytes per token).

- [x] **Reconcile verified pool finishes hidden by later catalog edits.**
  The [status check](docs/ARCHITECTURE.md#remote-observations-and-attempts)
  can recover a prepared simulation's completion from two agreeing worker
  checks. Regression tests cover conflicting attempts, checkpoint protection,
  stale checks, repeat observations and the three dashboard dates.

- [x] **Separate simulation activity, status checks and database changes.**
  The simulation feed, pool dates and date filters use execution evidence.
  The [timestamp reader](dlite/core/simulation_times.py) also handles
  nested worker records. The [timing evidence helper](dlite/core/timing_evidence.py)
  records verified dates in existing events without changing simulation
  records. Focused tests cover repeated polls, retries, archived output
  estimates, time zones, idempotent imports and rollback.

- [x] **Monitor registered simulations across solvers and measure agent usage.**
  The hourly check includes prepared work and interrupted pool retries.
  The dashboard separates unverified worker claims from confirmed updates
  and shows [recent attempts](docs/ARCHITECTURE.md#remote-observations-and-attempts)
  with distinct completed and checkpoint steps. The [local usage panel](dlite/menubar/README.md#dlite-token-count)
  counts CLI reads and writes, collects restricted workspace receipts and
  offers an independent local Codex comparison. All 189 tests passed with
  disposable settings. A read-only Perlmutter preview matched six cases
  across successful and interrupted runs and recovered all three reported
  checkpoint paths.

- [x] **Keep restart evidence with its job and attempt.** Packet imports
  and dashboard sync now share [checkpoint handling](dlite/core/restart.py).
  Stale reports preserve current progress. Displaced checkpoints remain in
  event history. Thirteen regression tests cover replay, partial updates,
  job changes, restart links, dashboard sync and rollback. All 163 tests
  passed using disposable catalogs. The oversized JSON test now isolates
  its synthetic path from filesystem limits on Python 3.11.

- [x] **Show daily DLite usage in the menu bar.** The
  [Token count panel](dlite/menubar/README.md#dlite-token-count) controls
  recording and shows today, 7 days, 30 days and lifetime totals. One
  history read supplies all ranges and the daily chart. The 29 focused
  tests cover the switch, local midnight, daylight saving, empty days,
  invalid timestamps, byte rounding and dashboard behavior. Verified the
  Developer build and its bundled helpers with a disposable configuration.

- [x] **Measure compact CLI responses and reduce lookup costs.** The
  [optional usage report](README.md#optional-local-usage-report) counts
  response bytes, estimates tokens and records lookup time per operation.
  It starts disabled and keeps the measurements outside project databases.
  The shorter skill and a status read took 519 estimated input tokens, down
  from 616. On 10,000 cases the median status command took 118 ms, down from
  135 ms with cached bytecode. The [comparison](tests/benchmarks/README.md#compact-read-efficiency)
  passed 34 checks on the 100-case fixture and 83 targeted tests passed.
  Catalog scope, status semantics and compact result text were unchanged.

- [x] **Phase 3. Reduce the context needed for agent reads.** The
  [skill](skills/dlite/SKILL.md) loads maintenance and literature guidance
  on demand. Four [compact reads](docs/ARCHITECTURE.md#compact-agent-reads)
  share the dashboard's evidence rules. No hooks or MCP services are required.
  - All 109 focused tests and 90 benchmark checks passed on disposable
    catalogs. The 100-case status lookup fell from 1,240 to 616 estimated
    input tokens including the distributed skill. At 10,000 cases the full
    and compact UID status commands took 138 and 163 ms respectively.
    Finding and inspecting one failure took two reads with either approach.
    Response size fell from 1,079,862 to 550 bytes.
  - In the [five-question exercise](tests/benchmarks/README.md#agent-exercise)
    the final compact CLI and simulated MCP tools each took six lookups and
    returned the evidence for all five answers. The earlier route took eight
    and missed two facts. Keep the compact CLI as the default. Actual host
    usage, automatic selection and live MCP overhead remain unmeasured.

- [x] **Phase 2. Make each packet import atomic and avoid redundant writes.**
  The [import rules](docs/ARCHITECTURE.md#packet-imports) cover conflicts,
  replay, scheduler observations and review decisions. Pool packets can
  reference an existing project or input by UID and preserve an existing
  sidecar. A rejected remote import preserves the prior cached receipt.
  - The import tests use disposable catalogs and simulated remote transfers.
    A late failure rolled back every table. Caller-owned
    transactions, legacy migration and standalone helper commits were tested.
  - All 48 [baseline checks](tests/benchmarks/README.md) passed, up from
    46 after Phase 1. Commits fell from 201 to one per packet. The
    initial import changed 201 rows and identical replay changed zero.
    The 10,000-case dashboard still issued 20,014 SELECTs.

- [x] **Phase 1. Preserve project identity on reads.** Status, listing,
  reporting and membership coverage accept an exact registered UID or profile.
  A database path selects the whole catalog. CLI, web and dashboard reads
  share the membership rules. Missing reads and packet sync dry runs leave
  the filesystem untouched. The [read contract](docs/ARCHITECTURE.md#project-reads)
  covers legacy catalogs and shared pools. The targeted checks cover all three views.
  The [Phase 0 suite](tests/benchmarks/README.md) improved from 35 to 46 of
  48 checks. Phase 2 addresses the two remaining import failures.
  - At 100 cases, the distributed skill and direct status text took an
    estimated 1,240 o200k_base tokens. The comparable two-command route
    took 1,247 tokens, down from 1,267. Phase 3 addresses the 1,000-token target.

- [x] **Establish the Phase 0 DLite benchmark baseline.** The
  [benchmark guide](tests/benchmarks/README.md) and [saved results](tests/benchmarks/phase0.json)
  cover disposable catalogs with 100, 1,000 and 10,000 cases, packet imports,
  dashboard queries and CLI responses. The baseline uses local `main` at `ea3c8a5`.
  DLite initially met 35 of 48 checks. Four integrity issues and three project
  selection issues accounted for the remaining checks.

- [ ] **Archive referenced data and update DLite paths.** Let a project opt
  into archiving selected data. After verification, update the existing
  records to point at the archive while keeping the live DLite catalog and
  its provenance graph in place. Start with one Perlmutter GX project and
  validate receipt import, refresh, and restore before scheduling transfers.
  [Feature design](docs/design/archive_referenced_data.md)

- [x] **Show code development stages in the DLite app.** Group development
  records under Code development and show each change’s recorded stage.
  The snapshot test covers all five stages and the category fallback.

- [x] **Share record sorting across the DLite app.** Remember A–Z, Z–A,
  oldest first, or newest first across record lists. Show archived emails
  under Emails and use their sent timestamps when available. Catalog tests
  cover both email date formats and the first catalog entry date fallback.

- [x] **Rename the Python package to `dlite`.** Use `python3 -m dlite.cli`
  from the checkout. The test runner lives in `tests/` and the wiki in
  `docs/wiki/`. Keep existing sidecar filenames and registered project paths.
  The CLI demo and isolated menu-bar helpers passed with the new paths.

- [x] **Make DLite a standalone repository.** Keep the Lite package, project
  registry, and existing database paths. The test runner discovers
  `tests` by default. The CLI help command and all 12 snapshot
  tests passed with the full workflow package removed.

- [ ] Template for new upgrade entries
  - Goal: one-sentence description of the intended improvement.
  - Why: the problem, risk, or operator pain point this upgrade addresses.
  - Candidate files: scripts, tests, and docs likely to change.
  - Workflow impact: note any affected status transitions, schema contracts, GUI actions, or remote steps.
  - Validation: list the tests or manual checks required before completion.

### Datamak Lite agent integration

- [ ] **Keep routine use of the installable Datamak Lite skill within a small token budget.**
  - **Motivation** Researchers should be able to check campaigns and archive status
    through an AI agent without quickly using up their model allowance. The
    local maintainer skill used during development is about 6,500 input
    tokens when read in full. Measure the distributable skill separately.
  - **Design** Ship a short entry skill and load archive, restart, or HPC
    instructions as needed. Return counts, changes, and items needing attention
    by default. Let users request more rows or bounded log excerpts, independent
    of their subscription plan. Reasoning effort remains a setting in the host
    agent where supported.
  - **Workflow impact** Keep polling, provenance writes, and archive receipts
    in local Datamak tools. Use compact typed responses for agent requests.
    Users explicitly request model-assisted summaries or investigation.
  - **Candidate components** The installable Datamak skill and its references,
    Datamak Lite CLI and report helpers, and agent tool adapters.
  - **Target** Aim for about 1,000 Datamak-added input tokens for a routine
    campaign status check, including skill instructions, tool definitions
    presented for the task, and tool results. The total request also includes
    host instructions, conversation history, and the user prompt.
  - **Validation** Compare the current and compact versions on a routine
    campaign status check, an archive lookup, and a failed-run investigation.
    Use the same model, reasoning effort, and data in equivalent sessions.
    Record Datamak-added input size, total cached and uncached input, output
    tokens, and model call counts. Verify that both versions preserve the
    facts and provenance needed for each task.
  - **2026-12-19 audit** The [agent workflow audit](docs/agent_workflow_audit.md)
    measured a median of about 3,437 input tokens for the installed skill,
    project discovery, database resolution and status. The compact prototype
    estimated 311 tokens for a known project with one tool definition.
    Project scope changed entity totals in 8 of 18 profiles.
  - **Phase 3** The [controlled comparison](tests/benchmarks/README.md#phase-3-results)
    met the routine input target on synthetic records. Host-level measurements
    of model usage and cache effects remain open.

### Datamak Lite app updates

- [x] **Make DLite User setup repeatable.** Verify the chosen Codex instructions
  and app registration in the guided handoff. Install the menu-bar bundle in
  `~/Applications` and offer Open at Login. The signed build and temporary
  bundle install and replacement checks passed. A fresh Codex session and
  sign-in after an app update are covered by the setup guide’s manual checks.

- [x] **Show execution machines in Simulations.** Pool rows show the
  recorded machine beside the simulation count. Pools without a recorded
  machine show the known machines of their linked runs. Individual
  simulation rows show the machine in their subtitle. Snapshot tests cover
  both recorded machines and the fallback to linked runs.

- [x] **Sort the Projects list.** The clock sorts by the latest catalog
  record update. A–Z sorts by project name. Snapshot tests verify that
  updates are scoped to each project in a shared database.

- [x] Use the open-loop D icon and DLite display name in the macOS app. The matching agent skill is `dlite`.

- [x] **Identify projects in the Projects list.** The menu bar app uses the
  Datamak mark for database projects and a dollar sign for Treasurer activity.
  Snapshot tests cover empty and unavailable catalogs.
- [x] **Group simulation feeds by pool.** Use the recorded pool membership,
  show matching runs on expansion, and keep the position of the first
  matching run in the recent-first feed.
- [x] **Restart from the dashboard.** Reopen the same Datamak Lite bundle
  after a local rebuild, once the current app has quit.
- [x] **Keep the dashboard tabs fixed during remote sync.** Show the sync
  summary and **Details** between the tabs and the Simulations filters.
  Verified the row order and retained sync progress in the details view.
- [x] **Filter the Simulations feed.** Select **Warning** for runs needing
  review. Combine the **Projects** and **HPC** checklists with code and
  date filters under **Advanced**. Show shared runs once when any selected
  project contains them. The three-machine demo verified single and multiple
  HPC selections combined with status, project, and code filters.
- [x] **Separate project browsing from simulation activity.** Browse each
  project's catalog by type and follow recorded links from runs to results.
  The Simulations tab sorts by simulation activity and checks supported active
  runs hourly. Newly observed successful completions highlight the run and
  turn the menu bar icon green until acknowledged.
- [x] **Use Projects throughout Datamak Lite.** Rename the dashboard,
  CLI, and new metadata formats. Preserve existing catalog IDs and direct
  membership during migration, with tests for older SQLite and JSON records.
- [x] **Use `.DLite` for new project setup.** Discover existing profiles in
  `.DLite` and `.datamak_lite`, support an explicit directory choice, and
  preserve registered paths.
- [ ] **Deliver GitHub source updates to User builds.**
  - **Role** Developer is the local launcher default. User is an explicit
    build role and uses its own app bundle. Update checks belong to the User app.
  - **Target** Check the checkout's Git origin for published menu-bar source
    once a day while the User app runs. Stage a newer build in isolation and
    apply it on relaunch. Keep project checkouts, project data, and archive
    flags outside the update.
  - **Status** A local Git origin verified staging a newer User build and
    identifying the staged revision as current. Live validation needs two
    published app revisions.
- [x] **Resize the menu bar panel vertically.** Drag the bottom grip to change
  its height within the visible display. The Developer build and relaunch passed.

### Datamak Lite storage refresh

- [x] **Keep user-defined archive statuses visible.** The CLI and dashboard
  share the archive evidence check and preserve the original label. Count
  archive records separately from fully archived runs. Tests cover partial
  and custom labels, missing locations and multiple copies of one run.
  All 21 evidence and snapshot tests passed, and Swift type-checking passed.
- [x] **Discover machines from registered catalogs on each refresh.** Storage,
  project, pool and simulation labels use recorded hosts and SSH paths.
  An offline snapshot test covers Flux, an unlisted host, Perlmutter and
  duplicate paths. Live quota and scheduler support remain separate.
- [x] **Show local database sizes in the dashboard.** The header totals
  registered campaign databases and their SQLite companion files. Campaign
  rows show their backing database size and identify shared databases.
  The Developer app builds, and a snapshot fixture covers shared files,
  an active SQLite write-ahead log, and a missing database.
- [x] **Fetch remote quotas from the dashboard Refresh button.** Outside
  simulation lists a manual refresh reloads the catalog and checks each
  supported machine shown in Storage. The Developer app builds with the updated action.
- [x] **Refresh storage quotas from each machine card.** Reuse authenticated
  SSH when available, offer a Terminal connection when sign-in is needed, and
  retain the last successful quota reading with its scope and timestamp.
  Show Home and each reported project or filesystem quota on the machine card.
  Polaris passed a live check. Aurora and Perlmutter quota parsing was checked
  against the facilities’ documented output.
- [x] **Open storage details and archive records inline on each machine card.**
  Show both controls on collapsed cards and let them expand independently.

### Datamak Lite campaign status sync

- [x] **Refresh the simulations matching the dashboard filters.** Use the
  same run IDs for the list and the remote request. Group them by project,
  local database and execution site. Use registered SSH destinations and
  pool, Slurm, PBS or log evidence. Keep hourly polling separate.
- [x] **Refresh one simulation from its details.** Check selected cases
  first. Only add eligible neighbors in the same small, quick pool read.
  The Swift type check and 68 targeted offline tests passed, including
  filtered requests, dynamic hosts, ambiguous identities, size and time
  limits, and separate feedback for the selected simulation.

- [x] **Reload the dashboard as batch status checks save results.** A local
  fixture verified that individual checks and each batch check that records an
  observation trigger a reload, including when the status text stays the same.
- [x] **Refresh run status from registered Perlmutter GX pools.**
  Use one read-only SSH check per campaign and save verified observations
  automatically to the local catalog. Confirm running worker claims against
  Slurm when the record supplies an exact job ID.
- [x] **Verify running and pending Perlmutter simulations from their folders.**
  Use registered logs, exact case matches for shared GX pools, and Slurm job or
  step evidence. Save verified updates and report cases with inconclusive evidence.
- [x] **Check registered Polaris jobs.** Show reusable SSH sessions in Campaigns
  and refresh exact PBS IDs from the live queue and retained history.
- [x] **Sync remote simulation status from the dashboard header.** Run the
  supported campaign checks in sequence, starting with eligible Perlmutter
  folders and Slurm, then checking remote Perlmutter GX pool databases and
  Polaris PBS. Save verified observations to the local catalog. Show progress
  and results in the dashboard and keep the details in each campaign.
  The Developer build, a local batch fixture, and 17 status sync tests passed.
- [x] **Highlight campaigns that need attention in the campaign list.** Each
  campaign appears once and expands to show its alerts. The demo verified
  the yellow highlight, inline alert details, and the **To review** filter.
- [x] **Review and dismiss individual simulations in the dashboard.** Show
  review reasons and available checks in the campaign row. Filter simulations
  by status and type in one scroll area. Keep successful and dismissed counts
  separate and preserve each recorded run status. Temporary-catalog tests
  cover dismissal, reopening, and fresh scheduler observations.
- [x] **Show simulation pools and review their members together.** Expand
  registered pools in the simulation list to see their members and scan goal.
  Pool dismissal is scoped to the selected campaign. Tests cover shared
  pools, current activity, and a membership change before confirmation.
- [ ] **Extend status coverage to Aurora.** Account for tracked jobs that have
  left the active queue and surface uncertain cases for review.
