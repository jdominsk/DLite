# Archive referenced data and update DLite paths

Recorded on 2026-12-15 as an idea in DLite Development.

## Goal

Keep the registered DLite database live in the project workspace. Keep the
project's records, IDs, notes, metrics, and dependency relations in that database.
When files are archived and verified, update their existing catalog paths to the
archive location. The same project view should answer where the data live and
how to retrieve them.

## Current state

The dashboard flags runs and exports eligible Perlmutter GX directories as a
path list. Planning, transfer, verification, and receipt import are separate
steps. A November 2026 Perlmutter transfer recorded 25 full-inventory snapshots.
The dashboard puts those runs under **Archive needs review** because it accepts
a different fingerprint method and the source rows lack a matching inventory
observation. Historical archives explicitly excluded some restart files. Later
transfer waves have a local submission record and their verification remains
unconfirmed in the catalogs reviewed. [Current archive workflow](../../dlite/menubar/README.md#flag-runs-for-archive)

## Proposed workflow

1. **Plan.** A read-only CLI resolves a registered project and its direct
   members. An opt-in profile supplies the allowed source roots and archive
   destination. Start with explicit selections, then let projects opt into
   automatically selecting newly completed runs. Show the exact archive units,
   estimated bytes, existing coverage, and reasons for deferral. Resolve linked
   history and restart dependencies and flag any required file outside the
   selected units. Shared catalogs retain project scope.
2. **Transfer at the source facility.** Reuse the Perlmutter HPSS worker and its
   streamed transfer and independent readback. Recheck producer state and source
   stability, and inventory only the selected paths. For GX, preserve the full
   selected directory, including history and restarts. Skip a verified match
   for the same source location, fingerprint method and digest, payload scope,
   and destination policy. Preserve working copies. Bring back compact receipts
   and summaries while the payload stays at the facility.
3. **Verify and update paths.** A typed receipt importer validates the source
   identity, selected revision, and exact manifest coverage. In one transaction,
   it records the verified revision and verification evidence in the live catalog
   and updates the matching `entity.path` and `artifact.path` values in place.
   A whole-run path changes after full directory verification. For an individual
   file, retain the archive URI and enough member information to retrieve that
   file, including the archive part and relative member path for tar bundles.
   Excluded files retain their current paths. Repeated imports are idempotent.
4. **Resolve for use.** The canonical path shown in DLite is the archive path.
   Record the original host and path as a lookup alias in archive-owned metadata.
   Refresh and discovery use the alias to recognize existing records. Scheduler
   checks and launchers use working filesystem paths. For analysis or restart,
   use an available working copy or restore the exact archived revision into a
   fresh staging directory on the facility. Show archived coverage, the latest
   source observation, and working-copy availability as distinct facts.

## Implementation notes

- Use a typed planner and receipt importer in `dlite/core/`, with thin
  CLI and menu-bar bindings. Keep project-specific roots and destination policy
  in the project profile. Use the same planner for dry runs and eventual
  scheduled work.
- The ordinary entity upsert replaces the stored path and metadata, and
  artifacts are keyed by entity, kind, and path. Update archived artifact rows
  by ID so metrics still reference the same artifact. Centralize working-path
  matching for packets, folder inventories, figure audits, and status sync.
  Preserve run status, scientific status, and membership through receipt import.
  [Repository writes](../../dlite/core/repository.py) · [Artifact schema](../../dlite/schema/dlite_schema.sql)
- Compare fingerprints only when their methods match. Keep previous verified
  revisions available in the catalog. If a source changes, publish a replacement
  path only after verifying the newly selected revision. A late receipt can
  document an older revision while the newer verified path stays authoritative.

## Validation plan

- Replay a verified November receipt against a matching source revision in a
  temporary catalog. Confirm the same entity and artifact IDs, notes, metrics,
  and relations remain associated after the resulting path update.
- Refresh from the original sidecar and run path-based discovery. Confirm the
  archive path persists, the original source resolves to the same record, and
  shared project membership remains correctly scoped.
- Repeat the plan and receipt import. Confirm duplicate work is skipped and
  partial, failed, or late receipts preserve the appropriate verified path.
  Check an explicitly excluded restart and a changed source inventory.
- Pilot one small approved Perlmutter GX archive and restore one referenced
  file by its recorded member path. Enable scheduling only after this loop works.
