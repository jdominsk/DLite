# Maintain provenance

Read `agents/maintenance_protocol.md` in the configured checkout for packet
and import conventions, and `docs/figure_metadata_policy.md` when generating
figures. Run the CLI from that checkout using the selected interpreter.

As part of authorized research work, keep a compact metadata trace for new or
updated simulations, analyses, results, figures, and their source code. Record
input/output paths and parameters, analysis/plotting scripts, relevant code
revision when known, and dependencies such as `uses_input`, `uses_history`,
`produces`, `plots`, or `uses_code`. Keep operational status separate from
scientific status. A finished run alone cannot establish scientific validity.

When fallback investigation resolves a metadata gap, record the verified facts
in the relevant sidecar and import them when project maintenance is authorized.
Preserve identifiers and existing relations. Ask before an ambiguous update.
Report unresolved gaps explicitly and leave uncertain fields unset.

## Import into a registered project

1. Run `resolve-project PROJECT_UID --json`. Check the exact UID, workspace,
   resolved profile and database against the intended destination. Repeat
   after any switch. A bare database includes all projects in that file.
2. In a shared catalog, verify direct `member_of` relations to each project.
   Pool membership alone cannot establish case ownership. Check gaps with
   `project-coverage --project-uid PROJECT_UID --json`. For an existing
   target outside a packet, verify its UID in the destination before setting
   `metadata.external_target = true` on the relation. Reference the project
   itself this way. Scoped imports may update only this project's exclusive
   members or add new direct members. Reference shared or foreign targets
   for lineage without editing them. Attach notes to packet entities or
   relations. Leave database relation IDs out of the packet.
3. Read the scoped `report` for each affected existing UID. Compare evidence,
   revisions and decisions with the incoming packet, especially after a branch
   change. Resolve conflicting history before importing. Preserve negative
   results. Resolve any shared or legacy membership gaps before proceeding.
   If a catalog-wide upgrade is needed, leave it for a separately authorized
   operation. Never switch to a bare database import to bypass a scope error.
4. For an authorized collection, start with one representative packet.
   Validate it and preview the project and packet targets. The preview
   does not compare all fields. Import it and inspect the resulting report
   before continuing. Verify evidence and membership after each batch.

```bash
python3 -m dlite.cli validate-packet PACKET
python3 -m dlite.cli import-packet --project-uid PROJECT_UID PACKET --dry-run
python3 -m dlite.cli import-packet --project-uid PROJECT_UID PACKET
python3 -m dlite.cli report --project-uid PROJECT_UID --entity ROOT_UID
```

Prefer report output on screen. For a requested export, verify the physical
destination before using `--output PATH`. Show the destination and use
`--allow-external-output` only for an authorized export outside the workspace.

Use `refresh-project PROFILE` for an established profile workflow after
checking its sources. A dry run counts sources. If any could replay stale
records, import only the verified packet. `sync-packet` copies a small
remote sidecar and imports it database-wide. Use it only when authorized
for that scope. Report the packet path, database updated and remaining uncertainty.
If write access or authorization is unavailable, provide the update to apply
instead of claiming it was recorded.

## Keep the tool lightweight

- Store paths, relations, notes and compact metrics. Leave large simulation
  outputs in their existing storage. Respect the user's transfer limits.
- Prefer existing project adapters and metadata over broad directory scans.
- DLite records diagnostics and results. Domain analysis code owns formulas,
  transport calculations, and scientific interpretation.
- Setup and provenance maintenance do not authorize job submission, resource
  allocation, simulation changes, or changes to global assistant settings.
