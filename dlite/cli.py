from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from contextlib import closing, redirect_stdout
from dataclasses import asdict
from functools import partial, wraps
from pathlib import Path
from time import perf_counter_ns

from dlite.adapters.literature_cli import add_literature_commands
from dlite.core.agent_read import MAX_RESPONSE_BYTES, find_projects, find_runs, project_summary
from dlite.core.entity_evidence import TOPICS, entity_evidence
from dlite.core.hpc_sites import SITES
from dlite.core.project_coverage import build_project_coverage, format_project_coverage
from dlite.core.project_read import CatalogSource, report_destination, resolve_catalog
from dlite.core.db import init_db
from dlite.core.report import render_entity_report
from dlite.core.repository import LiteRepository
from dlite.core.user_config import (
    format_projects,
    list_registered_projects,
    locate_project_profile,
    private_registration,
    register_project_profile,
    resolve_registered_project,
    user_index_path,
)
from dlite.core.validate import format_issues, has_errors, issues_as_json, validate_packet
from dlite.demo_seed import FIGURE_UID, seed as seed_demo
from dlite.gui import DEFAULT_HOST, DEFAULT_PORT


def _catalog_errors(command):
    @wraps(command)
    def checked(args: argparse.Namespace) -> None:
        try:
            command(args)
        except (OSError, ValueError, KeyError, sqlite3.Error) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            raise SystemExit(1) from None
    return checked


def cmd_init(args: argparse.Namespace) -> None:
    path = init_db(args.db)
    print(f"Initialized DLite database: {path}")


@_catalog_errors
def cmd_doctor(args: argparse.Namespace) -> None:
    from dlite.core.doctor import diagnose

    print(json.dumps(diagnose(args.project_uid, config_dir=args.config_dir, entity=args.entity)))


def cmd_seed_demo(args: argparse.Namespace) -> None:
    init_db(args.db)
    with LiteRepository(args.db) as repo:
        figure_uid = seed_demo(repo)
    print(f"Seeded example graph. Report target: {figure_uid}")


@_catalog_errors
def cmd_job_tracking(args: argparse.Namespace) -> None:
    from dlite.menubar.job_tracking import run_tracking_action

    payload = {"machine": args.machine}
    action = "tracking-check"
    if args.enable_for is not None:
        action = "tracking-enable"
        payload["owner"] = args.enable_for
    result = run_tracking_action(action, args.config_dir, payload)
    if result["state"] == "unavailable":
        raise ValueError(result["message"])
    print(json.dumps(result))


@_catalog_errors
def cmd_pool_handoff(args: argparse.Namespace) -> None:
    from dlite.core.pool_runtime import request_handoff

    db = args.pool_db.expanduser().resolve(strict=True)
    with closing(sqlite3.connect(db.as_uri() + "?mode=rw", uri=True, timeout=30)) as conn:
        message = request_handoff(conn, args.worker, args.case, root=db.parent,
                                  expected_job=args.job_id)
    print(json.dumps({"state": "requested", "worker": args.worker, "message": message}))


@_catalog_errors
def cmd_prepare_job(args: argparse.Namespace) -> None:
    from dlite.adapters.job_preparation import register_site, validate_batch_script
    from dlite.core.job_preparation import prepare_job

    database = resolve_catalog(project_uid=args.project_uid, config_dir=args.config_dir,
                               allow_database_only_registration=True).database
    register = register_site
    if args.batch_script is not None:
        validate_batch_script(args.batch_script)
        register = partial(register_site, batch_script=args.batch_script)
    job = prepare_job(database, args.project_uid, args.pool_uid or args.run_uid,
                      "pool" if args.pool_uid else "simulation", register, dry_run=args.dry_run)
    result = {**asdict(job), "database": str(database), "state": "preview" if args.dry_run else "registered"}
    if args.batch_script is not None:
        result.update(batch_script=args.batch_script, submit_script=str(Path(job.root) / "submit.sh"))
    print(json.dumps(result))


def _packet_repository(database: Path) -> LiteRepository:
    # Empty files can be preallocated by the caller. Let import_packet migrate
    # existing catalogs only inside its transaction.
    if database.is_file() and database.stat().st_size == 0:
        init_db(database)
    return LiteRepository(database)


@_catalog_errors
def cmd_import_packet(args: argparse.Namespace) -> None:
    from dlite.core.packet import import_packet, import_project_packet

    if args.project_uid is not None:
        print(json.dumps(import_project_packet(args.project_uid, args.packet,
                                               config_dir=args.config_dir, dry_run=args.dry_run)))
        return
    if args.dry_run or args.config_dir is not None:
        raise ValueError("Use --project-uid for a scoped import preview or a registry override.")
    _validate_packet_or_exit(args.packet)
    with _packet_repository(args.db) as repo:
        root_uid = import_packet(repo, args.packet)
    print(f"Imported packet: {args.packet}")
    print(f"Root entity: {root_uid}")


