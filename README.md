# Datamak

## Citation

If you use Datamak, please cite:

Dominski, J., Churchill, R. M., Villar, A. S., & Parra Diaz, F. (2026, March 27).
*DATAMAK* [Computer software].
https://doi.org/10.11578/dc.20260327.2

Datamak is a Python/SQLite workflow system for fusion-plasma gyrokinetic
studies. It stores source equilibria, generated gyrokinetic inputs, remote
batch-execution state, simulation results, and surrogate-model outputs in one
database-backed workflow.

The repository now contains two related layers:

- **Datamak**: the full workflow system, with CLI scripts and a Flask GUI for
  source ingestion, input generation, batch creation, remote execution, result
  syncing, and surrogate workflows.
- **Datamak Lite**: a lightweight project-monitoring layer for simulation and
  analysis work. It tracks how runs, pools, datasets, analyses, figures, and
  notes are connected without owning the full execution workflow.

Datamak Lite is deliberately code-agnostic. Project-specific names, physics
context, machine names, and project identifiers belong in sidecar metadata or
SQLite databases, not in the generic Lite code or documentation.

## Repository layout

- `datamak/` contains the full workflow, its Flask GUI, database and batch tools,
  and tests. [Datamak architecture](datamak/docs/ARCHITECTURE.md)
- `datamak_lite/` contains the Lite CLI, macOS app, project catalog, and tests.
  [Datamak Lite architecture](datamak_lite/docs/ARCHITECTURE.md)
- `common/` contains the [wiki home](common/wiki/Home.md) and the
  [combined test runner](common/tests/README.md).
- `datamak_data/` holds the local full Datamak database, batch workspace,
  generated inputs, models, reports, and backups. Git ignores this directory.

Run the commands below from the checkout root. Full Datamak reads the main
database and runtime directories relative to `DATAMAK_ROOT`, which defaults
to `datamak_data/` in the checkout.

## Start Here

### Install DLite (Datamak Lite)

Set `DLITE_REPO_URL` to the DLite repository's clone URL and run these
commands on the computer where you want to use it. For a private repository,
sign in to Git with an account that has access.

```bash
git clone --branch main "$DLITE_REPO_URL" DLite
cd DLite
python3 --version
python3 -m datamak_lite.cli --help
```

The CLI uses Python 3.10 or later and its standard library. The optional
[Mac menu-bar app](datamak_lite/menubar/README.md) also needs macOS 14 or later
and the Xcode Command Line Tools.

You can also give a local coding assistant the DLite repository URL and ask it
to install DLite for your current workspace. Give the assistant your research
workspace path. For a full Mac setup with Codex, this request authorizes
Personalization and Open at Login.

> Read `AGENTS.md` and `datamak_lite/agents/setup.md`. Set up DLite for my
> research workspace and install or adapt the `$dlite` skill. I authorize adding
> both DLite rules from section 4 to my personal Codex instructions on this Mac.
> Keep my existing instructions and reuse any DLite rules already present.
> Install and open DLite User and enable Open at Login for my macOS account.
> Verify Personalization, the app and its project list, and login registration.
> Tell me what still needs my attention.

