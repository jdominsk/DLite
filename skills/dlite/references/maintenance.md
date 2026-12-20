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

Use the maintained CLI for production writes. Verify the packet belongs to
the selected project and confirm the database path before importing.

```bash
python3 -m dlite.cli validate-packet /path/to/datamak_lite.json
python3 -m dlite.cli import-packet /path/to/project.sqlite /path/to/datamak_lite.json
python3 -m dlite.cli report --project-uid PROJECT_UID --entity ROOT_UID
```

Use `refresh-project PROFILE` for an established profile workflow after
checking its sources. Use `sync-packet` for an authorized small remote sidecar
transfer. Report the packet path, the database updated, and remaining uncertainty.
If write access or authorization is unavailable, provide the update to apply
instead of claiming it was recorded.

## Keep the tool lightweight

- Store paths, relations, notes and compact metrics. Leave large simulation
  outputs in their existing storage. Respect the user's transfer limits.
- Prefer existing project adapters and metadata over broad directory scans.
- Datamak records diagnostics and results. Domain analysis code owns formulas,
  transport calculations, and scientific interpretation.
- Setup and provenance maintenance do not authorize job submission, resource
  allocation, simulation changes, or changes to global assistant settings.
