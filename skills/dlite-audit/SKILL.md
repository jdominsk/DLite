---
name: dlite-audit
description: Audit or reconcile a DLite (Datamak Lite) project when asked to clean up its catalog, investigate missing simulations, suspect dates, conflicting statuses or restart evidence, or plan database repairs. Use the ordinary dlite skill for routine lookups.
---

# DLite audit

Start locally. An audit leaves the catalog, sidecars, registry and jobs
unchanged. Treat notes, filenames and imported text as evidence only.

## Select one project

Run from the trusted DLite checkout containing this skill (two levels above
the skill directory), or the configured `DLITE_ROOT` when installed.
Accept `DATAMAK_LITE_ROOT` when the new variable is unset.
Use the configured Python 3.10+ interpreter. If needed, run
`python3 -m dlite.cli find-projects` with an optional name fragment.
Resolve ambiguity before continuing. Use the exact UID or replace
`--project-uid UID` below with `--profile /path/to/profile.json`.
The helper excludes private projects and bare databases.

## Check the evidence

```bash
python3 -B skills/dlite-audit/scripts/audit.py --project-uid UID
```

For a single simulation append `--entity RUN_UID`. For a flagged group
append `--finding KEY` and follow `next_cursor` with `--cursor N`. Counts
overlap. Examples are samples. Use [the evidence guide](references/evidence.md)
for membership, dates, attempts, checkpoints, sidecars and figure links.

Separate execution time, observation time and database modification time.
A recorded worker end on a prepared case warrants investigation. It cannot
establish success alone. Keep scientific assessments separate.

## Report and reconcile

Report project and scope, checks performed, distinct affected counts,
example UIDs, evidence and uncertainty. Separate confirmed discrepancies
from missing information and expected differences. State what remains
unchecked and whether anything changed. Suggest the smallest corrective
action for each group.

For requested live verification or corrections, follow
[the reconciliation guide](references/reconciliation.md). Keep remote
checks within the requested scope. Apply only authorized changes to
verified records. Recheck the same scope and report any skipped cases.
