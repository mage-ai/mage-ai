from unittest.mock import patch

from mage_ai.data_preparation.models.block.remote.models import RemoteBlock
from mage_ai.orchestration.db import db_connection, session_factory
from mage_ai.orchestration.db.models.schedules import BlockRun, PipelineRun
from mage_ai.orchestration.pipeline_scheduler import PipelineScheduler
from mage_ai.orchestration.triggers.api import trigger_pipeline
from mage_ai.tests.base_test import DBTestCase
from mage_ai.tests.factory import create_pipeline_with_blocks


class TriggerPipelineTest(DBTestCase):
    def setUp(self):
        super().setUp()
        self.pipeline = create_pipeline_with_blocks(self._testMethodName, self.repo_path)
        self.block_uuids = [block.uuid for block in self.pipeline.get_executable_blocks()]

    def assert_single_complete_child(self, pipeline_run_id):
        with session_factory() as reader:
            child = reader.query(PipelineRun).filter_by(pipeline_uuid=self.pipeline.uuid).one()
            self.assertEqual(pipeline_run_id, child.id)
            self.assertCountEqual(self.block_uuids, [run.block_uuid for run in child.block_runs])

    def test_trigger_preserves_immediate_blocks_variables_schedule_and_repo(self):
        remote = RemoteBlock(
            block_uuid=self.block_uuids[0],
            pipeline_uuid=self.pipeline.uuid,
            execution_partition='synthetic/source',
            repo_path=self.repo_path,
        )
        run = trigger_pipeline(
            self.pipeline.uuid,
            repo_path=self.repo_path,
            schedule_name='selected Python schedule',
            variables=dict(request='synthetic', nested=dict(enabled=True)),
            remote_blocks=[remote, remote.to_dict()],
        )

        self.assertEqual(PipelineRun.PipelineRunStatus.INITIAL, run.status)
        self.assertEqual('synthetic', run.variables['request'])
        self.assertEqual(dict(enabled=True), run.variables['nested'])
        self.assertEqual([remote.to_dict(), remote.to_dict()], run.variables['remote_blocks'])
        self.assertEqual('selected Python schedule', run.pipeline_schedule.name)
        self.assertEqual(self.repo_path, run.pipeline_schedule.repo_path)
        self.assertEqual(self.repo_path, run.pipeline.repo_path)
        self.assertEqual(run.execution_partition, run.variables['execution_partition'])
        self.assert_single_complete_child(run.id)

    def test_return_remote_blocks_uses_child_execution_partition(self):
        result = trigger_pipeline(
            self.pipeline.uuid,
            repo_path=self.repo_path,
            return_remote_blocks=True,
        )
        run = PipelineRun.query.filter(
            PipelineRun.pipeline_uuid == self.pipeline.uuid,
        ).one()
        self.assert_single_complete_child(run.id)
        self.assertEqual(1, len(result))
        references = result[0]['remote_blocks']
        self.assertCountEqual(self.block_uuids, [item.block_uuid for item in references])
        for item in references:
            self.assertEqual(self.pipeline.uuid, item.pipeline_uuid)
            self.assertEqual(self.repo_path, item.repo_path)
            self.assertEqual(run.execution_partition, item.execution_partition)

    def test_scheduler_cannot_observe_child_before_initial_blocks_are_committed(self):
        save_run = PipelineRun.save
        child_visible = []

        def check_scheduler_after_save(run, **kwargs):
            save_run(run, **kwargs)
            run.session.flush()
            run_id = run.id
            with session_factory() as reader:
                child = reader.get(PipelineRun, run_id)
                child_visible.append(child is not None)
                if child is not None:
                    # On the baseline the scheduler sees the child and fills the empty graph.
                    with patch.object(db_connection, 'session', reader):
                        self.assertTrue(PipelineScheduler(child).start(should_schedule=False))

        with patch.object(PipelineRun, 'save', check_scheduler_after_save):
            run = trigger_pipeline(self.pipeline.uuid, repo_path=self.repo_path)

        self.assert_single_complete_child(run.id)
        self.assertEqual([False], child_visible)
        # Once committed, a normal scheduler start must reuse the complete set.
        self.assertTrue(PipelineScheduler(run).start(should_schedule=False))
        self.assert_single_complete_child(run.id)

    def test_interrupted_initialization_rolls_back_and_trigger_can_be_retried(self):
        create_block_run = PipelineRun.create_block_run
        visibility = []
        failed_run_ids = []

        def interrupt_after_first_insert(run, *args, **kwargs):
            block_run = create_block_run(run, *args, **kwargs)
            # Force an INSERT, even when eager initialization defers its commit.
            db_connection.session.flush()
            self.assertIsNotNone(block_run.id)
            failed_run_ids.append(run.id)
            with session_factory() as reader:
                visibility.append((
                    reader.query(PipelineRun).filter(PipelineRun.id == run.id).count(),
                    reader.query(BlockRun).filter(BlockRun.pipeline_run_id == run.id).count(),
                ))
            raise RuntimeError('synthetic interruption after first block')

        with patch.object(PipelineRun, 'create_block_run', new=interrupt_after_first_insert):
            with self.assertRaisesRegex(RuntimeError, 'synthetic interruption'):
                trigger_pipeline(self.pipeline.uuid, repo_path=self.repo_path)

        with session_factory() as reader:
            remaining_after_failure = (
                reader.query(PipelineRun).filter(
                    PipelineRun.pipeline_uuid == self.pipeline.uuid,
                ).count(),
                reader.query(BlockRun).filter(
                    BlockRun.pipeline_run_id.in_(failed_run_ids),
                ).count(),
            )

        run = trigger_pipeline(self.pipeline.uuid, repo_path=self.repo_path)
        self.assertEqual([(0, 0)], visibility)
        self.assertEqual((0, 0), remaining_after_failure)
        self.assert_single_complete_child(run.id)

    def trigger_with_terminal_status(self, status, error_on_failure=False):
        def dispatch(scheduler):
            self.assert_single_complete_child(scheduler.pipeline_run.id)
            self.assertEqual(
                PipelineRun.PipelineRunStatus.RUNNING, scheduler.pipeline_run.status,
            )
            scheduler.pipeline_run.update(status=status)

        with patch.object(PipelineScheduler, 'schedule', dispatch):
            return trigger_pipeline(
                self.pipeline.uuid,
                repo_path=self.repo_path,
                _should_schedule=True,
                check_status=True,
                error_on_failure=error_on_failure,
                poll_interval=0.01,
                poll_timeout=1,
                verbose=False,
            )

    def test_direct_start_and_wait_for_completed_child(self):
        run = self.trigger_with_terminal_status(PipelineRun.PipelineRunStatus.COMPLETED)
        self.assertEqual(PipelineRun.PipelineRunStatus.COMPLETED, run.status)
        self.assert_single_complete_child(run.id)

    def test_direct_start_and_wait_returns_failed_child(self):
        run = self.trigger_with_terminal_status(PipelineRun.PipelineRunStatus.FAILED)
        self.assertEqual(PipelineRun.PipelineRunStatus.FAILED, run.status)
        self.assert_single_complete_child(run.id)

    def test_direct_start_and_wait_propagates_child_failure(self):
        with self.assertRaisesRegex(Exception, 'failed\\.'):
            self.trigger_with_terminal_status(
                PipelineRun.PipelineRunStatus.FAILED,
                error_on_failure=True,
            )
        run = PipelineRun.query.filter(
            PipelineRun.pipeline_uuid == self.pipeline.uuid,
        ).one()
        self.assertEqual(PipelineRun.PipelineRunStatus.FAILED, run.status)
        self.assert_single_complete_child(run.id)
