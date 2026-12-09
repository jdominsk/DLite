"""Resolve registered local runs to Perlmutter pools or simulation directories."""
from __future__ import annotations

import json
import posixpath
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from datamak_lite.core.repository import LiteRepository
from datamak_lite.core.project_metadata import normalize_project_fields

if __package__:
    from .status_sync_polaris import PBS_JOB_ID
    from .snapshot import (NO_REMOTE_DIRECTORY, POOL_TYPES, RUN_TYPES, ReadOnlyRepository,
                           entity_location, load_user_index, object_json, recorded_job_id,
                           recorded_simulation_kind, remote_location, run_state, utc_stamp)
else:  # Launched as a bundled helper beside snapshot.py.
    from status_sync_polaris import PBS_JOB_ID
    from snapshot import (NO_REMOTE_DIRECTORY, POOL_TYPES, RUN_TYPES, ReadOnlyRepository,
                          entity_location, load_user_index, object_json, recorded_job_id,
                          recorded_simulation_kind, remote_location, run_state, utc_stamp)


POOL_DATABASE_KINDS = ('pool_db', 'pool_database', 'sqlite_pool_db')
DATABASE_SUFFIXES = {'.db', '.sqlite', '.sqlite3'}
PBS_ENTITY_TYPES = RUN_TYPES | {'job'}
STATUS_SOURCES = ('database', 'folders', 'polaris')
MANIFEST_BYTE_LIMIT = 1024 * 1024


@dataclass(frozen=True)
class CaseSync:
    uid: str
    case_id: str | None
    run_dir: str | None
    status: str
    updated_at: str | None
    metadata_json: str | None = None
    logs: tuple[str, ...] = ()
    job_id: str | None = None
    kind: str | None = None
    started_at: str | None = None
    stdout_log: str | None = None
    stderr_log: str | None = None


@dataclass(frozen=True)
class PoolSync:
    path: str
    cases: tuple[CaseSync, ...]


@dataclass(frozen=True)
class StatusSyncPlan:
    project_uid: str
    database: Path
    pools: tuple[PoolSync, ...]
    skipped: int
    source: str = 'database'
    folders: tuple[CaseSync, ...] = ()
    pbs_jobs: tuple[CaseSync, ...] = ()


def registered_project(project_uid: str, config_dir: Path | None) -> tuple[dict[str, Any], Path]:
    entries = [entry for entry in load_user_index(config_dir)['projects']
               if isinstance(entry, dict) and entry.get('uid') == project_uid]
    if len(entries) != 1 or not project_uid:
        raise ValueError('Select a uniquely registered Datamak project.')
    entry = entries[0]
    configured_database = entry.get('database')
    if not isinstance(configured_database, str) or not configured_database:
        raise ValueError('The selected project has no registered local database.')
    database = Path(configured_database).expanduser()
    profile = entry.get("profile")
    if not database.is_absolute() and isinstance(profile, str) and profile:
        database = Path(profile).expanduser().parent / database
    database = database.resolve()
    if not database.is_file():
        raise ValueError('The selected project database is unavailable.')
    return entry, database


def resolve_plan(
    project_uid: str,
    config_dir: Path | None = None,
    *,
    repository: LiteRepository | None = None,
    source: str = 'database',
) -> StatusSyncPlan:
    """Use registered project membership and exact structured remote identities."""
    entry, database = registered_project(project_uid, config_dir)
    if source not in STATUS_SOURCES:
        raise ValueError('Unknown project status source.')
    if repository is not None:
        if repository.db_path.resolve() != database:
            raise ValueError('The selected project database changed since the sync was prepared.')
        return _read_plan(project_uid, database, entry, repository, source)
    with ReadOnlyRepository(database) as repo:
        return _read_plan(project_uid, database, entry, repo, source)