For a minimal setup, ask for the CLI and skill only. You can request project-only
instructions, install the Mac app separately, or authorize either persistent
setting on its own. For manual setup, see the
[agent setup guide](datamak_lite/agents/setup.md) and the
[Mac app instructions](datamak_lite/menubar/README.md#install-and-open-dlite-user).

### Choose a workflow

For the full Datamak workflow, start with:

- `datamak/database/create_gyrokinetic_db.py`: database bootstrap and schema evolution.
- `datamak/gui/app.py`: Flask entry point for the operator GUI.
- `datamak/batch/`: batch DB creation, remote deployment, sync, and monitoring
  utilities.
- `datamak/db_update/`: source-ingestion and GK-input creation workflows.
- `datamak/db_surrogate/`: surrogate-model training, prediction, estimation, and
  cleanup tools.
- `datamak/tests/`: full Datamak workflow tests.

For Datamak Lite, start with:

- `datamak_lite/design/design_plan.md`: product direction and data model.
- `datamak_lite/design/sidecar_packet_v1.md`: `datamak_lite.json` sidecar format.
- `datamak_lite/agents/workflow.md`: agent-facing development and maintenance workflow.
- `datamak_lite/agents/maintenance_protocol.md`: how humans and agents keep Lite metadata
  updated during daily work.
- `datamak_lite/docs/lite_overview.md`: overview and relationship to external campaign
  data-management tools.
- `datamak_lite/docs/figure_metadata_policy.md`: requirement that generated figures write
  importable metadata.
- `datamak_lite/docs/new_code_onboarding.md`: how to integrate another simulation or
  analysis code.
- `datamak_lite/presentations/lite_overview/presentation.tex`: Lite overview slide deck.

## Full Datamak Prerequisites

- Python 3
- A local virtual environment for this repo
- Python packages from `datamak/requirements.txt`
- `pyrokinetics` installed separately if you need GK-input generation workflows
- Access to Flux and/or Perlmutter only if you need remote workflow execution

The base Python requirements are:

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install --upgrade pip
python3 -m pip install -r datamak/requirements.txt
```

`pyrokinetics` is not installed by `datamak/requirements.txt`. Install it from your own
checkout or shared environment if you plan to run input-generation workflows.

## Environment Setup

Full Datamak uses `datamak_data/` by default. To select a different working
data directory, set `DATAMAK_ROOT` to its absolute path:

```bash
export DATAMAK_ROOT="/absolute/path/to/datamak_data"
```

Print the export command for this checkout's default data directory with:

```bash
bash datamak/set_datamak_root.sh
```

To persist it in your shell profile:

```bash
echo 'export DATAMAK_ROOT="/absolute/path/to/datamak_data"' >> ~/.zshrc
```

`DTWIN_ROOT` is still accepted as a compatibility fallback, but new setups should
use `DATAMAK_ROOT`.

## Full Datamak Commands

Create or refresh the main Datamak database:

```bash
.venv/bin/python datamak/database/create_gyrokinetic_db.py
```

Start the full Datamak Flask GUI:

```bash
.venv/bin/python datamak/gui/app.py
```

Open:

```text
http://127.0.0.1:5000/
```

Run the full Datamak test suite:

```bash
.venv/bin/python common/tests/run_tests.py
```

## First GUI Steps

1. Start the server with `.venv/bin/python datamak/gui/app.py`.
2. Open `http://127.0.0.1:5000/` in your browser.
3. If you are starting from scratch, create `datamak_data/gyrokinetic_simulations.db`
   with the database command above.
4. Use the GUI workflow and database panels to inspect rows and run supported
   actions.
5. Enter per-user Perlmutter and Flux settings in the GUI only if you need
   remote workflows.

If the page does not load, check the terminal running Flask first.

## Per-User Runtime Configuration

Datamak stores per-user workflow configuration outside the main database. By
default the config path is:

```text
~/.config/datamak/config.json
```

This path can be overridden with:

- `DTWIN_CONFIG`
- `XDG_CONFIG_HOME`

The GUI writes Perlmutter and Flux runtime settings there. Source-location
metadata should not be treated as GUI-local settings; source definitions belong
in workflow/database state.

## Datamak Lite Core Concepts

Lite stores five generic object types in SQLite:

- `entity`: project, simulation, pool, dataset, restart, analysis, figure, or
  paper result.
- `relation`: directed link such as `uses_input`, `restart_from`, `produces`,
  `analyzes`, `plots`, `compares_to`, or `supersedes`.
- `artifact`: concrete file or directory path attached to an entity.
- `metric`: compact scalar metadata or result.
- `note`: Markdown comment, decision, warning, or todo.

Operational status and scientific status are separate. A run can finish
successfully while still being a candidate, superseded, or suspect result.

## Datamak Lite Commands

Run these from this checkout:

```bash
python3 -m datamak_lite.cli init project.sqlite
python3 -m datamak_lite.cli seed-demo project.sqlite
python3 -m datamak_lite.cli report project.sqlite --entity figure_demo_transport_summary
python3 -m datamak_lite.cli serve project.sqlite
```

Refresh a full project view from one profile:

```bash
python3 -m datamak_lite.cli refresh-project path/to/project_profile.json
python3 -m datamak_lite.cli refresh-project path/to/project_profile.json --dry-run
```

A project profile centralizes project-specific paths outside the generic Lite
package. See `datamak_lite/examples/generic_project_profile.json` for the
expected shape.

Import a sidecar packet:

```bash
python3 -m datamak_lite.cli validate-packet path/to/datamak_lite.json
python3 -m datamak_lite.cli import-packet project.sqlite path/to/datamak_lite.json
```

Create a generic pool sidecar:

```bash
python3 -m datamak_lite.cli create-pool-marker POOL_ROOT
python3 -m datamak_lite.cli create-pool-packet POOL_ROOT \
  --project-uid campaign_example \
  --uses-dataset-uid dataset_example_input \
  --dataset-path /path/to/input_dataset \
  --note "Why this pool was prepared."
```

`create-pool-marker` writes `README.md` and `datamak_pool.json` so future
humans and agents can recognize the directory as a Datamak-style pool.

Run the machine-level acceptance checks before trusting Datamak-style worker
pools on a new HPC system or after changing the scheduler/runtime wrapper:

```bash
python3 datamak_lite/tools/datamak_hpc_acceptance.py run \
  --machine MACHINE_NAME \
  --scheduler pbs \
  --datamak-root "$(pwd)" \
  --require-allocation
```

The report is stored under `~/.datamak/hpc_acceptance/MACHINE_NAME/`, with a
machine-specific profile at `~/.datamak/machine_profile_MACHINE_NAME.json`.

Import an existing project registry or folder inventory:

```bash
python3 -m datamak_lite.cli import-project-registry project.sqlite path/to/campaign_registry.db
python3 -m datamak_lite.cli import-folder-inventory project.sqlite path/to/folder_inventory.txt
```

Import figure audit metadata:

```bash
python3 -m datamak_lite.cli import-figure-audits project.sqlite path/to/figure_directory
```

## User-Level Project Index

New DLite workspaces save their project profile and database under `.DLite/`.
Existing profiles and databases can stay where they are. When given a workspace,
`refresh-project` and `register-project` look in both `.DLite` and `.datamak_lite`.
Use `--project-dir` to select a directory, or pass the exact profile path
when a workspace has multiple profiles.

```bash
python3 -m datamak_lite.cli refresh-project /path/to/workspace --project-dir .datamak_lite
```

The user-level index stores the registered paths:

```text
~/.datamak/projects.json
```

Set `DATAMAK_HOME` or pass `--config-dir` to use a different config directory.
Register a project profile explicitly:

```bash
python3 -m datamak_lite.cli register-project path/to/project_profile.json --set-default
python3 -m datamak_lite.cli list-projects
python3 -m datamak_lite.cli resolve-project campaign_west57929 --field database
```

`refresh-project` updates this index automatically after a successful
non-dry-run refresh. Use `--no-register` to suppress that side effect.
Datamak Lite can read an older `campaigns.json` index until the first project
registration writes `projects.json`.

## Literature Catalogue

Datamak Lite can keep a shared paper/review metadata catalogue at
`$DATAMAK_HOME/literature.sqlite` (default `~/.datamak/literature.sqlite`).
Datamak Lite databases remain in their project workspaces. The literature catalogue
stores bibliographic identities and references to existing files; review notes,
PDFs, claims, reports, and slides stay in their current folders.

Discover and register existing reviews from explicitly supplied local roots:

```bash
python3 -m datamak_lite.cli literature-discover /path/to/Reviewing
python3 -m datamak_lite.cli literature-import /path/to/Reviewing/topic --dry-run
python3 -m datamak_lite.cli literature-import /path/to/Reviewing/topic
python3 -m datamak_lite.cli literature-reviews
python3 -m datamak_lite.cli literature-find 'title words or DOI'
python3 -m datamak_lite.cli literature-duplicates
```

Import indexes structured `paper_notes/` fields and existing `References/` PDF
paths. Scoped `web_notes/` and `web_pdfs/` remain provisional. It does not move,
rewrite, download, or delete review files. Legacy reviews can be registered even
when their paper metadata is incomplete; inspect the import's reported gaps.
An available PDF is not evidence that the paper has been reviewed.

A paper can belong to multiple reviews, each with its own note paths, review
depth, and corpus status. Normalized DOI/arXiv identifiers and explicit stable
paper UIDs identify known papers. Title similarity only suggests possible
duplicates for inspection; it never merges records. Identical filenames in
different folders do not establish paper identity.

Register or enrich a paper using the review UID from `literature-reviews`:

```bash
python3 -m datamak_lite.cli literature-add-paper REVIEW_UID \
  --title 'Paper title' --doi '10.1234/example' \
  --pdf /path/to/References/paper.pdf \
  --note /path/to/paper_notes/paper.md --depth comparative
```

Use `--uid PAPER_UID` to refine a known incomplete record or link it to another
review, `--arxiv ID` for an arXiv identifier, and `--corpus-status provisional`
for unpromoted scoped web material. New or deliberately updated paper notes can
record `Paper ID`, `Title`, `Authors`, `Year`, `DOI`, `arXiv`, `Local path`, and
`Review depth` as Markdown fields. The catalogue does not store accepted claims
or promote interpretations between reviews. All catalogue commands except
`literature-discover` accept `--db PATH`; lookup/list commands support `--json`
and do not create a database when none exists.

## Metadata Policy

Every important run, pool, analysis, and generated figure should leave a small
metadata trace:

```text
object_root/
  datamak_lite.json
```

The sidecar should contain compact metadata only: stable entity IDs, important
paths, upstream/downstream relations, scalar metrics, and notes. It should not
copy large simulation or analysis data.

The central SQLite database is a queryable project view. If it becomes stale,
it can be rebuilt by running `refresh-project` on the project profile.

## Remote Workflow Notes

Remote execution is not required to start the project locally, but it is
required for the full batch/HPC workflow.

- Perlmutter is used for batch job launch, execution, and monitoring.
- Flux is used by the full-auto TRANSP workflow.
- Those flows depend on site access, SSH, and external runtime tools that are
  not fully provisioned by this repository alone.

Start with the local Flask server and local database first. Add HPC
configuration only when the local workflow is working.

## Tests

```bash
.venv/bin/python common/tests/run_tests.py
python3 -m unittest discover -s datamak_lite/tests -p 'test_datamak_lite_core.py'
python3 -m unittest discover -s datamak_lite/tests -p 'test_datamak_hpc_acceptance.py' -v
```
