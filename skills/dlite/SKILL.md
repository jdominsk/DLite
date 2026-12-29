---
name: dlite
description: Use DLite first for project discovery, HPC job and pool preparation, simulation status, files, restarts, history, archives, diagnostic inputs, figure lineage, code and analysis provenance, metadata updates and literature reviews.
---

# DLite

## Local installation

Use `DLITE_ROOT` for the checkout and `DLITE_PYTHON` for the interpreter.
When unset, accept `DATAMAK_LITE_ROOT` and `DATAMAK_PYTHON` during migration.
Read installation preferences from `~/.config/dlite/lite.json`, falling back
to `~/.config/datamak/lite.json` only if the new file is absent. Use its
`checkout` and `python` for settings the environment leaves unspecified.

Otherwise run `python3 -m dlite.cli` from the checkout two levels above
this source file. Record verified paths at installation. Let the CLI resolve
`DLITE_HOME` and discover existing registries.

## Catalog reads

Compact reads exclude private projects and bare databases.
For recent activity across projects, use `recent-runs [--machine SITE]
[--code CODE] [--state STATUS] [--group-by pool]`. Check `unavailable`.
Filters rank matching cases by execution activity. Counts cover whole visible pools.

For one project, use `find-projects [fragment]` if the UID is unknown.
Ask on ambiguity. Pass `--project-uid UID` (exact) or a profile path.

- `project-summary` counts simulations and stale activity.
- `find-runs [--pool-uid POOL] [--state STATUS]` filters by recorded status.
- `entity-evidence --entity UID --topic TOPIC` accepts failure, archive,
  files, lineage or restart (job, stale flag and saved step).

Pass `next_cursor` as `--cursor N` for another page. For gaps use scoped
`project-coverage` or `report --entity UID`.

Keep status requests read-only. Flag stale or missing evidence. Paths alone
cannot confirm availability. Distinguish scientific status, catalog, current
worker attempt and scheduler. Verify progress beyond restart from saved steps
or time. Check only necessary files and respect transfer limits.

For new checkpointable pools and operator requests to switch one worker,
follow [individual handoffs](references/pools.md#prepare-workers-for-individual-handoffs).

For PBS or Slurm preparations, follow [job registration](references/pools.md#register-a-prepared-job).
Register the target in the project and site databases as part of preparation.
For new batches, stage `./submit.sh` with `prepare-job --batch-script` and
leave submission to the human operator.

For authorized updates or figures read [maintenance](references/maintenance.md).
Preserve IDs and relations. Setup and maintenance never authorize job changes
or launches. For papers or PDFs read [literature](references/literature.md).
