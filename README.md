# DLite (Datamak Lite)

DLite tracks research projects in SQLite. Use it to monitor simulations and
pools, find their inputs and outputs, and trace figures and analyses back to
the runs that produced them. Your data stays in its existing locations.

## Repository layout

- [`dlite/`](dlite/) contains the Python package, CLI, web GUI, macOS app,
  and tools. See the [architecture guide](docs/ARCHITECTURE.md).
- [`docs/`](docs/) includes the [wiki](docs/wiki/Home.md) and design notes.
- [`examples/`](examples/) provides sample project profiles and pool packets.
- [`agents/`](agents/) and [`skills/`](skills/) provide the setup guides and
  installable DLite and DLite Audit skills.
- [`tests/`](tests/README.md) contains the test suite and runner.

## Start Here

### Install DLite (Datamak Lite)

Set `DLITE_REPO_URL` to the DLite repository's clone URL and run these
commands on the computer where you want to use it. For a private repository,
sign in to Git with an account that has access.

```bash
git clone --branch main "$DLITE_REPO_URL" DLite
cd DLite
python3 --version
python3 -m dlite.cli --help
```

The CLI uses Python 3.10 or later and its standard library. The optional
[Mac menu-bar app](dlite/menubar/README.md) also needs macOS 14 or later
and the Xcode Command Line Tools.

You can also give a local coding assistant the DLite repository URL and ask it
to install DLite for your current workspace. Give the assistant your research
workspace path. For a full Mac setup with Codex, this request authorizes
Personalization and Open at Login.

> Read `AGENTS.md` and `agents/setup.md`. Set up DLite for my
> research workspace and install or adapt `$dlite` and `$dlite-audit`. I authorize adding
> both DLite rules from section 4 to my personal Codex instructions on this Mac.
> Keep my existing instructions and reuse any DLite rules already present.
> Install and open DLite User and enable Open at Login for my macOS account.
> Verify Personalization, the app and its project list, and login registration.
> Tell me what still needs my attention.