def cmd_validate_packet(args: argparse.Namespace) -> None:
    issues = validate_packet(args.packet)
    if args.json:
        print(issues_as_json(issues))
    else:
        print(format_issues(issues), end="")
    if has_errors(issues):
        raise SystemExit(1)


@_catalog_errors
def cmd_sync_packet(args: argparse.Namespace) -> None:
    from dlite.core.sync import PacketSyncError, PacketValidationError, planned_packet_path, sync_and_import_packet

    if args.dry_run:
        destination = planned_packet_path(args.db, args.packet, args.cache_dir)
        print(f"Would cache packet at: {destination}")
        return
    with _packet_repository(args.db) as repo:
        try:
            root_uid, local_packet = sync_and_import_packet(
                repo,
                args.packet,
                cache_dir=args.cache_dir,
                timeout_seconds=args.timeout,
            )
        except PacketSyncError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            raise SystemExit(2) from None
        except PacketValidationError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            raise SystemExit(1) from None
        print(f"Synced packet cache: {local_packet}")
        print(f"Root entity: {root_uid}")
        if args.report:
            print()
            print(render_entity_report(repo, str(root_uid)), end="")


@_catalog_errors
def cmd_create_pool_packet(args: argparse.Namespace) -> None:
    from dlite.adapters.pool_packet import build_pool_packet, write_pool_packet
    from dlite.core.packet import import_packet

    packet = build_pool_packet(
        args.pool_root,
        uid=args.uid,
        name=args.name,
        project_uid=args.project_uid,
        project_name=args.project_name,
        uses_dataset_uid=args.uses_dataset_uid,
        dataset_name=args.dataset_name,
        dataset_path=args.dataset_path,
        dataset_type=args.dataset_type,
        relation_type=args.relation_type,
        status=args.status,
        scientific_status=args.scientific_status,
        note=args.note,
        author=args.author,
    )
    if args.dry_run:
        import json

        print(json.dumps(packet, indent=2) + "\n", end="")
        return

    packet_path = write_pool_packet(packet, args.pool_root, args.output)
    print(f"Pool packet: {packet_path}")
    if args.import_db:
        _validate_packet_or_exit(packet_path)
        with _packet_repository(args.import_db) as repo:
            root_uid = import_packet(repo, packet_path)
            print(f"Imported packet into: {args.import_db}")
            print(f"Root entity: {root_uid}")
            if args.report:
                print()
                print(render_entity_report(repo, root_uid), end="")


def cmd_create_pool_marker(args: argparse.Namespace) -> None:
    from dlite.adapters.datamak_pool_marker import build_datamak_pool_marker, write_datamak_pool_marker

    marker = build_datamak_pool_marker(
        args.pool_root,
        pool_db=args.pool_db,
        status_command=args.status_command,
        interactive_launcher=args.interactive_launcher,
        lite_sidecar=args.lite_sidecar,
        worker_model=args.worker_model,
        recovery_command=args.recovery_command,
        notes=args.note or "",
    )
    written = write_datamak_pool_marker(
        args.pool_root,
        marker,
        write_readme=not args.no_readme,
        overwrite=args.overwrite,
    )
    print(f"Wrote DLite pool marker: {written['marker']}")
    if "readme" in written:
        print(f"Wrote pool README: {written['readme']}")
    if not args.overwrite:
        print("Existing marker or README files were preserved.")


def cmd_import_project_registry(args: argparse.Namespace) -> None:
    from dlite.adapters.project_registry import import_project_registry

    init_db(args.db)
    with LiteRepository(args.db) as repo:
        counts = import_project_registry(
            repo,
            args.registry_db,
            project_uid=args.project_uid,
            project_name=args.project_name,
        )
        print(f"Imported project registry: {args.registry_db}")
        print(
            "Counts: "
            f"projects={counts['projects']}, "
            f"histories={counts['histories']}, "
            f"jobs={counts['jobs']}, "
            f"relations={counts['relations']}"
        )
        if args.report:
            print()
            print(render_entity_report(repo, args.project_uid), end="")