def _read_plan(project_uid: str, database: Path, entry: dict[str, Any], repo: LiteRepository,
               source: str) -> StatusSyncPlan:
    rows = {row['id']: row for row in repo.list_entities(project_uid=project_uid)}
    if not any(row['uid'] == project_uid and row['type'] == repo.project_entity_type for row in rows.values()):
        raise ValueError('The registered project is missing from its local database.')

    metadata = {entity_id: object_json(row['metadata_json']) for entity_id, row in rows.items()}
    if source == 'polaris':
        return _pbs_plan(project_uid, database, rows, metadata)
    pool_ids = {entity_id for entity_id, row in rows.items() if row['type'] in POOL_TYPES}
    pool_paths = _pool_paths(repo, rows, metadata, pool_ids)
    member_of = defaultdict(set)
    for relation in repo.conn.execute(
        """SELECT r.source_entity_id, r.target_entity_id FROM relation r
           JOIN entity target ON target.id = r.target_entity_id
           WHERE r.relation_type = 'member_of' AND target.type IN ('pool', 'simulation_pool')"""
    ):
        if relation['source_entity_id'] in rows:
            member_of[relation['source_entity_id']].add(relation['target_entity_id'])

    pools_by_uid = {rows[pool_id]['uid']: pool_id for pool_id in pool_ids}
    for entity_id, info in metadata.items():
        parent = info.get('parent_pool_uid')
        if isinstance(parent, str) and parent:
            member_of[entity_id].add(pools_by_uid.get(parent))

    if source == 'folders':
        return _folder_plan(project_uid, database, repo, rows, metadata, entry, pool_ids, pool_paths, member_of)
    candidates = defaultdict(list)
    skipped = 0
    for entity_id, row in rows.items():
        if row['type'] not in RUN_TYPES:
            continue
        info = metadata[entity_id]
        machine, run_dir = entity_location(row, info)
        memberships = member_of[entity_id]
        if machine is None and not memberships.intersection(pool_paths):
            continue
        if machine not in {None, 'perlmutter'}:
            continue
        if len(memberships) != 1:
            skipped += 1
            continue
        pool_id = next(iter(memberships))
        path = pool_paths.get(pool_id)
        if not path or not _is_gx(entry, info, metadata[pool_id]):
            skipped += 1
            continue

        source_db = info.get('source_pool_database')
        if source_db and remote_location(source_db, info) != ('perlmutter', path):
            skipped += 1
            continue
        raw_case_id = info.get('case_id')
        case_id = raw_case_id if isinstance(raw_case_id, str) and raw_case_id.strip() else None
        if row['status'].strip().lower() in NO_REMOTE_DIRECTORY:
            skipped += 1
            continue
        # Existing case records may store only the shared pool directory or an input file.
        pool_path = entity_location(rows[pool_id], metadata[pool_id])[1]
        if run_dir and (run_dir in {pool_path, posixpath.dirname(path)}
                        or run_dir.endswith(('.in', '.toml'))):
            run_dir = None
        if case_id is None and run_dir is None:
            skipped += 1
            continue
        candidates[path].append(CaseSync(row['uid'], case_id, run_dir, row['status'], row['updated_at'],
                                         row['metadata_json']))

    pools = []
    for path, cases in sorted(candidates.items()):
        case_ids = Counter(case.case_id for case in cases if case.case_id is not None)
        run_dirs = Counter(case.run_dir for case in cases if case.run_dir is not None)
        unique_cases = tuple(sorted(
            (case for case in cases if case_ids[case.case_id] <= 1 and run_dirs[case.run_dir] <= 1),
            key=lambda case: case.uid,
        ))
        skipped += len(cases) - len(unique_cases)
        if unique_cases:
            pools.append(PoolSync(path, unique_cases))
    return StatusSyncPlan(project_uid, database, tuple(pools), skipped)


