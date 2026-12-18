# Datamak Agent Guide

This file defines persistent rules and conventions for AI/code agents working in this repository.

## First-Time Setup With An AI Assistant

When a user asks to install or set up Datamak in their environment, start with
`datamak_lite/agents/setup.md`. For research provenance and campaign tracking, use Datamak
Lite unless the user requests the full workflow system. Adapt and install
`datamak_lite/skills/dlite/SKILL.md` in the assistant's supported skill location,
using verified local paths and preserving any existing Datamak skill.

During setup, offer both persistent rules from section 4 of the guide and
explain where they apply. For a macOS app installation, also offer Open at Login
for DLite User. Treat these as independent choices and apply each authorized
choice without asking again. A request to install the skill or open the app
leaves both choices open unless the user specifies them.

Follow the verification and handoff in section 6. Include the effective
instruction file, the Mac app check, and the state of login registration as
applicable. Report any pending choice, approval, or verification. Setup does not
authorize launching jobs, copying large data, or changing simulation workflows.

## Scope

- Repository root: this checkout; resolve its local path instead of using an
  author's machine-specific path.
- Primary full Datamak database: `datamak_data/gyrokinetic_simulations.db`
- Main language/runtime: Python 3

## Core Principles

- Preserve data integrity first. Changes that affect status transitions or schema require tests.
- Prefer idempotent scripts and additive schema evolution (`CREATE TABLE IF NOT EXISTS`, guarded `ALTER TABLE`).
- Keep behavior aligned between CLI workflows and Flask GUI actions.
- Avoid direct manual SQL edits to production data when a repo script already exists.

## Repository Conventions

- Use `DATAMAK_ROOT` to override full Datamak's working data directory. The
  default is `datamak_data/` in this checkout.
- Treat source-location metadata as database state, not user-local GUI/HPC config.
  For Mate, TRANSP, and future equilibrium origins, the source of truth should live in workflow tables such as `data_origin`.
  Do not add source-root fields to the per-user HPC/settings panel.
- For AIML/workflow-supervisor development, prefer this four-layer organization:
  - `Core tool layer`: typed Datamak workflow tools with stable JSON-like input/output contracts
  - `Policy layer`: approval and safety rules, including read-only vs mutating/remote classification
  - `Adapter layer`: thin bindings from the core tools into GUI, MCP, REST, or other interfaces
  - `AI platform layer`: provider-specific prompts, model wiring, and platform integration
- Put workflow logic in the lowest reasonable layer.
  If a capability may be needed by both the GUI and a future AI platform, do not leave it embedded only in `datamak/gui/app.py`.
  Factor it into a reusable typed tool/helper module first.
- Keep adapter layers thin.
  Flask routes, MCP handlers, and platform-specific integrations should translate requests and responses, not own workflow semantics.
- Do not expose raw SQL, raw shell commands, or free-form Flask routes as the model interface.
  Models should interact through typed Datamak tools only.
- Do not couple Datamak's workflow logic to one vendor SDK or prompt format.
  Platform-specific code should remain replaceable outer-layer code.
- For DB schema changes, update:
  - `datamak/database/create_gyrokinetic_db.py`
  - Relevant tests in `datamak/tests/` or `datamak_lite/tests/`
- For surrogate features/targets changes, keep these aligned:
  - `datamak/db_surrogate/train_gamma_surrogate.py`
  - `datamak/db_surrogate/estimate_gamma_surrogate.py`
  - GUI surrogate views in `datamak/gui/app.py` and `datamak/gui/templates/index.html`
- For batch/HPC flow changes, keep state transitions consistent across:
  - `datamak/batch/create_batch_database.py`
  - `batch/deploy_batch*.py`
  - `datamak/batch/check_launched_batches.py`
  - `datamak/batch/monitor_remote_runs.py`

## Datamak Lite Project Discovery

- Before broad filesystem searches for Lite project profiles or databases,
  check `$DATAMAK_HOME/projects.json`, or `~/.datamak/projects.json` when
  `DATAMAK_HOME` is unset. For older installations, the CLI can also read `campaigns.json`.
- Use the Datamak Lite CLI when available:
  - `python3 -m datamak_lite.cli list-projects`
  - `python3 -m datamak_lite.cli resolve-project PROJECT_UID --field database`
  - `python3 -m datamak_lite.cli register-project path/to/project_profile.json --set-default`
- Treat this registry as a machine-level locator only.  Keep project DBs and
  profiles in their project workspaces.

## Datamak Lite Agent Integration

- Track Datamak Lite development goals and validation results in [TASKS.md](TASKS.md).
- Build local apps in Developer mode by default. Keep GitHub app updates
  within the User role.
- Keep the installable skill short. Load workflow-specific instructions when
  the task needs them. Default to compact typed results and offer more rows
  or bounded log excerpts on request.
- Keep polling and required provenance writes in local Datamak workflows.
  Request model analysis when the user asks for it and record each required
  event or receipt once.
- Offer the same detail controls across subscription plans. Measure token
  overhead against the [Datamak Lite agent target](TASKS.md#datamak-lite-agent-integration)
  before shipping an agent integration.

## Status Semantics (Operational Contract)

- `gk_input.status` commonly uses: `NEW`, `WAIT`, `TORUN`, `BATCH`, `CRASHED`, `SUCCESS`, `ERROR`
- `gk_batch.status` commonly uses: `CREATED`, `SENT`, `LAUNCHED`, `SYNCED`
- `gk_run.status` values are workflow-driven; common states include `TORUN`, `RUNNING`, `SUCCESS`, `CONVERGED`, `CRASHED`

Any change to status names or transitions should be treated as a breaking contract change.

## Preferred Commands

- Create/refresh schema:
  - `python3 datamak/database/create_gyrokinetic_db.py`
- Run tests:
  - `.venv/bin/python common/tests/run_tests.py`
  - `.venv/bin/python common/tests/run_tests.py --start-dir datamak/tests --no-report`
- Start GUI:
  - `python3 datamak/gui/app.py`

## Safety Rules

- Do not run destructive git commands unless explicitly requested.
- Do not delete or rename batch DB files manually unless the workflow script marks them as empty/archive targets.
- For remote operations (`ssh`, `rsync`, `sbatch`), prefer existing scripts under `datamak/batch/` and `datamak/db_update/Transp_full_auto/`.
- If a workflow needs source paths for ingestion, prefer database-backed metadata.
  CLI/env source-path overrides are transitional helpers, not the preferred ownership model.
- Validate with targeted tests after changes to:
  - status transition logic
  - schema creation/migration logic
  - surrogate training/estimation flow

## Definition of Done for Code Changes

- Code builds/runs in the local project environment.
- Affected tests pass (or a clear reason is documented if not run).
- Document schema and status behavior changes in the affected product's
  architecture guide or `TASKS.md`. [Datamak](datamak/docs/ARCHITECTURE.md) ·
  [Datamak Lite](datamak_lite/docs/ARCHITECTURE.md)
- AIML-facing changes preserve or improve the four-layer separation:
  core tools -> policy -> adapters -> platform-specific code.