For a minimal setup, ask for the CLI and skills only. You can request project-only
instructions, install the Mac app separately, or authorize either persistent
setting on its own. For manual setup, see the
[agent setup guide](agents/setup.md) and the
[Mac app instructions](dlite/menubar/README.md#install-and-open-dlite-user).

### Optional command-line installation

To run `dlite` from any directory, install this checkout in a virtual
environment. Use a separate environment for each checkout so activating
one selects the intended branch.

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
dlite recent-runs --machine aurora --group-by pool
```

The distribution is named `datamak-lite`. Setuptools is needed only to
build it. The command and `python3 -m dlite.cli` share the same registry
and need no `DLITE_ROOT`. For a standalone copy of the HPC acceptance
tool, use `--dlite-root` or `DLITE_ROOT` to report the correct checkout.

To check both install formats offline, run
`python3 tests/packaging_check.py /path/to/wheelhouse` with a directory
containing a setuptools wheel that satisfies [pyproject.toml](pyproject.toml).

### DLite guides

- `docs/design/design_plan.md`: product direction and data model.
- `docs/design/sidecar_packet_v1.md`: `datamak_lite.json` sidecar format.
- `agents/workflow.md`: agent-facing development and maintenance workflow.
- `agents/maintenance_protocol.md`: how humans and agents keep Lite metadata
  updated during daily work.
- `docs/lite_overview.md`: overview and relationship to external campaign
  data-management tools.
- `docs/figure_metadata_policy.md`: requirement that generated figures write
  importable metadata.
- `docs/new_code_onboarding.md`: how to integrate another simulation or
  analysis code.
- `docs/presentations/lite_overview/presentation.tex`: Lite overview slide deck.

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
python3 -m dlite.cli init project.sqlite
python3 -m dlite.cli seed-demo project.sqlite
python3 -m dlite.cli report project.sqlite --entity figure_demo_transport_summary
python3 -m dlite.cli serve project.sqlite
```

Refresh a full project view from one profile:

```bash
python3 -m dlite.cli refresh-project path/to/project_profile.json
python3 -m dlite.cli refresh-project path/to/project_profile.json --dry-run
```

A project profile centralizes project-specific paths outside the generic Lite
package. See `examples/generic_project_profile.json` for the
expected shape.

Import a sidecar packet:

```bash
python3 -m dlite.cli validate-packet path/to/datamak_lite.json
python3 -m dlite.cli import-packet project.sqlite path/to/datamak_lite.json
```

DLite commits a complete packet in one transaction. A missing external target
or an existing UID with a different type or path rejects the whole packet.
See [import behavior](docs/ARCHITECTURE.md#packet-imports) for replay rules.

Create a generic pool sidecar:

```bash
python3 -m dlite.cli create-pool-marker POOL_ROOT
python3 -m dlite.cli create-pool-packet POOL_ROOT \
  --project-uid campaign_example \
  --uses-dataset-uid dataset_example_input \
  --dataset-path /path/to/input_dataset \
  --note "Why this pool was prepared."
```

`create-pool-marker` writes `README.md` and `datamak_pool.json` so future
humans and agents can recognize the directory as a DLite pool.
The example links an existing project and defines an input dataset. To
reference an existing input or history, pass its UID alone and omit
`--dataset-path`. To define a project, supply its UID and `--project-name`.
An existing sidecar with different content is preserved. Use `--output`
to write a separate proposal.

Run the machine-level acceptance checks before trusting Datamak-style worker
pools on a new HPC system or after changing the scheduler/runtime wrapper:

```bash
python3 dlite/tools/datamak_hpc_acceptance.py run \
  --machine MACHINE_NAME \
  --scheduler pbs \
  --dlite-root "$(pwd)" \
  --require-allocation
```

The tool writes `hpc_acceptance/MACHINE_NAME/` and
`machine_profile_MACHINE_NAME.json` under the selected DLite home.
Use `--dlite-home` or `--dlite-root` to override the home or checkout.

Import an existing project registry or folder inventory:

```bash
python3 -m dlite.cli import-project-registry project.sqlite path/to/campaign_registry.db
python3 -m dlite.cli import-folder-inventory project.sqlite path/to/folder_inventory.txt
```

Import figure audit metadata:

```bash
python3 -m dlite.cli import-figure-audits project.sqlite path/to/figure_directory
```

## Submit PBS and Slurm jobs

1. **Connect once per account.** When DLite first reaches Polaris, Aurora
   or Perlmutter during a status or quota check, choose **Enable** to
   install the recorder and keep it updated. **Later** saves your choice.
   Use **Storage → Job Tracking** to return to setup or stop updates.
2. **Ask your assistant to prepare the simulation or pool.** The current
   [DLite skill](skills/dlite/references/pools.md) registers the target in
   both databases and stages the submission script for a new batch.
3. **In the remote job directory, run `./submit.sh`** when you are ready.
   The wrapper passes options to PBS or Slurm and prints the accepted ID.
   DLite checks the recorded job on Refresh and hourly while the app runs.

This leaves native `qsub` and `sbatch` unchanged. Direct submissions
bypass the recorder. If you already have a submission script, DLite
preserves it. Verify how it records jobs before using it.

### Command-line setup and preparation

Without the app, check the login account from the machine with the
catalog. The second command enables tracking and allows the app to keep
the recorder updated. Substitute the site and owner from the first check.

```sh
python3 -m dlite.cli job-tracking --machine polaris
python3 -m dlite.cli job-tracking --machine polaris --enable-for OWNER
```

For manual preparation, choose the pool or standalone command. Supply
the batch filename that exists in the registered remote directory.

```sh
python3 -m dlite.cli prepare-job --project-uid PROJECT_UID --pool-uid POOL_UID --batch-script batch.pbs
python3 -m dlite.cli prepare-job --project-uid PROJECT_UID --run-uid RUN_UID --batch-script job.slurm
```

The target must already belong to the project. Add `--dry-run` to preview
its identity locally. The normal command records the preparation in the
project and on the site without launching a job. Retry the same command
after a connection failure. Wait for `registered` before submitting.
Run `prepare-job` for older staged targets as well. Repeating it for the
same target and directory reuses the original preparation. Register a
worker pool once, with its pool UID. Omit `--batch-script` to register
the target without creating a submission script.

### Existing PBS workflows

For a PBS account that uses [dqsub](dlite/tools/dqsub), install the optional
wrapper in `~/.local/bin/` after enabling the recorder. From a registered
pool or standalone run directory with identifying metadata, use `dqsub batch.pbs`.
For a dependency, use `dqsub -W depend=afterok:123.server batch.pbs`.
It preserves the working directory and PBS arguments, and prints the full
job ID to stdout. Use a batch submission that returns its ID. Interactive
sessions and suppressed job IDs are outside this workflow. Missing project,
target or machine information stops the command before submission.

### Direct recorder interface

Enabling tracking installs [the standalone Python script](dlite/tools/dlite_submit.py)
as `~/.dlite/bin/dlite_submit.py` on the login host. The human operator runs
one of these commands from the pool or run directory. For pools, DLite reads
the machine, project and pool IDs from `datamak_pool.json`. For a pool
with `batch.pbs`, an existing [submit.sh](dlite/tools/submit.sh) wrapper
can call the same Python script. Invoking `qsub`
or `sbatch` directly bypasses recording.

```sh
# PBS pool on Aurora or Polaris
python3 -B ~/.dlite/bin/dlite_submit.py -- batch.pbs

# Alternative for a PBS pool with a prerequisite job
python3 -B ~/.dlite/bin/dlite_submit.py -- -W depend=afterok:123.server batch.pbs

# Standalone Slurm run on Perlmutter
python3 -B ~/.dlite/bin/dlite_submit.py --machine perlmutter \
  --project-uid PROJECT_UID --run-uid RUN_UID -- job.sh
```

The script prints the accepted job ID and records it on that machine in
`$DLITE_HOME/operations.sqlite` (default `~/.dlite/operations.sqlite`).
If recording fails after acceptance, use the printed `--record-job` command
with the original UTC submission time. Do not resubmit the job. The Mac
dashboard checks known submissions for registered targets during refresh.
Worker claims and new solver samples establish what actually ran.
See [launcher and worker guidance](skills/dlite/references/pools.md).

## User-Level Project Index

New DLite workspaces save their project profile and database under `.DLite/`.
Existing profiles and databases can stay where they are. When given a workspace,
`refresh-project` and `register-project` look in both `.DLite` and `.datamak_lite`.
Use `--project-dir` to select a directory, or pass the exact profile path
when a workspace has multiple profiles.

```bash
python3 -m dlite.cli refresh-project /path/to/workspace --project-dir .datamak_lite
```

### DLite home and checkout

A new installation stores the project index in `~/.dlite/projects.json`.
The registry, literature catalogue and usage history
share one home. An explicit `--config-dir` takes precedence where supported,
followed by a nonempty `DLITE_HOME`, then the older `DATAMAK_HOME`.

With no override, DLite checks `~/.dlite` and then `~/.datamak` for
`projects.json` or `campaigns.json`. If both homes have an index, the
new one wins. An empty new directory leaves the old registry visible.
Discovery never copies, merges or moves files.

Use `DLITE_ROOT` to select the checkout for the launcher and
standalone acceptance tool. Use an absolute `DLITE_PYTHON` path for the
Mac app. The older `DATAMAK_LITE_ROOT` and `DATAMAK_PYTHON` variables
remain available as fallbacks.

Register a project profile explicitly:

```bash
python3 -m dlite.cli register-project path/to/project_profile.json --set-default
python3 -m dlite.cli list-projects
python3 -m dlite.cli project-status --project-uid campaign_west57929
python3 -m dlite.cli project-coverage --project-uid campaign_west57929
python3 -m dlite.cli list --project-uid campaign_west57929
python3 -m dlite.cli report --project-uid campaign_west57929 --entity ENTITY_UID
```

Use the exact UID or replace `--project-uid UID` with the profile JSON path.
Use `--json` with status or coverage for structured results. Coverage counts
linked records outside the selected project, including cases in shared pools.
It leaves membership unchanged. A bare SQLite path selects the whole database.
To open one project in the browser, run `python3 -m dlite.cli serve path/to/project_profile.json`.
Use `list-projects --include-private` to include private registrations.

`refresh-project` updates this index automatically after a successful
non-dry-run refresh. Use `--no-register` to suppress that side effect.
Datamak Lite can read an older `campaigns.json` index until the first project
registration writes `projects.json`.

### Compact agent reads

The [DLite skill](skills/dlite/SKILL.md) handles these lookups for you.
For a known project it can answer a routine status question with one local
read. The commands below return JSON and leave the catalog unchanged.

| Question | Command after `python3 -m dlite.cli` |
|---|---|
| Which registered projects match this name? | `find-projects [query]` |
| Which simulations were active most recently? | `recent-runs` |
| Which AGIK pools or standalone runs were active on Aurora? | `recent-runs --machine aurora --code AGIK --group-by pool` |
| How many simulations succeeded and how old are the observations? | `project-summary --project-uid UID` |
| Which cases in this pool have status `failed`? | `find-runs --project-uid UID --pool-uid POOL --state failed` |
| What evidence is recorded for this case? | `entity-evidence --project-uid UID --entity CASE --topic archive` |

`recent-runs` searches registered projects or accepts one exact `--project-uid`.
It ranks by recorded execution activity. Use `--order-by observed_at` for
status checks or `--order-by updated_at` for catalog edits. With `--group-by pool`,
the latest matching case sets the activity date. The badge and counts cover
all visible cases in that pool. Check `unavailable` for incomplete searches.
Pass `--cursor N` with the returned `next_cursor` to continue any paged read.

Other evidence topics are `failure`, `restart`, `files` and `lineage`. A profile
can replace the UID selector for the single-project commands. Compact reads
exclude private projects. A recorded job, checkpoint or archive path alone
cannot confirm current progress or
availability. See [scope and pagination](docs/ARCHITECTURE.md#compact-agent-reads)
and the [workflow comparison](tests/benchmarks/README.md#phase-3-results).

#### Checking the desktop setup

Ask the assistant to check DLite for a specific project. On a Mac, open
**Projects**, select the project and expand **Project details → Check DLite**.
The CLI also supports a check of one record.

```bash
python3 -m dlite.cli doctor
python3 -m dlite.cli doctor --project-uid UID --entity RUN_UID
```

The first command checks the installation, skill files and local index.
Add `--project-uid UID` to check the registration, catalog and observation
times. An `unknown` check identifies a limit on the evidence. For example,
DLite can see a skill file without knowing whether the assistant loaded it.
The check leaves data unchanged and never signs in or checks remote files.

#### Auditing a project

For occasional cleanup, point the assistant to
[`skills/dlite-audit/SKILL.md`](skills/dlite-audit/SKILL.md) in this checkout.
For example, ask “Audit my project locally. Explain why old simulations look
recent, check missing pool cases and propose corrections without changing
anything.” The skill includes a read-only checker that reports counts and
sample IDs. It keeps live checks and repairs separate.

For an authorized correction, follow the
[project import guide](skills/dlite/references/maintenance.md#import-into-a-registered-project).
`import-packet --project-uid UID PACKET --dry-run` checks the destination,
membership and references. Compare the affected reports with the packet
before applying it. The preview does not show individual field changes.
Project reports written with `--output PATH` normally stay in the selected
workspace. Use `--allow-external-output` only for an intentional export.

#### Optional local usage report

Open **Token count** in the Mac app and enable **Count DLite commands**.
The CLI equivalent is `python3 -m dlite.cli agent-usage --enable`. Omit
the flag to see totals by operation or use `--disable` to stop recording
and keep past measurements. Counting starts off for each DLite config
directory. The app and CLI can work without a hook.

DLite counts successful compact lookups, reports, registry queries, imports
and other [supported CLI commands](dlite/core/agent_usage.py). One write
command can update many cases. Dry runs, dashboard refreshes, direct Python
calls and simulation CPU or GPU time are excluded. The estimate divides
combined UTF-8 output bytes by 3.5. [Accuracy](tests/benchmarks/README.md#compact-read-efficiency)
depends on the response.

The local history is stored in `agent-usage/events.jsonl` under the DLite
home (by default `~/.dlite` for new installations). It records UTC time, operation, output
size and elapsed microseconds. Arguments, paths, project IDs and response
text are excluded. When a workspace can read this history but cannot append,
the CLI can leave a receipt in a private account-specific directory under
`/tmp`. The Mac app collects it on local refresh, using a random receipt ID
to prevent duplicate counts. Uncollected receipts can disappear if the
system clears temporary files.

The [Mac panel](dlite/menubar/README.md#dlite-token-count) also offers a
separate opt-in comparison with local Codex counters. This comparison is
specific to the Mac user and stays outside research databases.

## Literature Catalogue

DLite keeps the shared paper and review catalogue in `literature.sqlite`
under the selected DLite home. Project databases remain in their workspaces.
The catalogue stores bibliographic identities and file references. Review notes,
PDFs, claims, reports, and slides stay in their current folders.

Discover and register existing reviews from explicitly supplied local roots:

```bash
python3 -m dlite.cli literature-discover /path/to/Reviewing
python3 -m dlite.cli literature-import /path/to/Reviewing/topic --dry-run
python3 -m dlite.cli literature-import /path/to/Reviewing/topic
python3 -m dlite.cli literature-reviews
python3 -m dlite.cli literature-find 'title words or DOI'
python3 -m dlite.cli literature-duplicates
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
python3 -m dlite.cli literature-add-paper REVIEW_UID \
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

## Tests

Run the [DLite test suite](tests/README.md) from the checkout root.

```bash
python3 tests/run_tests.py
python3 tests/run_tests.py --pattern test_dlite_core.py --no-report
```

## Citation

DLite builds on the original Datamak software.

Dominski, J., Churchill, R. M., Villar, A. S., & Parra Diaz, F. (2026, March 27).
*DATAMAK* [Computer software].
https://doi.org/10.11578/dc.20260327.2
