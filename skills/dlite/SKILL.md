---
name: dlite
description: Use DLite (Datamak Lite) for project discovery, simulation status, files, restart/history, archives, diagnostic inputs, figure lineage, code and analysis provenance, metadata updates and literature reviews.
---

# DLite

## Local installation

Run `python3 -m dlite.cli` from `DATAMAK_LITE_ROOT` or the DLite checkout
(two levels above this file in the source tree). At installation record the
verified checkout and interpreter here.

## Read the catalog first

Use the exact project UID. If unknown, use `find-projects` with no argument
unless you have a name or UID fragment. Ask on ambiguity. Compact reads
exclude private projects and bare databases. A profile path can replace
`--project-uid UID`.

Choose the smallest read for the question. Append it to the CLI above.

```text
project-summary --project-uid UID
find-runs --project-uid UID [--pool-uid POOL] [--state STATUS]
entity-evidence --project-uid UID --entity ID --topic TOPIC
```

Filter by recorded status, e.g. `--state failed`. For one run’s progress,
use `restart` for the job, stale flag and saved step. Other topics are
`failure`, `archive`, `files` and `lineage`. Pass `next_cursor` as `--cursor N`
for another page. For gaps or detail, use `project-coverage` or
`report --entity ID` with the same project selector.

Keep status requests read-only. Report stale or missing evidence. Check only
necessary files and respect transfer limits. Recorded paths and statuses
cannot confirm file availability or live progress. For live pools, distinguish
catalog, current worker attempt and scheduler evidence. Confirm advancement
with a saved step or time beyond the restart point. Keep scientific and
operational status separate.

## When needed

- For authorized provenance updates or figure creation, read
  [maintenance](references/maintenance.md). Preserve IDs and relations.
  Setup and maintenance grant no authority to launch or change jobs.
- For paper lookup, review registration or PDF locations, read
  [literature](references/literature.md).
