# DLite Agent Guide

This file defines persistent rules and conventions for AI/code agents working in this repository.

## First-Time Setup With An AI Assistant

When a user asks to install or set up DLite, start with `agents/setup.md`.
Reuse the active `dlite` skill and preserve its local guidance and links.
For a new installation, adapt `skills/dlite/SKILL.md` and its references to
the assistant’s supported skill location using verified local paths. Keep
retired skills disabled.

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

- Resolve paths relative to this checkout. DLite lives under `dlite/`.
- The CLI and web GUI use Python 3.10 or later. The macOS app uses Swift.

## Core Principles

- Preserve data integrity first. Changes that affect status transitions or schema require tests.
- Prefer idempotent scripts and additive schema evolution (`CREATE TABLE IF NOT EXISTS`, guarded `ALTER TABLE`).
- Keep behavior aligned between the CLI, web GUI, and macOS app.
- Avoid direct manual SQL edits to production data when a repo script already exists.

## Repository Conventions

- For AIML/workflow-supervisor development, prefer this four-layer organization:
  - `Core tool layer`: typed DLite workflow tools with stable JSON-like input/output contracts
  - `Policy layer`: approval and safety rules, including read-only vs mutating/remote classification
  - `Adapter layer`: thin bindings from the core tools into GUI, MCP, REST, or other interfaces
  - `AI platform layer`: provider-specific prompts, model wiring, and platform integration
- Put shared workflow logic in reusable typed helpers. Keep CLI, GUI, MCP,
  and platform-specific adapters focused on translating requests and responses.
- Do not expose raw SQL, raw shell commands, or free-form web routes as the model interface.
  Models should interact through typed DLite tools only.
- Do not couple DLite's workflow logic to one vendor SDK or prompt format.
  Platform-specific code should remain replaceable outer-layer code.
- For schema changes, update `dlite/schema/dlite_schema.sql`,
  the relevant migration code in `dlite/core/`, and tests in
  `tests/`.

## DLite Project Discovery

- Use the `dlite` skill to check the DLite project registry before broad
  filesystem searches for project profiles or databases. The CLI resolves
  the configured index and can read `campaigns.json` on older installations.
- The DLite CLI supports project lookup and registration.
  - `python3 -m dlite.cli list-projects`
  - `python3 -m dlite.cli resolve-project PROJECT_UID --field database`
  - `python3 -m dlite.cli register-project path/to/project_profile.json --set-default`
- Treat this registry as a machine-level locator only.  Keep project DBs and
  profiles in their project workspaces.

## Job Preparation

For every job prepared for Polaris, Aurora or Perlmutter, first register
the pool or standalone run in its project catalog. Before handoff or
submission, run [`prepare-job`](skills/dlite/references/pools.md#register-a-prepared-job)
and confirm `"state": "registered"`. This records preparation in the project
and the site's `operations.sqlite`. Only the operator submits jobs.

## DLite Agent Integration

- Track DLite development goals and validation results in [TASKS.md](TASKS.md).
- Build local apps in Developer mode by default. Keep GitHub app updates
  within the User role.
- Keep the installable skill short. Load workflow-specific instructions when
  the task needs them. Default to compact typed results and offer more rows
  or bounded log excerpts on request.
- Keep polling and required provenance writes in local DLite workflows.
  Request model analysis when the user asks for it and record each required
  event or receipt once.
- Offer the same detail controls across subscription plans. Measure token
  overhead against the [DLite agent target](TASKS.md#datamak-lite-agent-integration)
  before shipping an agent integration.

## Status Semantics (Operational Contract)

Any change to status names or transitions should be treated as a breaking contract change.

## Preferred Commands

- Initialize a project database with `python3 -m dlite.cli init project.sqlite`.
- Run tests with `python3 tests/run_tests.py`. To select one test file,
  add `--pattern test_menubar_snapshot.py --no-report`.
- Start the web GUI with `python3 -m dlite.cli serve project.sqlite`.

## Safety Rules

- Do not run destructive git commands unless explicitly requested.
- Do not delete or rename batch DB files manually unless the workflow script marks them as empty/archive targets.
- For remote operations, prefer the existing DLite tools and status sync helpers.
- If a workflow needs source paths for ingestion, prefer database-backed metadata.
  CLI/env source-path overrides are transitional helpers, not the preferred ownership model.
- Validate with targeted tests after changes to:
  - status transition logic
  - schema creation/migration logic

## Definition of Done for Code Changes

- Code builds/runs in the local project environment.
- Affected tests pass (or a clear reason is documented if not run).
- Document schema and status behavior changes in the
  [DLite architecture guide](docs/ARCHITECTURE.md) or `TASKS.md`.
- AIML-facing changes preserve or improve the four-layer separation:
  core tools -> policy -> adapters -> platform-specific code.
