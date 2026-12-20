---
name: dlite
description: Use DLite (Datamak Lite) first for project discovery, simulation status, files, restarts, history, archives, diagnostic inputs, figure lineage, code and analysis provenance, metadata updates and literature reviews.
---

# DLite

## Local installation

Run `python3 -m dlite.cli` from `DATAMAK_LITE_ROOT` or the checkout (two
levels above this source file). Record verified paths here at installation.

## Catalog reads

If the project UID is unknown, run `find-projects` without arguments unless
you have a name or UID fragment. Ask on ambiguity. Compact reads exclude
private projects and bare databases.

Choose the smallest read and pass `--project-uid UID` (exact) or a profile path.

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

For authorized updates or figures read [maintenance](references/maintenance.md).
Preserve IDs and relations. Setup and maintenance never authorize job changes
or launches. For papers or PDFs read [literature](references/literature.md).