def cmd_import_folder_inventory(args: argparse.Namespace) -> None:
    from dlite.adapters.folder_inventory import import_folder_inventory, read_inventory_file

    init_db(args.db)
    paths = read_inventory_file(args.inventory_file)
    with LiteRepository(args.db) as repo:
        counts = import_folder_inventory(
            repo,
            paths,
            project_uid=args.project_uid,
            discovery_source=args.discovery_source,
        )
        print(f"Imported folder inventory: {args.inventory_file}")
        print(f"Counts: added={counts['added']}, skipped_existing_path={counts['skipped_existing_path']}")
        if args.report:
            print()
            print(render_entity_report(repo, args.project_uid), end="")


def cmd_import_figure_audits(args: argparse.Namespace) -> None:
    from dlite.adapters.figure_audit import discover_figure_audit_files, import_figure_audits

    init_db(args.db)
    audit_files = discover_figure_audit_files(args.roots)
    with LiteRepository(args.db) as repo:
        counts = import_figure_audits(
            repo,
            audit_files,
            project_uid=args.project_uid,
            project_name=args.project_name,
            create_source_entities=not args.no_source_entities,
        )
        print("Imported figure audits:")
        for root in args.roots:
            print(f"  root: {root}")
        print(
            "Counts: "
            f"audits={counts['audits']}, "
            f"figures={counts['figures']}, "
            f"outputs={counts['outputs']}, "
            f"inputs={counts['inputs']}, "
            f"scripts={counts['scripts']}, "
            f"source_entities={counts['source_entities']}, "
            f"relations={counts['relations']}, "
            f"warnings={counts['warnings']}, "
            f"skipped={counts['skipped']}"
        )
        if args.report:
            print()
            print(render_entity_report(repo, args.project_uid), end="")


def cmd_refresh_project(args: argparse.Namespace) -> None:
    from dlite.core.project_profile import format_refresh_summary, refresh_project

    try:
        profile = locate_project_profile(args.profile, project_dir=args.project_dir)
        summary = refresh_project(profile, dry_run=args.dry_run, config_dir=args.config_dir)
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    print(format_refresh_summary(summary, dry_run=args.dry_run), end="")
    if summary.errors:
        raise SystemExit(1)
    if not args.dry_run and not args.no_register:
        try:
            if resolve_catalog(profile, config_dir=args.config_dir, profile_only=True) != summary.source:
                raise ValueError("The selected project changed during refresh. Check the profile and registration.")
            workspace = args.profile if args.profile.expanduser().is_dir() else None
            entry = register_project_profile(summary.source.profile_path, config_dir=args.config_dir,
                                             workspace=summary.source.workspace or workspace,
                                             set_default=args.set_default)
        except (ValueError, OSError) as exc:
            print(f"WARNING: project refresh succeeded but registration failed: {exc}", file=sys.stderr)
        else:
            print(f"Registered DLite project: {entry['uid']} in {user_index_path(args.config_dir)}")


def _catalog(args: argparse.Namespace) -> CatalogSource:
    return resolve_catalog(args.db_or_profile, project_uid=args.project_uid, config_dir=args.config_dir)


@_catalog_errors
def cmd_agent_read(args: argparse.Namespace) -> None:
    from dlite.core.agent_usage import record_read

    started = perf_counter_ns()
    if args.command == "find-projects":
        result = find_projects(args.query, config_dir=args.config_dir, cursor=args.cursor)
    elif args.command == "recent-runs":
        from dlite.core.recent_runs import recent_runs

        result = recent_runs(
            project_uid=args.project_uid, machine=args.machine, code=args.code, state=args.state,
            group_by=args.group_by, order_by=args.order_by, limit=args.limit, cursor=args.cursor,
            config_dir=args.config_dir,
        )
    elif args.command == "project-summary":
        result = project_summary(_catalog(args))
    elif args.command == "find-runs":
        result = find_runs(_catalog(args), pool_uid=args.pool_uid, state=args.state, cursor=args.cursor)
    elif args.command == "entity-evidence":
        result = entity_evidence(_catalog(args), args.entity, args.topic, cursor=args.cursor)
    else:
        raise ValueError("Unknown catalog read.")
    text = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    size = len(text.encode("utf-8"))
    if size > MAX_RESPONSE_BYTES:
        raise ValueError("Compact result exceeds 16 KiB. Narrow the query or use a scoped full report.")
    elapsed_us = (perf_counter_ns() - started) // 1000
    print(text)
    operation = f"entity-evidence.{args.topic}" if args.command == "entity-evidence" else args.command
    try:
        record_read(args.config_dir, operation, size + 1, elapsed_us)  # Include the final LF.
    except (OSError, ValueError):
        print("WARNING: DLite could not record usage for this read.", file=sys.stderr)


