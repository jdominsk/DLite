# Datamak Task Backlog

Last updated: 2026-12-18

This file is the prioritized engineering backlog and working upgrade log for the repository.

## How To Use This File

- Consult the architecture guide before changing pipeline behavior.
  [Datamak](datamak/docs/ARCHITECTURE.md) · [Datamak Lite](datamak_lite/docs/ARCHITECTURE.md)
- Add new upgrade proposals to the "Upgrade Intake Log" section first, then promote them into priority buckets once scoped.
- For each upgrade, capture the motivation, likely files, workflow/status contracts touched, and validation plan.

## Upgrade Intake Log

- [x] **Show code development stages in the DLite app.** Group development
  records under Code development and show each change’s recorded stage.
  The snapshot test covers all five stages and the category fallback.

- [x] **Share record sorting across the DLite app.** Remember A–Z, Z–A,
  oldest first, or newest first across record lists. Show archived emails
  under Emails and use their sent timestamps when available. Catalog tests
  cover both email date formats and the first catalog entry date fallback.

- [x] **Separate Datamak and Datamak Lite in the repository.** Full Datamak
  source lives in `datamak/` and Lite source in `datamak_lite/`, each with its
  own architecture guide. The wiki home and combined test runner live in
  `common/`. Full Datamak working data lives in
  Git-ignored `datamak_data/`. The 188-test run reproduced the two baseline failures in the
  multi-user source audit and SSH identity selection test. Local database, GUI,
  batch archive, and Lite demo bundle checks passed.

- [ ] Template for new upgrade entries
  - Goal: one-sentence description of the intended improvement.
  - Why: the problem, risk, or operator pain point this upgrade addresses.
  - Candidate files: scripts, tests, and docs likely to change.
  - Workflow impact: note any affected status transitions, schema contracts, GUI actions, or remote steps.
  - Validation: list the tests or manual checks required before completion.

### Full Datamak follow-ups from the original task list

The original task list and design notes are kept locally in `datamak/Tasks/`.

- [ ] **Task 9 — Equilibria panel.** Add GUI creation of database-backed
  origins. Define which equilibria are ready for input generation, decide
  whether origins need an explicit machine field, and choose a TRANSP time
  selection policy. Verify with EFIT and TRANSP origins.
- [ ] **Task 10 — AIML workflow management.** Extract the existing read-only
  advisor helpers into a reusable typed tool API and record which operations
  require approval. Verify that the GUI can use the extracted tools. Consider
  MCP and background supervision after the tool contracts are in place.
- [ ] **Task 11 — GUI responsiveness.** Add opt-in request and panel timing.
  Measure origin switches, Data Statistics, and Physics Results before choosing
  further SQL or numerical optimizations.

Earlier ideas for separate decisions are batch and run ownership (Task 1),
surrogate prediction from a GX input file (Task 4), MDSplus equilibrium import
(Task 5), and full Datamak support for PIC workflows (Task 6).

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
- [x] **Filter the Simulations feed.** Select **Warning** for runs needing
  review. Combine the **Projects** and **HPC** checklists with code and
  date filters under **Advanced**. Show shared runs once when any selected
  project contains them. The three-machine demo verified single and multiple
  HPC selections combined with status, project, and code filters.
- [x] **Separate project browsing from simulation activity.** Browse each
  project's catalog by type and follow recorded links from runs to results.
  The Simulations tab sorts by record activity and checks supported active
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

- [x] **Show local database sizes in the dashboard.** The header totals
  registered campaign databases and their SQLite companion files. Campaign
  rows show their backing database size and identify shared databases.
  The Developer app builds, and a snapshot fixture covers shared files,
  an active SQLite write-ahead log, and a missing database.
- [x] **Fetch remote quotas from the dashboard Refresh button.** A manual
  refresh reloads the catalog and checks each supported machine shown in
  Storage. The Developer app builds with the updated action.
- [x] **Refresh storage quotas from each machine card.** Reuse authenticated
  SSH when available, offer a Terminal connection when sign-in is needed, and
  retain the last successful quota reading with its scope and timestamp.
  Show Home and each reported project or filesystem quota on the machine card.
  Polaris passed a live check. Aurora and Perlmutter quota parsing was checked
  against the facilities’ documented output.
