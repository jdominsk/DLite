"""Resolve registered local runs to remote pools or simulation directories."""
from __future__ import annotations

import json
import posixpath
import re
import sqlite3
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import Any

from dlite.core.hpc_sites import SITES, STATUS_MACHINES, login_host, site_id
from dlite.core.user_config import read_profile_identity
from dlite.core.repository import LiteRepository
from dlite.core.project_metadata import STATUS_SYNC_OBSERVATION, normalize_project_fields
from dlite.core.run_evidence import current_job_id, run_presentation

if __package__:
    from .status_sync_polaris import PBS_JOB_ID
    from .snapshot import (NO_REMOTE_DIRECTORY, POOL_TYPES, RUN_TYPES, ReadOnlyRepository,
                           entity_location, load_user_index, object_json,
                           recorded_simulation_kind, remote_location, run_state, utc_stamp)
else:  # Launched as a bundled helper beside snapshot.py.
    from status_sync_polaris import PBS_JOB_ID
    from snapshot import (NO_REMOTE_DIRECTORY, POOL_TYPES, RUN_TYPES, ReadOnlyRepository,
                          entity_location, load_user_index, object_json,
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
    input_path: str | None = None
    standalone: bool = False


@dataclass(frozen=True)
class PoolSync:
    path: str
    cases: tuple[CaseSync, ...]
    # Only infer a conventional DB location if a matching marker confirms it.
    marker_uid: str | None = None
    required_count: int = 0
    pool_uid: str | None = None


@dataclass(frozen=True)
class StatusSyncPlan:
    project_uid: str
    database: Path
    pools: tuple[PoolSync, ...]
    skipped: int
    source: str = 'database'
    folders: tuple[CaseSync, ...] = ()
    pbs_jobs: tuple[CaseSync, ...] = ()
    run_uid: str | None = None
    run_uids: frozenset[str] | None = None
    machine: str = STATUS_MACHINES['database']
    host: str | None = None
    pbs: bool = False
    reserved_jobs: frozenset[str] = frozenset()
    recover: bool = False

    def parts(self) -> tuple[StatusSyncPlan, ...]:
        """Keep each source's evidence and verification rules separate."""
        if self.source != 'selection':
            return (self,)
        parts = []
        if self.pools:
            parts.append(replace(self, source='database', folders=(), pbs_jobs=(), skipped=0))
        if self.pbs_jobs:
            source = 'polaris' if self.machine == 'polaris' else 'pbs'
            parts.append(replace(self, source=source, pools=(), folders=(), skipped=0))
        if self.folders:
            parts.append(replace(self, source='folders', pools=(), pbs_jobs=(), skipped=0))
        return tuple(parts)


def poll_eligible(case: CaseSync, source: str) -> bool:
    state, decision = run_presentation(case.status, object_json(case.metadata_json))
    status = case.status.strip().casefold()
    return not decision and (
        state in {"running", "pending"} or status == "prepared"
        or (source == "database" and status == "interrupted")
    )


def registered_project(project_uid: str, config_dir: Path | None) -> tuple[dict[str, Any], Path]:
    entries = [entry for entry in load_user_index(config_dir)['projects']
               if isinstance(entry, dict) and entry.get('uid') == project_uid]
    if len(entries) != 1 or not project_uid:
        raise ValueError('Select a uniquely registered DLite project.')
    entry = entries[0]
    configured_database = entry.get('database')
    if not isinstance(configured_database, str) or not configured_database:
        raise ValueError('The selected project has no registered local database.')
    database = Path(configured_database).expanduser()
    profile = entry.get("profile")
    if not database.is_absolute() and isinstance(profile, str) and profile:
        database = Path(profile).expanduser().parent / database
    database = database.resolve()
    if profile:
        # Match the dashboard's registration check, including legacy relative database paths.
        if not isinstance(profile, str):
            raise ValueError('The selected project profile is invalid.')
        identity, catalog = read_profile_identity(Path(profile))
        if identity['project_uid'] != project_uid or catalog != database:
            raise ValueError('The selected project registration changed. Reload the catalog.')
    if not database.is_file():
        raise ValueError('The selected project database is unavailable.')
    return entry, database


def resolve_plan(
    project_uid: str,
    config_dir: Path | None = None,
    *,
    repository: LiteRepository | None = None,
    source: str = 'database',
    run_uid: str | None = None,
    run_uids: frozenset[str] | None = None,
    machine: str | None = None,
) -> StatusSyncPlan:
    """A manual selection can only narrow the site's registered project records."""
    _, database = registered_project(project_uid, config_dir)
    if run_uid is not None:
        run_uids = frozenset([run_uid])
    machine = site_id(machine) or machine
    if run_uids is not None:
        if not run_uids:
            raise ValueError('Select one or more simulations.')
        source = 'selection'
    elif source not in STATUS_SOURCES or machine is not None:
        raise ValueError('Unknown project status source.')
    if repository is not None:
        if repository.db_path.resolve() != database:
            raise ValueError('The selected project database changed since the sync was prepared.')
        plan = _read_plan(project_uid, database, repository, source, run_uids, machine)
    else:
        with ReadOnlyRepository(database) as repo:
            plan = _read_plan(project_uid, database, repo, source, run_uids, machine)
    if run_uid is not None and plan.parts():
        part, = plan.parts()
        return replace(part, run_uid=run_uid)
    return plan


def site_project_plan(project_uid: str, machine: str, config_dir: Path | None = None) -> StatusSyncPlan:
    """Plan a supported site's hourly check with the same identities as a manual selection."""
    if machine not in SITES:
        raise ValueError('Choose a supported site for a project check.')
    _, database = registered_project(project_uid, config_dir)
    with ReadOnlyRepository(database) as repo:
        return _read_plan(project_uid, database, repo, 'selection', None, machine)


def _uses_pbs(info: dict[str, Any]) -> bool:
    scheduler = info.get('scheduler')
    name = scheduler.get('type') if isinstance(scheduler, dict) else scheduler
    job_id = current_job_id(info, '') or ''
    return (str(name).lower() in {'pbs', 'openpbs', 'pbspro'} or bool(info.get('pbs_job_id'))
            or bool(PBS_JOB_ID.fullmatch(job_id) and not job_id.split('.', 1)[1].isdigit()))


def _marker_candidate(root: str, case_id: str | None, directory: str | None, deck: Any,
                      *, selection: bool, pbs: bool) -> bool:
    """Use the standard case layout or an exact PBS input beneath the registered root."""
    if not case_id or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', case_id):
        return False
    if directory == posixpath.join(root, 'cases', case_id):
        if deck == f'cases/{case_id}/input.toml' or (selection and not deck):
            return True
    if (not pbs or not directory or not directory.startswith(root + '/') or not isinstance(deck, str)
            or not deck or '\x00' in deck or ':' in deck or '..' in PurePosixPath(deck).parts):
        return False
    return posixpath.dirname(posixpath.normpath(posixpath.join(root, deck))) == directory


def _execution_pools(
    repo: LiteRepository, rows: dict[int, sqlite3.Row], metadata: dict[int, dict[str, Any]], pool_ids: set[int],
) -> tuple[dict[int, int], set[int]]:
    """Resolve current pools and keep unresolved workers out of standalone checks."""
    member_of = defaultdict(set)
    for relation in repo.conn.execute(
        """SELECT r.source_entity_id, r.target_entity_id FROM relation r
           JOIN entity target ON target.id = r.target_entity_id
           WHERE r.relation_type = 'member_of' AND target.type IN ('pool', 'simulation_pool')"""
    ):
        if relation['source_entity_id'] in rows:
            member_of[relation['source_entity_id']].add(relation['target_entity_id'])

    pools_by_uid = {rows[pool_id]['uid']: pool_id for pool_id in pool_ids}
    resolved = {}
    unresolved = set()
    for entity_id, info in metadata.items():
        uid = info.get('pool_uid')
        if uid is not None:
            # An unknown current UID invalidates even an otherwise unique link.
            if not isinstance(uid, str) or uid not in pools_by_uid:
                unresolved.add(entity_id)
                continue
            member_of[entity_id].add(pools_by_uid[uid])
        candidates = member_of.get(entity_id)
        if candidates and len(candidates) == 1 and candidates <= pool_ids:
            resolved[entity_id] = next(iter(candidates))
        elif candidates or info.get('parent_pool_uid'):
            # A restart donor alone cannot establish where the case runs.
            unresolved.add(entity_id)
    return resolved, unresolved


def _read_plan(project_uid: str, database: Path, repo: LiteRepository, source: str,
               run_uids: frozenset[str] | None, machine: str | None) -> StatusSyncPlan:
    rows = {row['id']: row for row in repo.list_entities(project_uid=project_uid)}
    if not any(row['uid'] == project_uid and row['type'] == repo.project_entity_type for row in rows.values()):
        raise ValueError('The registered project is missing from its local database.')

    metadata = {entity_id: object_json(row['metadata_json']) for entity_id, row in rows.items()}
    pool_ids = {entity_id for entity_id, row in rows.items() if row['type'] in POOL_TYPES}
    execution_pool, unresolved = _execution_pools(repo, rows, metadata, pool_ids)

    target = STATUS_MACHINES.get(source, STATUS_MACHINES['database'])
    host = None
    pbs = False

    def destination(indices):
        # A case can inherit its own pool's SSH account, never another run's.
        endpoints = {login_host(rows[i], metadata[i], target) for i in indices} - {None}
        if len(endpoints) > 1:
            raise ValueError('The simulation and its pool have conflicting SSH destinations.')
        return next(iter(endpoints), None)

    def site_pool(i):
        pool = execution_pool.get(i)
        if pool is not None and entity_location(rows[pool], metadata[pool], catalog=True)[0] == target:
            return pool
        return None

    def common_host(indices):
        hosts = set()
        for i in indices:
            pool = site_pool(i)
            hosts.add(destination((i, pool) if pool is not None else (i,)))
        if len(hosts) > 1:
            raise ValueError('The selected simulations have conflicting SSH destinations.')
        return next(iter(hosts), None)

    def project_route(plan):
        # The individual project buttons have no explicit list of selected UIDs.
        uids = {c.uid for pool in plan.pools for c in pool.cases}
        uids.update(c.uid for c in plan.pbs_jobs or plan.folders)
        return replace(plan, host=common_host(i for i, row in rows.items() if row['uid'] in uids))

    if source == 'polaris':
        return project_route(_pbs_plan(project_uid, database, rows, metadata, unresolved, target, None))
    if source == 'selection':
        # Only inherit an execution site from one uniquely linked pool.
        for i, parent in execution_pool.items():
            if entity_location(rows[i], metadata[i], catalog=True)[0]:
                continue
            site, _ = entity_location(rows[parent], metadata[parent], catalog=True)
            if site:
                metadata[i] = {**metadata[i], 'machine': site}
        # A project check also includes standalone PBS job records. Apply
        # resolves this same frozen set under the catalog write lock.
        types = PBS_ENTITY_TYPES if SITES.get(machine) == 'pbs' else RUN_TYPES
        if run_uids is None:
            run_uids = frozenset(
                row['uid'] for i, row in rows.items()
                if row['type'] in types and entity_location(row, metadata[i], catalog=True)[0] == machine
                and (_needs_check(row, None) or (i in execution_pool and row['status'].strip().lower() == 'interrupted'))
            )
            if not run_uids:
                return StatusSyncPlan(project_uid, database, (), 0, 'selection',
                                      machine=machine, pbs=SITES[machine] == 'pbs')
        selected = {i for i, row in rows.items() if row['type'] in types and row['uid'] in run_uids}
        if len(selected) != len(run_uids):
            raise ValueError('A simulation is missing from the selected project. Reload the catalog.')
        sites = {entity_location(rows[i], metadata[i], catalog=True)[0] for i in selected}
        if len(sites) != 1 or None in sites or (machine is not None and machine not in sites):
            raise ValueError('The selected execution site is missing or changed. Reload the catalog.')
        target, = sites
        routable = selected - unresolved
        scope = routable | {pool for i in routable if (pool := site_pool(i)) is not None}
        host = common_host(routable)
        pbs = SITES[target] == 'pbs' if target in SITES else any(_uses_pbs(metadata[i]) for i in scope)

    pool_paths, undeclared = _pool_paths(repo, rows, metadata, pool_ids, target)
    if source == 'folders':
        return project_route(_folder_plan(project_uid, database, repo, rows, metadata, pool_ids, pool_paths,
                                          execution_pool, unresolved, target))
    candidates = defaultdict(list)
    markers = defaultdict(set)
    same_destination = set()
    skipped = 0
    for entity_id, row in rows.items():
        if row['type'] not in RUN_TYPES:
            continue
        info = metadata[entity_id]
        machine, run_dir = entity_location(row, info, catalog=True)
        pool_id = execution_pool.get(entity_id)
        if machine is None and pool_id not in pool_paths:
            continue
        if machine not in {None, target}:
            continue
        if pool_id is None:
            skipped += 1
            continue
        raw_case_id = info.get('case_id')
        case_id = raw_case_id if isinstance(raw_case_id, str) and raw_case_id.strip() else None
        pool_machine, pool_path = entity_location(rows[pool_id], metadata[pool_id], catalog=True)
        if pool_machine not in {None, target}:
            continue
        path = pool_paths.get(pool_id)
        marker_uid = None
        if (pool_id in undeclared and pool_machine == target and pool_path and pool_path != '/'
                and _marker_candidate(pool_path, case_id, run_dir, info.get('input_path'),
                                      selection=run_uids is not None, pbs=pbs)):
            # Older Datamak packets declare the DB only in datamak_pool.json.
            path = posixpath.join(pool_path, 'pool.db')
            marker_uid = rows[pool_id]['uid']
        if not path or not _matches_pool_db(info, path, target):
            skipped += 1
            continue
        if row['status'].strip().lower() in NO_REMOTE_DIRECTORY:
            skipped += 1
            continue
        # Existing case records may store only the shared pool directory or an input file.
        input_path = info.get('input_path')
        if not isinstance(input_path, str) or not input_path:
            input_path = run_dir if run_dir and run_dir.endswith(('.in', '.toml')) else None
        if run_dir and (run_dir in {pool_path, posixpath.dirname(path)}
                        or run_dir.endswith(('.in', '.toml'))):
            run_dir = None
        if case_id is None and run_dir is None:
            skipped += 1
            continue
        if run_uids is not None and row['uid'] not in run_uids:
            # Keep conflicting destinations in the identity checks below.
            try:
                if destination((entity_id, pool_id)) == host:
                    same_destination.add(row['uid'])
            except ValueError:
                pass
        markers[path].add((marker_uid, rows[pool_id]['uid']))
        candidates[path].append(CaseSync(row['uid'], case_id, run_dir, row['status'], row['updated_at'],
                                         row['metadata_json'], input_path=input_path))

    pools = []
    pooled = set()
    for path, cases in sorted(candidates.items()):
        if run_uids is not None:
            requested = {case.uid for case in cases if case.uid in run_uids}
            if not requested:
                continue
            # An ambiguous pool case must not silently become a standalone check.
            pooled.update(requested)
        if len(markers[path]) != 1:
            skipped += len(cases)
            continue
        marker_uid, pool_uid = next(iter(markers[path]))
        case_ids = Counter(case.case_id for case in cases if case.case_id is not None)
        run_dirs = Counter(case.run_dir for case in cases if case.run_dir is not None)
        unique_cases = tuple(sorted(
            (case for case in cases if case_ids[case.case_id] <= 1 and run_dirs[case.run_dir] <= 1),
            key=lambda case: case.uid,
        ))
        skipped += len(cases) - len(unique_cases)
        if run_uids is not None:
            # A selection chooses databases. Keep selected cases first for
            # accounting, then include all other uniquely linked members.
            required = tuple(case for case in unique_cases if case.uid in run_uids)
            if not required:
                continue
            members = tuple(case for case in unique_cases if case.uid in same_destination)
            pools.append(PoolSync(path, required + members, marker_uid, len(required), pool_uid))
        elif unique_cases:
            pools.append(PoolSync(path, unique_cases, marker_uid, pool_uid=pool_uid))
    if run_uids is None:
        return project_route(StatusSyncPlan(project_uid, database, tuple(pools), skipped))

    remaining = frozenset(rows[i]['uid'] for i in selected if rows[i]['uid'] not in pooled
                          and rows[i]['status'].strip().casefold() not in NO_REMOTE_DIRECTORY)
    jobs, folders = (), ()
    reserved = frozenset()
    if remaining and pbs:
        direct = _pbs_plan(project_uid, database, rows, metadata, unresolved, target, remaining)
        jobs, reserved = direct.pbs_jobs, direct.reserved_jobs
        remaining = remaining.difference(case.uid for case in jobs)
    if remaining:
        directory_plan = _folder_plan(project_uid, database, repo, rows, metadata, pool_ids, pool_paths,
                                      execution_pool, unresolved, target, remaining)
        # A registered standalone directory may have a new submission but no log yet.
        folders = tuple(case for case in directory_plan.folders if case.logs or (
            not pbs and case.job_id and re.fullmatch(r'[0-9]+(?:_[0-9]+)?', case.job_id))
            or (case.standalone and target in SITES))
    matched = sum(pool.required_count for pool in pools) + len(jobs) + len(folders)
    return StatusSyncPlan(project_uid, database, tuple(pools), len(run_uids) - matched, 'selection',
                          folders, jobs, run_uids=run_uids, machine=target, host=host, pbs=pbs, reserved_jobs=reserved)


def _needs_check(row: sqlite3.Row, run_uids: frozenset[str] | None) -> bool:
    if run_uids is not None:
        return row['uid'] in run_uids
    status = row['status']
    return status.strip().casefold() == 'prepared' or run_state(status) in {'running', 'pending'}


def _recorded_pbs_ids(info: dict[str, Any]) -> set[str]:
    scheduler = info.get('scheduler')
    if not isinstance(scheduler, dict):
        scheduler = {}
    return {
        value for value in (scheduler.get('current_job_id'), info.get('pbs_job_id'),
                            scheduler.get('job_id'), info.get('job_id'), info.get('scheduler_job_id'))
        if isinstance(value, str) and PBS_JOB_ID.fullmatch(value)
    }


def _current_pbs_ids(info: dict[str, Any], status: str, directory: str | None, machine: str) -> set[str]:
    # A unique standalone working-directory observation becomes an
    # exact-ID follow-up. Never promote a shared pool ID to this route.
    current = _recorded_pbs_ids(info)
    previous = info.get(STATUS_SYNC_OBSERVATION)
    if (isinstance(previous, dict) and previous.get('local_status') == status
            and previous.get('run_dir') == directory and not previous.get('pool_path')
            and previous.get('machine', machine) == machine
            and (previous.get('source') in {'polaris', 'pbs'} or
                 (previous.get('source') == 'folders' and (
                     previous.get('evidence_kind') in {'pbs_workdir', 'pbs_output_paths'} or
                     (previous.get('submission_uid') and SITES.get(machine) == 'pbs'))))):
        current.update(_recorded_pbs_ids(previous))
    return current


def _pbs_plan(project_uid: str, database: Path, rows: dict[int, sqlite3.Row],
              metadata: dict[int, dict[str, Any]], unresolved: set[int], target: str,
              run_uids: frozenset[str] | None) -> StatusSyncPlan:
    candidates = []
    identities = Counter()
    for entity_id, row in rows.items():
        if row['type'] not in PBS_ENTITY_TYPES:
            continue
        info = metadata[entity_id]
        machine, directory = entity_location(row, info, catalog=True)
        if machine != target:
            continue
        current_ids = _current_pbs_ids(info, row['status'], directory, target)
        job_id = next(iter(current_ids)) if len(current_ids) == 1 and entity_id not in unresolved else None
        identities.update(current_ids)
        if _needs_check(row, run_uids):
            candidates.append(CaseSync(row['uid'], None, directory, row['status'], row['updated_at'],
                                       row['metadata_json'], job_id=job_id))
    jobs = tuple(sorted((case for case in candidates if identities[case.job_id] == 1), key=lambda case: case.uid))
    return StatusSyncPlan(project_uid, database, (), len(candidates) - len(jobs), 'polaris',
                          pbs_jobs=jobs, machine=target, pbs=True, reserved_jobs=frozenset(identities))


def _folder_plan(project_uid: str, database: Path, repo: LiteRepository,
                 rows: dict[int, sqlite3.Row], metadata: dict[int, dict[str, Any]],
                 pool_ids: set[int], pool_paths: dict[int, str],
                 execution_pool: dict[int, int], unresolved: set[int], target: str,
                 run_uids: frozenset[str] | None = None) -> StatusSyncPlan:
    shared = {posixpath.dirname(path) for path in pool_paths.values()}
    for pool_id in pool_ids:
        machine, path = entity_location(rows[pool_id], metadata[pool_id], catalog=True)
        if machine == target and path:
            shared.add(posixpath.dirname(path) if PurePosixPath(path).suffix in DATABASE_SUFFIXES else path)
    selected = {}
    directories = Counter()
    shared_cases = Counter()
    for entity_id, row in rows.items():
        if row['type'] not in RUN_TYPES:
            continue
        info = metadata[entity_id]
        machine, path = entity_location(row, info, catalog=True)
        if machine != target:
            continue
        # A shared directory needs a registered pool and an exact case identity.
        is_deck = bool(path and PurePosixPath(path).suffix in {'.in', '.toml'})
        directory = posixpath.dirname(path) if is_deck else path
        case_id = info.get('case_id')
        if directory in shared and isinstance(case_id, str):
            shared_cases[directory, case_id] += 1
        if directory:
            directories[directory] += 1
        if _needs_check(row, run_uids):
            selected[entity_id] = (directory, is_deck)

    cases = []
    manifests = {}
    for entity_id, (directory, is_deck) in selected.items():
        if (entity_id in unresolved or not directory or directory == '/'
                or PurePosixPath(directory).suffix in DATABASE_SUFFIXES):
            continue
        row, info = rows[entity_id], metadata[entity_id]
        case_id, job_id = None, None
        stdout_log, stderr_log = None, None
        pool_id = execution_pool.get(entity_id)
        if directory in shared:
            raw_id = info.get('case_id')
            pool_path = pool_paths.get(pool_id)
            if (not isinstance(raw_id, str) or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', raw_id)
                    or shared_cases[directory, raw_id] != 1 or not pool_path
                    or posixpath.dirname(pool_path) != directory or not _matches_pool_db(info, pool_path, target)):
                continue
            case_id = raw_id
            log_prefix = posixpath.join(directory, 'pool_logs', case_id)
            logs = (log_prefix + '.worker.log', log_prefix + '.stderr')
        else:
            if directories[directory] != 1:
                continue
            if pool_id in pool_ids and pool_id not in manifests:
                manifests[pool_id] = _pool_manifest(repo, pool_id, rows, metadata, project_uid, target)
            manifest = manifests.get(pool_id)
            logs, stdout_log, stderr_log = _folder_logs(repo, entity_id, info, directory, manifest, target)
            if is_deck and not logs:
                continue
            job_id = current_job_id(info, row['status'])
        cases.append(CaseSync(
            row['uid'], case_id, directory, row['status'], row['updated_at'], row['metadata_json'],
            logs=logs, job_id=job_id, kind=recorded_simulation_kind(info),
            started_at=utc_stamp(info.get('started_at')), stdout_log=stdout_log, stderr_log=stderr_log,
            # An exact PBS ID would have taken the job route. A remaining
            # ID is ambiguous and must not authorize directory discovery.
            standalone=pool_id is None and not is_deck and (
                target == 'perlmutter' or not _current_pbs_ids(info, row['status'], directory, target)),
        ))
    return StatusSyncPlan(project_uid, database, (), len(selected) - len(cases), 'folders',
                          tuple(sorted(cases, key=lambda case: case.uid)), machine=target)


def _pool_manifest(
    repo: LiteRepository, pool_id: int, rows: dict[int, sqlite3.Row],
    metadata: dict[int, dict[str, Any]], project_uid: str, target: str,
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
    machine, root = entity_location(rows[pool_id], metadata[pool_id], catalog=True)
    if root and PurePosixPath(root).suffix in DATABASE_SUFFIXES:
        root = posixpath.dirname(root)
    if (machine != target or not root
            or manifest.get('project_uid') != project_uid
            or manifest.get('pool_uid') != rows[pool_id]['uid']
            or remote_location(manifest.get('remote_root'), metadata[pool_id], catalog=True) != (machine, root)):
        return []
    return [case for case in manifest['cases'] if isinstance(case, dict)]


def _folder_logs(
    repo: LiteRepository, entity_id: int, info: dict[str, Any], directory: str,
    manifest: list[dict[str, Any]] | None, target: str,
) -> tuple[tuple[str, ...], str | None, str | None]:
    kinds = {'stdout_log', 'stderr_log', 'run_log', 'driver_log'}
    candidates = [(kind, info.get(kind), info) for kind in kinds]
    candidates.extend((artifact['kind'], artifact['path'], object_json(artifact['metadata_json']))
                      for artifact in repo.artifacts_for_entity(entity_id) if artifact['kind'] in kinds)
    by_kind = defaultdict(set)
    for kind, value, metadata in candidates:
        if not isinstance(value, str) or not value or '..' in PurePosixPath(value).parts:
            continue
        machine, path = remote_location(value, {'machine': target, **metadata}, catalog=True)
        if machine != target:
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
                          if remote_location(case.get('run_dir'), info, catalog=True) == (target, directory)]
        if len(matching_cases) == 1:
            case = matching_cases[0]
            case_id = info.get('case_id')
            input_path = info.get('input_path')
            recorded_input = remote_location(input_path, info, catalog=True)
            manifest_input = remote_location(case.get('input_path'), info, catalog=True)
            if ((not case_id or case.get('case_id') == case_id)
                    and (not input_path or (recorded_input[1] and recorded_input == manifest_input))):
                manifest_logs = {}
                for kind in ('stdout_log', 'stderr_log'):
                    machine, path = remote_location(case.get(kind), info, catalog=True)
                    if machine == target and path and path.startswith(directory + '/'):
                        manifest_logs[kind] = path
                        by_kind[kind].add(path)
                use_pair = len(manifest_logs) == 2
    stdout = by_kind['stdout_log']
    stderr = by_kind['stderr_log']
    logs = tuple(sorted(set().union(*by_kind.values())))
    if use_pair and len(stdout) == len(stderr) == 1 and stdout != stderr:
        return logs, next(iter(stdout)), next(iter(stderr))
    return logs, None, None


def _matches_pool_db(info: dict[str, Any], path: str, target: str) -> bool:
    """Reject a case explicitly pointing to a different pool database."""
    for key in ('source_pool_database', 'pool_database', 'pool_db'):
        value = info.get(key)
        if not value or value == posixpath.basename(path):
            continue
        if remote_location(value, info, catalog=True) != (target, path):
            return False
    return True


def _pool_paths(
    repo: LiteRepository,
    rows: dict[int, sqlite3.Row],
    metadata: dict[int, dict[str, Any]],
    pool_ids: set[int],
    target: str,
) -> tuple[dict[int, str], set[int]]:
    """Distinguish missing declarations from ambiguous or invalid ones."""
    observed = defaultdict(set)
    roots = {}
    for pool_id in pool_ids:
        info = metadata[pool_id]
        machine, path = entity_location(rows[pool_id], info, catalog=True)
        if machine != target or not path:
            continue
        root = path
        if PurePosixPath(path).suffix in DATABASE_SUFFIXES:
            observed[pool_id].add(path)
            root = posixpath.dirname(path)
        roots[pool_id] = root
        status_source = info.get('status_source')
        source_db = None
        if isinstance(status_source, str):
            candidate, _, table = status_source.rpartition('::')
            if table in {'runs', 'cases'}:
                source_db = candidate
        for value in (info.get('pool_database'), info.get('pool_db'), source_db):
            if not value:
                continue
            if not isinstance(value, str):
                observed[pool_id].add(None)
                continue
            source_machine, source_path = remote_location(value, info, catalog=True)
            if not source_path and ':' not in value and PurePosixPath(value).name == value:
                source_path = posixpath.join(root, value)
            if (source_machine in {None, target} and source_path
                    and posixpath.dirname(source_path) == root and PurePosixPath(source_path).suffix in DATABASE_SUFFIXES):
                observed[pool_id].add(source_path)
            else:
                observed[pool_id].add(None)
    for artifact in repo.conn.execute(
        'SELECT * FROM artifact WHERE kind IN (?, ?, ?)', POOL_DATABASE_KINDS
    ):
        pool_id = artifact['entity_id']
        if pool_id not in pool_ids:
            continue
        pool_machine, pool_path = entity_location(rows[pool_id], metadata[pool_id], catalog=True)
        if pool_machine not in {None, target}:
            continue
        raw_path = artifact['path']
        if not isinstance(raw_path, str) or not raw_path:
            continue
        evidence = object_json(artifact['metadata_json'])
        if pool_machine == target and pool_path and raw_path.startswith(pool_path.rstrip('/') + '/'):
            evidence.setdefault('machine', target)
        machine, path = remote_location(raw_path, evidence, catalog=True)
        if (machine in {None, target} and path is None and pool_machine == target and pool_path
                and posixpath.splitext(pool_path)[1] not in DATABASE_SUFFIXES
                and not raw_path.startswith('/') and ':' not in raw_path and '..' not in raw_path.split('/')):
            machine, path = target, posixpath.normpath(posixpath.join(pool_path, raw_path))
        if machine == target and path and posixpath.splitext(path)[1] in DATABASE_SUFFIXES:
            observed[pool_id].add(path)
        else:
            # A local artifact cannot authorize an implicit remote database.
            observed.setdefault(pool_id, set())
    root_counts = Counter(roots.values())
    undeclared = {i for i, root in roots.items() if i not in observed and root_counts[root] == 1}
    return ({pool_id: next(iter(paths)) for pool_id, paths in observed.items()
             if len(paths) == 1 and None not in paths}, undeclared)