def _pbs_plan(project_uid: str, database: Path, rows: dict[int, sqlite3.Row],
              metadata: dict[int, dict[str, Any]]) -> StatusSyncPlan:
    candidates = []
    identities = Counter()
    for entity_id, row in rows.items():
        if row['type'] not in PBS_ENTITY_TYPES:
            continue
        info = metadata[entity_id]
        machine, directory = entity_location(row, info)
        if machine != 'polaris':
            continue
        scheduler = info.get('scheduler')
        if not isinstance(scheduler, dict):
            scheduler = {}
        current_ids = {
            value for value in (scheduler.get('current_job_id'), info.get('pbs_job_id'),
                                scheduler.get('job_id'), info.get('job_id'))
            if isinstance(value, str) and PBS_JOB_ID.fullmatch(value)
        }
        job_id = next(iter(current_ids)) if len(current_ids) == 1 else None
        if job_id:
            identities[job_id] += 1
        if run_state(row['status']) in {'running', 'pending'}:
            candidates.append(CaseSync(row['uid'], None, directory, row['status'], row['updated_at'],
                                       row['metadata_json'], job_id=job_id))
    jobs = tuple(sorted((case for case in candidates if identities[case.job_id] == 1), key=lambda case: case.uid))
    return StatusSyncPlan(project_uid, database, (), len(candidates) - len(jobs), 'polaris', pbs_jobs=jobs)