- [x] **Open storage details and archive records inline on each machine card.**
  Show both controls on collapsed cards and let them expand independently.

### Datamak Lite campaign status sync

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

### Datamak repository privacy

- [ ] **Complete GitHub cleanup of the historical SQLite backup.**
  - **Status** All published branches were verified clean and a private backup
    was saved locally. A read-only pull-request reference retains the old history.
  - **Next step** With approval, ask GitHub Support to remove the retained
    reference and cached copy. Verify that the old backup is no longer
    accessible through GitHub.

## P0 - High Priority

- [ ] Normalize `DATAMAK_ROOT` defaults to this repo (`Datamak`) across all scripts.
  - Why: several scripts still default to `.../Digital_twin`, which can silently point to the wrong workspace.
  - Candidate files: `datamak/db_update/Transp_full_auto/MainSteps_1_launch_on_laptop.sh`, `datamak/db_update/Transp_full_auto/MainSteps_3_launch_on_laptop.sh`.
  - Acceptance criteria:
    - All scripts resolve project paths from `DATAMAK_ROOT` or script-relative paths.
    - No default points to a different repo.
    - Full-auto step 1/3 scripts run with only `DATAMAK_ROOT` set to this repo root.

- [ ] Formalize status transition checks for batch lifecycle.
  - Why: status values are used as contracts between local DB, remote jobs, and GUI actions.
  - Candidate files: `datamak/batch/create_batch_database.py`, `datamak/batch/deploy_batch_large.py`, `datamak/batch/check_launched_batches.py`, `datamak/gui/app.py`.
  - Acceptance criteria:
    - Tests assert allowed transitions for `gk_input`, `gk_batch`, `gk_run`.
    - Invalid or skipped transitions are surfaced as warnings/errors.

## P1 - Important

- [ ] Bootstrap surrogate schema in DB creation flow.
  - Why: `gk_surrogate` is currently created lazily in GUI code, while other core tables are bootstrapped in `datamak/database/create_gyrokinetic_db.py`.
  - Candidate files: `datamak/database/create_gyrokinetic_db.py`, `datamak/gui/app.py`, `datamak/tests/test_database_schema.py`.
  - Acceptance criteria:
    - `gk_surrogate` (and optional surrogate metadata columns) exists after DB bootstrap.
    - GUI still handles backward compatibility for older DBs.

- [ ] Add tests for Flux full-auto sync path.
  - Why: `datamak/db_update/Transp_full_auto` scripts are a key pipeline but have limited automated coverage.
  - Candidate files: `datamak/db_update/Transp_full_auto/build_flux_equil_inputs.py`, `datamak/db_update/Transp_full_auto/sync_flux_equil_inputs_to_main.py`, new tests under `tests/`.
  - Acceptance criteria:
    - Tests cover upsert behavior for `transp_timeseries`, `data_equil`, `gk_study`, and `gk_input`.
    - Tests verify empty-content handling (`gk_input.status -> ERROR` where applicable).

- [ ] Document and validate remote prerequisites for Flux and Perlmutter workflows.
  - Why: remote execution requires non-obvious assumptions (SSH control sockets, identities, directories, Pyrokinetics venv).
  - Candidate files: `datamak/batch/README.md`, `datamak/db_update/Transp_full_auto/README.md`, `datamak/docs/ARCHITECTURE.md`.
  - Acceptance criteria:
    - One checklist for required remote paths, auth setup, and runtime dependencies.
    - Scripts fail fast with actionable messages when prerequisites are missing.

## P2 - Nice to Have

- [ ] Add lightweight migration/version tracking for schema changes.
  - Why: schema evolves via conditional `ALTER TABLE`; explicit versioning would improve reproducibility.
  - Candidate files: `datamak/database/create_gyrokinetic_db.py`, potential new `database/migrations/`.
  - Acceptance criteria:
    - DB exposes a schema version table or pragma-backed version.
    - Startup scripts can report current and expected schema versions.

- [ ] Expand architecture docs with sequence diagrams for major workflows.
  - Why: onboarding and maintenance are easier with visualized pipeline steps.
  - Candidate files: `datamak/docs/ARCHITECTURE.md`, optional Mermaid diagrams.
  - Acceptance criteria:
    - At least one sequence diagram each for:
      - batch deploy and sync
      - Flux full-auto ingestion and main DB sync
