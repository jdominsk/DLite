---
name: dlite
description: Use DLite first for project discovery, HPC job and pool preparation, simulation status, files, restarts, history, archives, diagnostic inputs, figure lineage, code and analysis provenance, metadata updates and literature reviews.
---

# DLite

## Local installation

Use `DLITE_ROOT` and `DLITE_PYTHON`, then legacy `DATAMAK_LITE_ROOT` and
`DATAMAK_PYTHON`. Fill gaps from `checkout` and `python` in
`~/.config/dlite/lite.json` (or `~/.config/datamak/lite.json` if absent).
Use the selected Python to run `-m dlite.cli` from the checkout. Default
to `python3` and this checkout, two levels above the skill directory.
Let the CLI discover the registry.

## Read the catalog

Compact reads exclude private projects and bare databases.
Use `find-projects [fragment]` for discovery. For a shared database,
match `list-projects --json` entries by database and workspace. If still
ambiguous, show distinguishing folders and ask once. Keep the exact
`--project-uid UID` or profile path on every single-project read.

- `project-summary` counts simulations and stale activity.
- `find-runs [--pool-uid POOL] [--state STATUS]` filters recorded labels.
- `entity-evidence --entity RUN --topic restart` gives job, attempt, last
  check, checkpoint path and saved step. Use `files` for inputs, `lineage`
  for linked UIDs, `archive` for coverage and `failure` for log paths.

For cross-project activity use `recent-runs [--machine SITE] [--code CODE]
[--state STATUS] [--group-by pool]`. Check `unavailable`. Matching cases
rank pools while counts cover all visible members. Page with `--cursor`
and the returned `next_cursor`.

Keep status checks read-only. Flag missing or stale evidence. Distinguish
planned paths, recorded paths and verified files. Check only necessary
files within transfer limits. Compare [attempts and checkpoints](references/pools.md#read-a-live-pool)
before reporting progress. Keep scientific judgments separate.
For gaps, check scoped `project-coverage` or `report --entity UID`.
For conflicts or recovery, use [dlite-audit](../dlite-audit/SKILL.md)
and `doctor [--project-uid UID]`.

## Other tasks

- For authorized imports, figures or code changes use [maintenance](references/maintenance.md).
- For checkpointable pools or worker switches use
  [individual handoffs](references/pools.md#prepare-workers-for-individual-handoffs).
  [Register prepared jobs](references/pools.md#register-a-prepared-job)
  in project and site catalogs. Stage `./submit.sh` for new batches with
  `prepare-job --batch-script`. Only the operator submits.
- For papers and PDFs use [literature](references/literature.md).
