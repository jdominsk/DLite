from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from datamak_lite.core.repository import LiteRepository
from datamak_lite.core.user_config import save_user_index
from datamak_lite.menubar.status_sync_plan import resolve_plan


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
        self.repo.upsert_entity(uid='pool', type='pool', name='GX pool', path=self.pool_path)
        self.repo.add_artifact(entity_uid='pool', kind='pool_database', path=self.pool_path + '/runs.sqlite')
        self.repo.add_relation(source_uid='pool', relation_type='member_of', target_uid='selected')

    def add_run(self, uid, path, *, case_id=None, project='selected', link=True):
        metadata = {'case_id': case_id} if case_id is not None else {}
        self.repo.upsert_entity(uid=uid, type='simulation', name='Same display name', path=path,
                                status='PENDING', metadata=metadata)
        self.repo.add_relation(source_uid=uid, relation_type='member_of', target_uid=project)
        if link:
            self.repo.add_relation(source_uid=uid, relation_type='member_of', target_uid='pool')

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
