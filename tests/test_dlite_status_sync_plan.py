from datetime import datetime, timezone
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from dlite.core.repository import LiteRepository
from dlite.core.user_config import save_user_index
from dlite.menubar.status_sync_apply import apply_status_sync, preview_status_sync
from dlite.menubar.status_sync_plan import resolve_plan, site_project_plan


class StatusSyncPlanTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.config = Path(temp.name)
        self.database = self.config / 'project.sqlite'
        self.pool_path = '/pscratch/example/pool'
        self.repo = LiteRepository(self.database)
        self.addCleanup(self.repo.close)
        for uid in ('selected', 'other'):
            self.repo.upsert_entity(uid=uid, type='project', name=uid)
        save_user_index({
            'schema_version': 1,
            'projects': [{'uid': 'selected', 'database': str(self.database), 'project_type': 'gx_replay'}],
        }, self.config)
        self.add_pool('pool', self.pool_path)

    def add_pool(self, uid, path, *, project='selected', **metadata):
        self.repo.upsert_entity(uid=uid, type='pool', name=uid, path=path, metadata=metadata)
        self.repo.add_artifact(entity_uid=uid, kind='pool_database', path=path + '/runs.sqlite')
        self.repo.add_relation(source_uid=uid, relation_type='member_of', target_uid=project)

    def add_run(self, uid, path, *, project='selected', link=True, **metadata):
        self.repo.upsert_entity(uid=uid, type='simulation', name='Same display name', path=path,
                                status='PENDING', metadata=metadata)
        self.repo.add_relation(source_uid=uid, relation_type='member_of', target_uid=project)
        if link:
            self.repo.add_relation(source_uid=uid, relation_type='member_of', target_uid='pool')

    def test_restart_donor_does_not_select_a_database_host_or_worker_log(self):
        self.add_pool('foreign', '/pscratch/example/foreign', project='other')
        self.add_pool('donor', '/pscratch/example/donor', ssh_host='donor@perlmutter')
        for donor in ('foreign', 'unregistered', 'donor', 'pool'):
            self.add_run('from_' + donor, self.pool_path, case_id=donor,
                         pool_uid='pool', parent_pool_uid=donor)
        self.add_run('typed_only', self.pool_path, case_id='typed', parent_pool_uid='donor')
        self.add_run('uid_only', self.pool_path, case_id='explicit', pool_uid='pool',
                     parent_pool_uid='donor', link=False)

        plan = resolve_plan('selected', self.config)
        self.assertIsNone(plan.host)
        pool, = plan.pools
        self.assertEqual((pool.pool_uid, pool.path), ('pool', self.pool_path + '/runs.sqlite'))
        workers = {'foreign', 'unregistered', 'donor', 'pool', 'typed', 'explicit'}
        self.assertEqual({case.case_id for case in pool.cases}, workers)
        folders = resolve_plan('selected', self.config, source='folders')
        self.assertIsNone(folders.host)
        self.assertEqual({case.case_id for case in folders.folders}, workers)
        for case in folders.folders:
            self.assertIn(f'{self.pool_path}/pool_logs/{case.case_id}.worker.log', case.logs)

    def test_hourly_check_inherits_only_the_current_pool_site_and_account(self):
        self.add_pool('current', '/pscratch/example/current', ssh_host='current@perlmutter')
        self.add_pool('donor', '/work/donor', machine='aurora')
        self.add_run('restart', '/work/case', case_id='worker', link=False,
                     pool_uid='current', parent_pool_uid='donor')
        self.add_run('unresolved', self.pool_path, link=False, parent_pool_uid='pool')

        plan = site_project_plan('selected', 'perlmutter', self.config)
        self.assertEqual((plan.host, plan.skipped), ('current@perlmutter', 1))
        pool, = plan.pools
        self.assertEqual((pool.pool_uid, [case.uid for case in pool.cases]), ('current', ['restart']))

    def test_selection_previews_only_the_current_worker_even_if_donor_has_the_same_case_id(self):
        donor = '/pscratch/example/donor'
        self.add_pool('donor', donor, ssh_host='donor@perlmutter')
        self.add_run('restart', self.pool_path, case_id='worker', pool_uid='pool',
                     parent_pool_uid='donor', ssh_host='current@perlmutter')
        with self.repo.conn:
            self.repo.conn.execute("UPDATE entity SET updated_at=datetime('now', '-1 hour') WHERE uid='restart'")
        plan = resolve_plan('selected', self.config, run_uid='restart')
        self.assertEqual((plan.source, plan.machine, plan.host), ('database', 'perlmutter', 'current@perlmutter'))
        pool, = plan.pools
        self.assertEqual((pool.pool_uid, pool.path), ('pool', self.pool_path + '/runs.sqlite'))
        self.assertEqual([(case.uid, case.case_id) for case in pool.cases], [('restart', 'worker')])
        now = datetime.now(timezone.utc).isoformat()
        current = dict(pool_path=pool.path, case_id='worker', status='CLAIMED', job_id='123',
                       job_state='RUNNING', observed_at=now, status_at=now)
        result = preview_status_sync(plan, [current, dict(current, pool_path=donor + '/runs.sqlite', job_id='456')])
        change, = result['changes']
        self.assertEqual((change['uid'], change['previous_status'], change['status']), ('restart', 'PENDING', 'RUNNING'))
        record, = result['preview']['records']
        self.assertEqual(record['observation']['job_id'], '123')
        self.assertEqual(self.repo.get_entity('restart')['status'], 'PENDING')
        apply_status_sync(plan, result['preview'], config_dir=self.config)
        row = self.repo.get_entity('restart')
        self.assertEqual(row['status'], 'RUNNING')
        self.assertEqual(json.loads(row['metadata_json'])['parent_pool_uid'], 'donor')

    def test_conflicting_unresolved_and_missing_membership_cannot_dispatch_to_donor(self):
        self.add_pool('second', '/pscratch/example/second')
        self.add_run('conflict', self.pool_path, case_id='a', pool_uid='second', parent_pool_uid='pool')
        self.add_run('unknown', self.pool_path + '/b', case_id='b', pool_uid='missing', job_id='123')
        self.add_run('two_links', self.pool_path, case_id='c', pool_uid='pool', parent_pool_uid='second')
        self.repo.add_relation(source_uid='two_links', relation_type='member_of', target_uid='second')
        self.add_run('donor_only', self.pool_path, case_id='d', link=False, parent_pool_uid='pool')
        self.add_run('no_pool', self.pool_path, case_id='e', link=False)
        self.add_run('unique', self.pool_path + '/f', link=False, parent_pool_uid='pool', job_id='456')
        uids = frozenset({'conflict', 'unknown', 'two_links', 'donor_only', 'no_pool', 'unique'})
        for options in ({}, {'source': 'folders'}, {'run_uids': uids, 'machine': 'perlmutter'}):
            with self.subTest(options=options):
                plan = resolve_plan('selected', self.config, **options)
                self.assertEqual(plan.skipped, len(uids))
                self.assertFalse(plan.pools or plan.folders or plan.pbs_jobs)

    def test_donor_only_record_cannot_fall_back_to_pbs(self):
        self.add_run('pbs', '/scratch/case', machine='polaris', pbs_job_id='123.pbs',
                     link=False, parent_pool_uid='pool')
        for options in ({'source': 'polaris'}, {'run_uid': 'pbs'}):
            with self.subTest(options=options):
                plan = resolve_plan('selected', self.config, **options)
                self.assertFalse(plan.pools or plan.folders or plan.pbs_jobs)

    def test_exact_case_evidence_and_direct_project_scope(self):
        self.add_run('by_case_id', self.pool_path, case_id='worker-id')
        self.add_run('by_run_dir', self.pool_path + '/runs/directory')
        self.add_run('other_case', self.pool_path, case_id='worker-id', project='other')
        self.add_run('directory_without_provenance', self.pool_path + '/runs/guessed', link=False)

        plan = resolve_plan('selected', self.config, repository=self.repo)

        self.assertEqual(plan.skipped, 1)
        self.assertEqual(len(plan.pools), 1)
        pool = plan.pools[0]
        self.assertEqual(pool.path, self.pool_path + '/runs.sqlite')
        self.assertEqual([(r.uid, r.case_id, r.run_dir) for r in pool.cases], [
            ('by_case_id', 'worker-id', None),
            ('by_run_dir', None, self.pool_path + '/runs/directory'),
        ])

    def test_skips_duplicate_workers_and_conflicting_database_paths(self):
        self.add_run('first_alias', self.pool_path, case_id='shared')
        self.add_run('second_alias', self.pool_path, case_id='shared')
        plan = resolve_plan('selected', self.config)
        self.assertEqual(plan.pools, ())
        self.assertEqual(plan.skipped, 2)

        self.add_run('valid_worker', self.pool_path, case_id='independent')
        self.assertEqual(len(resolve_plan('selected', self.config).pools), 1)

        self.repo.add_artifact(entity_uid='pool', kind='pool_db', path=self.pool_path + '/other.db')
        plan = resolve_plan('selected', self.config)
        self.assertEqual(plan.pools, ())
        self.assertEqual(plan.skipped, 3)

    def test_reads_exact_parent_database_record_when_no_artifact_is_registered(self):
        database = self.pool_path + '/runs.sqlite'
        with self.repo.conn:
            self.repo.conn.execute('DELETE FROM artifact WHERE kind = ?', ('pool_database',))
        self.repo.upsert_entity(uid='pool', type='pool', name='GX pool', path=self.pool_path,
                                metadata={'pool_database': database, 'status_source': database + '::runs'})
        self.add_run('baseline', self.pool_path + '/cases/baseline')
        plan = resolve_plan('selected', self.config)
        self.assertEqual([database], [pool.path for pool in plan.pools])
        self.assertEqual(self.pool_path + '/cases/baseline', plan.pools[0].cases[0].run_dir)
        self.repo.add_artifact(entity_uid='pool', kind='pool_db', path=self.pool_path + '/conflict.sqlite')
        self.assertFalse(resolve_plan('selected', self.config).pools)


if __name__ == '__main__':
    unittest.main()