@_catalog_errors
def cmd_agent_usage(args: argparse.Namespace) -> None:
    from dlite.core.agent_usage import usage_report

    print(json.dumps(usage_report(args.config_dir, enable=args.enable), separators=(",", ":")))


@_catalog_errors
def cmd_project_status(args: argparse.Namespace) -> None:
    from dlite.core.project_status import build_project_status, format_project_status

    source = _catalog(args)
    with source.open() as repo:
        status = build_project_status(repo, project_uid=source.project_uid)
    if args.json:
        print(json.dumps(asdict(status)))
    else:
        print(format_project_status(status), end="")


@_catalog_errors
def cmd_project_coverage(args: argparse.Namespace) -> None:
    source = _catalog(args)
    if source.project_uid is None:
        raise ValueError("Project coverage requires a profile or --project-uid UID.")
    with source.open() as repo:
        coverage = build_project_coverage(repo, source.project_uid)
    if args.json:
        print(json.dumps(asdict(coverage)))
    else:
        print(format_project_coverage(coverage), end="")


@_catalog_errors
def cmd_list(args: argparse.Namespace) -> None:
    source = _catalog(args)
    with source.open() as repo:
        entities = repo.list_entities(project_uid=source.project_uid)
        if source.project_uid is None:
            print("Database listing (all entities)", file=sys.stderr)
        for entity in entities:
            print(
                f"{entity['uid']:48s} {entity['type']:14s} "
                f"{entity['status']:18s} {entity['scientific_status']:14s} {entity['name']}"
            )


@_catalog_errors
def cmd_report(args: argparse.Namespace) -> None:
    if args.allow_external_output and not args.output:
        raise ValueError("--allow-external-output requires --output PATH.")
    source = _catalog(args)
    with source.open() as repo:
        text = render_entity_report(repo, args.entity, project_uid=source.project_uid)
    if args.output:
        if _catalog(args) != source:
            raise ValueError("The selected project changed during report generation. Select it again.")
        output = report_destination(source, args.output, config_dir=args.config_dir,
                                    allow_external=args.allow_external_output)
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_text(text)
        if args.allow_external_output and source.project_uid:
            print(f"Exported report for {source.project_uid}: {output}")
        else:
            print(f"Wrote report: {output}")
    else:
        print(text, end="")


@_catalog_errors
def cmd_serve(args: argparse.Namespace) -> None:
    from dlite.gui.app import serve

    serve(args.db, host=args.host, port=args.port)


def cmd_register_project(args: argparse.Namespace) -> None:
    try:
        profile = locate_project_profile(args.profile, project_dir=args.project_dir)
        workspace = args.profile if args.profile.expanduser().is_dir() else None
        entry = register_project_profile(
            profile,
            config_dir=args.config_dir,
            workspace=args.workspace or workspace,
            set_default=args.set_default,
            note=args.note or "",
        )
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    if args.json:
        print(json.dumps(entry, indent=2, sort_keys=True))
        return
    print(f"Registered DLite project: {entry['uid']} ({entry['name']})")
    print(f"Project index: {user_index_path(args.config_dir)}")
    print(f"Profile: {entry['profile']}")
    print(f"Database: {entry['database']}")


def cmd_list_projects(args: argparse.Namespace) -> None:
    try:
        projects = list_registered_projects(config_dir=args.config_dir)
        if not args.include_private:
            projects = [p for p in projects if not private_registration(p)]
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    if args.json:
        print(json.dumps(projects, indent=2, sort_keys=True))
        return
    print(format_projects(projects), end="")


def cmd_resolve_project(args: argparse.Namespace) -> None:
    try:
        entry = resolve_registered_project(args.project, config_dir=args.config_dir, discovery=True)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
    if args.json or args.field == "all":
        print(json.dumps(entry, indent=2, sort_keys=True))
        return
    print(entry.get(args.field, ""))

def _validate_packet_or_exit(packet: Path) -> None:
    issues = validate_packet(packet)
    if issues:
        stream = sys.stderr if has_errors(issues) else sys.stdout
        print(format_issues(issues), end="", file=stream)
    if has_errors(issues):
        raise SystemExit(1)


class _ResponseCounter:
    """Forward stdout immediately, retaining only its UTF-8 byte count."""
    def __init__(self, output):
        self.output = output
        self.size = 0

    def write(self, text: str) -> int:
        written = self.output.write(text)
        self.size += len(text.encode("utf-8", errors="replace"))
        return written

    def flush(self) -> None:
        self.output.flush()