def _folder_plan(project_uid: str, database: Path, repo: LiteRepository,
                 rows: dict[int, sqlite3.Row], metadata: dict[int, dict[str, Any]],
                 entry: dict[str, Any], pool_ids: set[int], pool_paths: dict[int, str],
                 member_of: dict[int, set[int | None]]) -> StatusSyncPlan:
    shared = {posixpath.dirname(path) for path in pool_paths.values()}
    for pool_id in pool_ids:
        machine, path = entity_location(rows[pool_id], metadata[pool_id])
        if machine == 'perlmutter' and path:
            shared.add(posixpath.dirname(path) if PurePosixPath(path).suffix in DATABASE_SUFFIXES else path)
    selected = {}
    directories = Counter()
    shared_cases = Counter()
    for entity_id, row in rows.items():
        if row['type'] not in RUN_TYPES:
            continue
        info = metadata[entity_id]
        machine, path = entity_location(row, info)
        if machine != 'perlmutter':
            continue
        # A shared GX directory needs a registered pool and an exact case identity.
        is_deck = bool(path and PurePosixPath(path).suffix in {'.in', '.toml'})
        directory = posixpath.dirname(path) if is_deck else path
        case_id = info.get('case_id')
        if directory in shared and isinstance(case_id, str):
            shared_cases[directory, case_id] += 1
        if directory:
            directories[directory] += 1
        if run_state(row['status']) in {'running', 'pending'}:
            selected[entity_id] = (directory, is_deck)

    cases = []
    manifests = {}
    for entity_id, (directory, is_deck) in selected.items():
        if not directory or directory == '/' or PurePosixPath(directory).suffix in DATABASE_SUFFIXES:
            continue
        row, info = rows[entity_id], metadata[entity_id]
        case_id, job_id = None, None
        stdout_log, stderr_log = None, None
        memberships = member_of[entity_id]
        pool_id = next(iter(memberships)) if len(memberships) == 1 else None
        if directory in shared:
            raw_id = info.get('case_id')
            pool_path = pool_paths.get(pool_id)
            if (not isinstance(raw_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', raw_id)
                    or shared_cases[directory, raw_id] != 1 or not pool_path
                    or posixpath.dirname(pool_path) != directory or not _is_gx(entry, info, metadata[pool_id])):
                continue
            if (source_db := info.get('source_pool_database')) and remote_location(source_db, info) != ('perlmutter', pool_path):
                continue
            case_id = raw_id
            log_prefix = posixpath.join(directory, 'pool_logs', case_id)
            logs = (log_prefix + '.worker.log', log_prefix + '.stderr')
        else:
            if directories[directory] != 1:
                continue
            if pool_id in pool_ids and pool_id not in manifests:
                manifests[pool_id] = _pool_manifest(repo, pool_id, rows, metadata, project_uid)
            manifest = manifests.get(pool_id)
            logs, stdout_log, stderr_log = _folder_logs(repo, entity_id, info, directory, manifest)
            if is_deck and not logs:
                continue
            job_id = recorded_job_id(info, row['status'])
        cases.append(CaseSync(
            row['uid'], case_id, directory, row['status'], row['updated_at'], row['metadata_json'],
            logs=logs, job_id=job_id, kind=recorded_simulation_kind(info),
            started_at=utc_stamp(info.get('started_at')), stdout_log=stdout_log, stderr_log=stderr_log,
        ))
    return StatusSyncPlan(project_uid, database, (), len(selected) - len(cases), 'folders',
                          tuple(sorted(cases, key=lambda case: case.uid)))


def _pool_manifest(
    repo: LiteRepository, pool_id: int, rows: dict[int, sqlite3.Row],
    metadata: dict[int, dict[str, Any]], project_uid: str,
) -> list[dict[str, Any]] | None:
    paths = [Path(artifact['path']) for artifact in repo.artifacts_for_entity(pool_id)
             if artifact['kind'] == 'pool_manifest' and isinstance(artifact['path'], str) and artifact['path']]
    if not paths:
        return None
    if len(paths) != 1 or not paths[0].is_absolute():
        return []
    try:
        if not paths[0].is_file():
            return [] if paths[0].exists() else None
        with paths[0].open('rb') as handle:
            raw = handle.read(MANIFEST_BYTE_LIMIT + 1)
        manifest = json.loads(raw) if len(raw) <= MANIFEST_BYTE_LIMIT else None
    except (OSError, ValueError, RecursionError):
        return []
    if not isinstance(manifest, dict) or not isinstance(manifest.get('cases'), list):
        return []
    manifest = normalize_project_fields(manifest)
    machine, root = entity_location(rows[pool_id], metadata[pool_id])
    if root and PurePosixPath(root).suffix in DATABASE_SUFFIXES:
        root = posixpath.dirname(root)
    if (machine != 'perlmutter' or not root
            or manifest.get('project_uid') != project_uid
            or manifest.get('pool_uid') != rows[pool_id]['uid']
            or remote_location(manifest.get('remote_root'), metadata[pool_id]) != (machine, root)):
        return []
    return [case for case in manifest['cases'] if isinstance(case, dict)]


def _folder_logs(
    repo: LiteRepository, entity_id: int, info: dict[str, Any], directory: str,
    manifest: list[dict[str, Any]] | None,
) -> tuple[tuple[str, ...], str | None, str | None]:
    kinds = {'stdout_log', 'stderr_log', 'run_log', 'driver_log'}
    candidates = [(kind, info.get(kind), info) for kind in kinds]
    candidates.extend((artifact['kind'], artifact['path'], object_json(artifact['metadata_json']))
                      for artifact in repo.artifacts_for_entity(entity_id) if artifact['kind'] in kinds)
    by_kind = defaultdict(set)
    for kind, value, metadata in candidates:
        if not isinstance(value, str) or not value or '..' in PurePosixPath(value).parts:
            continue
        machine, path = remote_location(value, {'machine': 'perlmutter', **metadata})
        if machine != 'perlmutter':
            continue
        if path is None and not value.startswith('/') and ':' not in value:
            parent, name = posixpath.split(value.removeprefix('./'))
            path = posixpath.join(directory, name if parent and directory.endswith('/' + parent) else value)
        if path and path.startswith(directory + '/'):
            by_kind[kind].add(path)

    if manifest is None:
        use_pair = True
    else:
        use_pair = False
        matching_cases = [case for case in manifest
                          if remote_location(case.get('run_dir'), info) == ('perlmutter', directory)]
        if len(matching_cases) == 1:
            case = matching_cases[0]
            case_id = info.get('case_id')
            input_path = info.get('input_path')
            recorded_input = remote_location(input_path, info)
            manifest_input = remote_location(case.get('input_path'), info)
            if ((not case_id or case.get('case_id') == case_id)
                    and (not input_path or (recorded_input[1] and recorded_input == manifest_input))):
                manifest_logs = {}
                for kind in ('stdout_log', 'stderr_log'):
                    machine, path = remote_location(case.get(kind), info)
                    if machine == 'perlmutter' and path and path.startswith(directory + '/'):
                        manifest_logs[kind] = path
                        by_kind[kind].add(path)
                use_pair = len(manifest_logs) == 2
    stdout = by_kind['stdout_log']
    stderr = by_kind['stderr_log']
    logs = tuple(sorted(set().union(*by_kind.values())))
    if use_pair and len(stdout) == len(stderr) == 1 and stdout != stderr:
        return logs, next(iter(stdout)), next(iter(stderr))
    return logs, None, None


def _pool_paths(
    repo: LiteRepository,
    rows: dict[int, sqlite3.Row],
    metadata: dict[int, dict[str, Any]],
    pool_ids: set[int],
) -> dict[int, str]:
    observed = defaultdict(set)
    for pool_id in pool_ids:
        info = metadata[pool_id]
        machine, path = entity_location(rows[pool_id], info)
        if machine != 'perlmutter' or not path:
            continue
        root = path
        if PurePosixPath(path).suffix in DATABASE_SUFFIXES:
            observed[pool_id].add(path)
            root = posixpath.dirname(path)
        status_source = info.get('status_source')
        source_db = None
        if isinstance(status_source, str):
            candidate, _, table = status_source.rpartition('::')
            if table in {'runs', 'cases'}:
                source_db = candidate
        for value in (info.get('pool_database'), source_db):
            if not isinstance(value, str) or not value:
                continue
            source_machine, source_path = remote_location(value, info)
            if not source_path and ':' not in value and PurePosixPath(value).name == value:
                source_path = posixpath.join(root, value)
            if (source_machine in {None, 'perlmutter'} and source_path
                    and posixpath.dirname(source_path) == root and PurePosixPath(source_path).suffix in DATABASE_SUFFIXES):
                observed[pool_id].add(source_path)
    for artifact in repo.conn.execute(
        'SELECT * FROM artifact WHERE kind IN (?, ?, ?)', POOL_DATABASE_KINDS
    ):
        pool_id = artifact['entity_id']
        if pool_id not in pool_ids:
            continue
        pool_machine, pool_path = entity_location(rows[pool_id], metadata[pool_id])
        if pool_machine not in {None, 'perlmutter'}:
            continue
        raw_path = artifact['path']
        if not isinstance(raw_path, str) or not raw_path:
            continue
        machine, path = remote_location(raw_path, object_json(artifact['metadata_json']))
        if (machine in {None, 'perlmutter'} and path is None and pool_machine == 'perlmutter' and pool_path
                and posixpath.splitext(pool_path)[1] not in DATABASE_SUFFIXES
                and not raw_path.startswith('/') and ':' not in raw_path and '..' not in raw_path.split('/')):
            machine, path = 'perlmutter', posixpath.normpath(posixpath.join(pool_path, raw_path))
        if machine == 'perlmutter' and path and posixpath.splitext(path)[1] in DATABASE_SUFFIXES:
            observed[pool_id].add(path)
    return {pool_id: next(iter(paths)) for pool_id, paths in observed.items() if len(paths) == 1}


def _is_gx(entry: dict[str, Any], case_info: dict[str, Any], pool_info: dict[str, Any]) -> bool:
    codes = [info.get('code') for info in (case_info, pool_info) if info.get('code')]
    if codes:
        return all(isinstance(code, str) and re.match(r'^gx(?:-r)?(?:\s|$)', code, re.IGNORECASE) for code in codes)
    project_type = entry.get('project_type')
    return isinstance(project_type, str) and project_type.lower().startswith('gx_')