def _measure_response(operation: str, handler):
    """Record one successful CLI operation, regardless of the number of rows involved."""
    from dlite.core.agent_usage import record_read, usage_enabled

    @wraps(handler)
    def measured(args: argparse.Namespace) -> None:
        if (getattr(args, "dry_run", False)
                or (operation == "create-pool-packet" and not args.import_db)):
            return handler(args)
        config = getattr(args, "config_dir", None)
        try:
            enabled = usage_enabled(config)
        except (OSError, ValueError):
            print("WARNING: DLite could not read usage settings.", file=sys.stderr)
            enabled = False
        if not enabled:
            return handler(args)
        counter = _ResponseCounter(sys.stdout)
        started = perf_counter_ns()
        with redirect_stdout(counter):
            handler(args)
        try:
            record_read(config, operation, counter.size, (perf_counter_ns() - started) // 1000)
        except (OSError, ValueError):
            print("WARNING: DLite could not record usage for this operation.", file=sys.stderr)
    return measured


def build_parser() -> argparse.ArgumentParser:
    config_help = ("Override the DLite home. Defaults to $DLITE_HOME or ~/.dlite, "
                   "with support for $DATAMAK_HOME and existing ~/.datamak registries.")
    parser = argparse.ArgumentParser(description="DLite project registry")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Create or migrate a DLite SQLite database.")
    p_init.add_argument("db", type=Path)
    p_init.set_defaults(func=cmd_init)

    doctor = sub.add_parser("doctor", help="Check local setup and catalog evidence without writes or remote access.")
    doctor.add_argument("--project-uid", help="Check this exact project and its observation times.")
    doctor.add_argument("--entity", help="Limit the evidence check to this record in the selected project.")
    doctor.add_argument("--config-dir", type=Path, help=config_help)
    doctor.set_defaults(func=cmd_doctor)

    p_seed = sub.add_parser("seed-demo", help="Insert a generic demo dependency graph.")
    p_seed.add_argument("db", type=Path)
    p_seed.set_defaults(func=cmd_seed_demo)

    tracking = sub.add_parser("job-tracking", help="Check the signed-in HPC account and its job tracking preference.")
    tracking.add_argument("--machine", required=True, choices=tuple(SITES))
    tracking.add_argument("--enable-for", metavar="OWNER",
                          help="Install the recorder for this login and allow future app-managed updates.")
    tracking.add_argument("--config-dir", type=Path, help=config_help)
    tracking.set_defaults(func=cmd_job_tracking)

    prepare = sub.add_parser("prepare-job", help="Register a pool or standalone job locally and at its site without submitting.")
    prepare.add_argument("--project-uid", required=True)
    target = prepare.add_mutually_exclusive_group(required=True)
    target.add_argument("--pool-uid")
    target.add_argument("--run-uid")
    prepare.add_argument("--batch-script", metavar="NAME",
                         help="Stage ./submit.sh for this existing batch file in the job directory. Never submit.")
    prepare.add_argument("--config-dir", type=Path, help=config_help)
    prepare.add_argument("--dry-run", action="store_true", help="Preview the registered target without writes or SSH.")
    prepare.set_defaults(func=cmd_prepare_job)

    p_import = sub.add_parser("import-packet", help="Import a datamak_lite.json sidecar packet.")
    target = p_import.add_mutually_exclusive_group(required=True)
    target.add_argument("db", nargs="?", type=Path, help="Explicit database-wide import.")
    target.add_argument("--project-uid", help="Import only direct members of this registered project.")
    p_import.add_argument("--config-dir", type=Path, help=config_help)
    p_import.add_argument("--dry-run", action="store_true", help="Check the selected project and packet membership.")
    p_import.add_argument("packet", type=Path)
    p_import.set_defaults(func=cmd_import_packet)

    p_validate = sub.add_parser("validate-packet", help="Validate a datamak_lite.json sidecar packet.")
    p_validate.add_argument("packet", type=Path)
    p_validate.add_argument("--json", action="store_true", help="Print validation issues as JSON.")
    p_validate.set_defaults(func=cmd_validate_packet)

    p_sync = sub.add_parser("sync-packet", help="Copy a local or remote datamak_lite.json packet into the registry.")
    p_sync.add_argument("db", type=Path)
    p_sync.add_argument(
        "packet",
        help="Local packet path or scp-style remote path, for example user@host:/path/datamak_lite.json.",
    )
    p_sync.add_argument("--cache-dir", type=Path, help="Local packet cache directory. Defaults to DB_DIR/packets.")
    p_sync.add_argument("--report", action="store_true", help="Print the imported root entity report.")
    p_sync.add_argument("--dry-run", action="store_true", help="Show the local cache path without copying or importing.")
    p_sync.add_argument("--timeout", type=int, default=60, help="SCP timeout in seconds for remote packets.")
    p_sync.set_defaults(func=cmd_sync_packet)

    handoff = sub.add_parser("pool-handoff", help="Request a clean switch to waiting work in a live pool.")
    handoff.add_argument("pool_db", type=Path, help="Existing allocation-local pool database")
    handoff.add_argument("worker", type=int, help="Current worker number")
    handoff.add_argument("--case", help="Require this exact current case ID")
    handoff.add_argument("--job-id", help="Require this exact scheduler job ID")
    handoff.set_defaults(func=cmd_pool_handoff)

    p_pool = sub.add_parser(
        "create-pool-packet",
        help="Create datamak_lite.json for a generic pool.",
    )
    p_pool.add_argument("pool_root", type=Path)
    p_pool.add_argument("--uid", help="Stable uid for the pool entity. Defaults to a slug from the folder name.")
    p_pool.add_argument("--name", help="Human-readable pool name. Defaults to the folder name.")
    p_pool.add_argument("--project-uid", "--campaign-uid", help="Existing project UID. Supply --project-name to define a project.")
    p_pool.add_argument("--project-name", "--campaign-name", help="Project name to include if --project-uid is set.")
    p_pool.add_argument("--uses-dataset-uid", help="Existing input UID. Supply --dataset-path to define a dataset.")
    p_pool.add_argument("--dataset-name", help="Human-readable name for the input dataset entity.")
    p_pool.add_argument("--dataset-path", help="Path to the input dataset used by this pool.")
    p_pool.add_argument("--dataset-type", default="dataset", help="Entity type for the input dataset.")
    p_pool.add_argument("--relation-type", default="uses_input", help="Relation type from pool to input dataset.")
    p_pool.add_argument("--status", default="prepared", help="Operational status for the pool entity.")
    p_pool.add_argument("--scientific-status", default="candidate", help="Scientific status for the pool entity.")
    p_pool.add_argument("--note", help="Markdown note attached to the pool.")
    p_pool.add_argument("--author", default="", help="Optional note author.")
    p_pool.add_argument("--output", type=Path, help="New output path. Existing sidecars are reused only if identical.")
    p_pool.add_argument("--dry-run", action="store_true", help="Print packet JSON without writing it.")
    p_pool.add_argument("--import-db", type=Path, help="Import the packet into this SQLite DB after writing it.")
    p_pool.add_argument("--report", action="store_true", help="Print the imported root entity report.")
    p_pool.set_defaults(func=cmd_create_pool_packet)

    p_marker = sub.add_parser(
        "create-pool-marker",
        help="Create README.md and datamak_pool.json for a DLite pool.",
    )
    p_marker.add_argument("pool_root", type=Path)
    p_marker.add_argument("--pool-db", default="pool.db", help="Pool SQLite DB path relative to POOL_ROOT.")
    p_marker.add_argument(
        "--status-command",
        default="python3 pool_status.py",
        help="Command used to inspect pool status.",
    )
    p_marker.add_argument(
        "--interactive-launcher",
        default="./run_pool_interactive.sh",
        help="Command used to launch the pool interactively.",
    )
    p_marker.add_argument("--lite-sidecar", default="datamak_lite.json", help="Lite sidecar path.")
    p_marker.add_argument("--worker-model", default="sqlite_worker_pool", help="DLite worker model name.")
    p_marker.add_argument("--recovery-command", help="Recovery command for interrupted RUNNING rows.")
    p_marker.add_argument("--note", help="Optional note to include in README.md and datamak_pool.json.")
    p_marker.add_argument("--no-readme", action="store_true", help="Only write datamak_pool.json.")
    p_marker.add_argument("--overwrite", action="store_true", help="Overwrite existing marker and README files.")
    p_marker.set_defaults(func=cmd_create_pool_marker)

    p_registry = sub.add_parser(
        "import-project-registry", aliases=["import-campaign-registry"],
        help="Import a DLite project registry into DLite.",
    )
    p_registry.add_argument("db", type=Path)
    p_registry.add_argument("registry_db", type=Path)
    p_registry.add_argument("--project-uid", "--campaign-uid", default="campaign_default")
    p_registry.add_argument(
        "--project-name", "--campaign-name",
        default="Default project",
    )
    p_registry.add_argument("--report", action="store_true")
    p_registry.set_defaults(func=cmd_import_project_registry)

    p_inventory = sub.add_parser(
        "import-folder-inventory",
        help="Import a newline-delimited folder inventory as candidate Lite entities.",
    )
    p_inventory.add_argument("db", type=Path)
    p_inventory.add_argument("inventory_file", type=Path)
    p_inventory.add_argument("--project-uid", "--campaign-uid", default="campaign_default")
    p_inventory.add_argument("--discovery-source", default="folder_inventory")
    p_inventory.add_argument("--report", action="store_true")
    p_inventory.set_defaults(func=cmd_import_folder_inventory)

    p_figures = sub.add_parser(
        "import-figure-audits",
        help="Import legacy plotting audit JSON files as Lite figure entities.",
    )
    p_figures.add_argument("db", type=Path)
    p_figures.add_argument(
        "roots",
        nargs="+",
        type=Path,
        help="Figure audit JSON files or directories to scan recursively.",
    )
    p_figures.add_argument("--project-uid", "--campaign-uid", default="campaign_default")
    p_figures.add_argument(
        "--project-name", "--campaign-name",
        default="Default project",
    )
    p_figures.add_argument(
        "--no-source-entities",
        action="store_true",
        help="Do not auto-create analysis/source entities for unmatched input paths.",
    )
    p_figures.add_argument("--report", action="store_true")
    p_figures.set_defaults(func=cmd_import_figure_audits)

    p_refresh = sub.add_parser(
        "refresh-project", aliases=["refresh-campaign"],
        help="Refresh a project SQLite DB from a project profile JSON.",
    )
    p_refresh.add_argument("profile", type=Path, help="Project profile JSON or workspace directory.")
    p_refresh.add_argument(
        "--project-dir", help="Profile directory in the workspace. Defaults to looking in .DLite and .datamak_lite.",
    )
    p_refresh.add_argument("--dry-run", action="store_true", help="Count configured sources without importing.")
    p_refresh.add_argument("--config-dir", type=Path, help=config_help)
    p_refresh.add_argument("--no-register", action="store_true", help="Leave the user project index unchanged after refresh.")
    p_refresh.add_argument("--set-default", action="store_true", help="Make this the default project in the user registry.")
    p_refresh.set_defaults(func=cmd_refresh_project)

    p_register = sub.add_parser(
        "register-project", aliases=["register-campaign"],
        help="Register a project profile in the DLite project index.",
    )
    p_register.add_argument("profile", type=Path, help="Project profile JSON or workspace directory.")
    p_register.add_argument(
        "--project-dir", help="Profile directory in the workspace. Defaults to looking in .DLite and .datamak_lite.",
    )
    p_register.add_argument("--config-dir", type=Path, help=config_help)
    p_register.add_argument("--workspace", type=Path, help="Workspace root to store in the project index.")
    p_register.add_argument("--set-default", action="store_true", help="Make this the default project.")
    p_register.add_argument("--note", help="Optional note to store with the project entry.")
    p_register.add_argument("--json", action="store_true", help="Print the registered entry as JSON.")
    p_register.set_defaults(func=cmd_register_project)

    p_projects = sub.add_parser("list-projects", aliases=["list-campaigns"], help="List projects registered in the user-level DLite index.")
    p_projects.add_argument("--config-dir", type=Path, help=config_help)
    p_projects.add_argument("--json", action="store_true", help="Print JSON instead of a text table.")
    p_projects.add_argument("--include-private", action="store_true", help="Also list projects marked private.")
    p_projects.set_defaults(func=cmd_list_projects)

    p_resolve = sub.add_parser("resolve-project", aliases=["resolve-campaign"], help="Resolve a registered project by uid, name, profile stem, or default.")
    p_resolve.add_argument("project", nargs="?", help="Project uid, exact name, or profile stem. Defaults to the configured default project.")
    p_resolve.add_argument("--config-dir", type=Path, help=config_help)
    p_resolve.add_argument("--field", choices=["all", "uid", "name", "profile", "database", "workspace"], default="profile")
    p_resolve.add_argument("--json", action="store_true", help="Print the full project entry as JSON.")
    p_resolve.set_defaults(func=cmd_resolve_project)

    def catalog_arguments(command: argparse.ArgumentParser, *, profile_only: bool = False) -> None:
        choice = command.add_mutually_exclusive_group(required=True)
        choice.add_argument("db_or_profile", type=Path, nargs="?",
                            metavar="PROFILE" if profile_only else "db_or_profile",
                            help="Project profile JSON." if profile_only else "Project profile JSON or entire SQLite DB.")
        choice.add_argument("--project-uid", help="Select exactly one registered project by UID.")
        command.add_argument("--config-dir", type=Path, help=config_help)

    usage = sub.add_parser("agent-usage", help="Report local CLI reads, writes, response sizes and estimated tokens.")
    usage.add_argument("--config-dir", type=Path, help=config_help)
    toggle = usage.add_mutually_exclusive_group()
    toggle.add_argument("--enable", action="store_true", dest="enable", help="Record sizes and timings locally.")
    toggle.add_argument("--disable", action="store_false", dest="enable", help="Stop recording and keep prior counts.")
    usage.set_defaults(func=cmd_agent_usage, enable=None)

    directory = sub.add_parser("find-projects", help="Find non-private project names and UIDs, five per page.")
    directory.add_argument("query", nargs="?", default="", help="Match a substring of the name or UID.")

    recent = sub.add_parser("recent-runs", help="List recent simulations across non-private registered projects.",
                            description="Read recorded simulation activity across projects without contacting schedulers.")
    recent.add_argument("--project-uid", help="Restrict the search to one exact registered project UID.")
    recent.add_argument("--machine", help="Match the execution machine, e.g. aurora or laptop.")
    recent.add_argument("--code", help="Match the simulation code, e.g. AGIK or GX.")
    recent.add_argument("--group-by", choices=("pool",),
                        help="Rank pools by matching members, keep full pool counts and include standalone runs.")
    recent.add_argument("--order-by", choices=("activity_at", "observed_at", "updated_at"), default="activity_at",
                        help="Newest execution activity (default), status check or catalog edit first.")
    recent.add_argument("--limit", type=int, default=10, help="Rows per page (1–50, default 10).")

    summary = sub.add_parser("project-summary", help="Count cataloged simulations and stale activity as JSON.")
    runs = sub.add_parser("find-runs", help="Read up to ten simulations in UID order as JSON.")
    evidence = sub.add_parser("entity-evidence", help="Read one topic of catalog evidence as JSON.")
    for command in (summary, runs, evidence):
        catalog_arguments(command, profile_only=True)
        command.set_defaults(func=cmd_agent_read)
    for command in (directory, recent):
        command.add_argument("--config-dir", type=Path, help=config_help)
        command.set_defaults(func=cmd_agent_read)
    for command in (directory, recent, runs, evidence):
        command.add_argument("--cursor", type=int, default=0, help="Offset from the previous result's next_cursor.")
    for command in (recent, runs):
        command.add_argument("--state", help="Match the recorded operational status, ignoring case.")
    runs.add_argument("--pool-uid", help="Require direct membership in this selected project's pool.")
    evidence.add_argument("--entity", required=True, help="Exact entity UID in this project.")
    evidence.add_argument("--topic", choices=TOPICS, required=True)

    p_status = sub.add_parser(
        "project-status", aliases=["campaign-status"], help="Summarize one project or an entire database.",
    )
    catalog_arguments(p_status)
    p_status.add_argument("--json", action="store_true", help="Print structured status.")
    p_status.set_defaults(func=cmd_project_status)

    p_coverage = sub.add_parser("project-coverage", help="Count linked records outside a project by UID or profile.")
    catalog_arguments(p_coverage)
    p_coverage.add_argument("--json", action="store_true", help="Print structured membership counts.")
    p_coverage.set_defaults(func=cmd_project_coverage)

    p_list = sub.add_parser("list", help="List entities in one project or an entire database.")
    catalog_arguments(p_list)
    p_list.set_defaults(func=cmd_list)

    p_report = sub.add_parser("report", help="Render a Markdown report for one entity.")
    catalog_arguments(p_report)
    p_report.add_argument("--entity", default=FIGURE_UID, help="Entity uid to report.")
    p_report.add_argument("--output", type=Path, help="Write report to this file instead of stdout.")
    p_report.add_argument("--allow-external-output", action="store_true",
                          help="Allow this report to be exported outside the selected project workspace.")
    p_report.set_defaults(func=cmd_report)

    p_serve = sub.add_parser("serve", help="Start the read-only DLite web UI.")
    p_serve.add_argument("db", type=Path, help="SQLite DB or project profile JSON.")
    p_serve.add_argument("--host", default=DEFAULT_HOST)
    p_serve.add_argument("--port", type=int, default=DEFAULT_PORT)
    p_serve.set_defaults(func=cmd_serve)

    add_literature_commands(sub)
    # Compact reads already measure their encoded JSON. Wrap only the other
    # metered commands here, using the canonical label even for aliases.
    from dlite.core.agent_usage import FULL_READS, WRITES
    for name in FULL_READS | WRITES:
        command = sub.choices[name]
        command.set_defaults(func=_measure_response(name, command.get_default("func")))
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
