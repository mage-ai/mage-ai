import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from unittest.mock import MagicMock, patch

from kubernetes.client import V1EnvVar

from mage_ai.cache.mem_lru import file_cache
from mage_ai.data_preparation.executors.block_executor import BlockExecutor
from mage_ai.data_preparation.executors.k8s_block_executor import K8sBlockExecutor
from mage_ai.data_preparation.models.block import Block
from mage_ai.data_preparation.models.pipeline import Pipeline
from mage_ai.orchestration.db import db_connection
from mage_ai.orchestration.db.models.schedules import BlockRun, PipelineRun
from mage_ai.orchestration.pipeline_scheduler import PipelineScheduler
from mage_ai.tests.data_preparation.models.block.dynamic.factory_settlement_test_base import (
    DynamicFactorySettlementTestBase,
)


class DynamicFactorySettlementRaceTests(DynamicFactorySettlementTestBase):
    def test_pending_factory_does_not_call_registered_success_callback(self):
        marker = os.path.join(self.repo_path, 'factory-success-events')
        callback = Block.create(
            'settlement_callback', 'callback', self.repo_path, language='python'
        )
        callback.configuration = {'dynamic': {'reduce_output_upstream': ['block2']}}
        callback.update_content(
            '@on_success\ndef callback(*args, **kwargs):\n'
            f'    with open({marker!r}, "a") as output:\n        output.write("success\\n")\n'
        )
        self.pipeline.add_block(callback, upstream_block_uuids=['block2'])
        file_cache.pop(self.pipeline.config_path, None)
        self.pipeline = Pipeline.get(self.pipeline.uuid, repo_path=self.repo_path)
        self.generate()
        self.assertFalse(Path(marker).exists())
        self.complete_children()
        self.assertEqual(len(Path(marker).read_text().splitlines()), 3)
        self.execute('block2')
        self.assertEqual(len(Path(marker).read_text().splitlines()), 4)

    def test_guarded_completion_rejects_terminal_and_newer_retry(self):
        br = self.row('block2')
        started = datetime.utcnow()
        for status in [
            BlockRun.BlockRunStatus.CANCELLED,
            BlockRun.BlockRunStatus.FAILED,
            BlockRun.BlockRunStatus.INITIAL,
        ]:
            br.update(status=status, started_at=started)
            self.assertFalse(
                BlockRun.complete_dynamic_factory_if_current(br.id, self.run.id, started)
            )
            br.refresh()
            self.assertEqual(br.status, status)
        br.update(status=BlockRun.BlockRunStatus.RUNNING, started_at=started + timedelta(seconds=1))
        self.assertFalse(BlockRun.complete_dynamic_factory_if_current(br.id, self.run.id, started))
        self.assertTrue(
            BlockRun.complete_dynamic_factory_if_current(
                br.id,
                self.run.id,
                started + timedelta(seconds=1),
            )
        )
        self.assertFalse(BlockRun.reset_if_in_progress(br.id))

    def test_direct_finalization_loses_to_cancel_after_predicate(self):
        self.generate()
        self.complete_children()
        executor = BlockExecutor(
            self.pipeline,
            'block2',
            block_run_id=self.row('block2').id,
            execution_partition=self.run.execution_partition,
        )
        predicate = executor.block.is_complete

        def cancel_after_read(*args, **kwargs):
            complete = predicate(*args, **kwargs)
            self.row('block2').update(status=BlockRun.BlockRunStatus.CANCELLED)
            self.run.update(status=PipelineRun.PipelineRunStatus.CANCELLED)
            return complete

        with patch.object(executor.block, 'is_complete', side_effect=cancel_after_read):
            executor.execute(block_run_id=self.row('block2').id, pipeline_run_id=self.run.id)
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.CANCELLED)

    def test_legacy_direct_initial_invocation_claims_and_generates(self):
        executor = BlockExecutor(
            self.pipeline,
            'block2',
            block_run_id=self.row('block2').id,
            execution_partition=self.run.execution_partition,
        )
        executor.execute(block_run_id=self.row('block2').id, pipeline_run_id=self.run.id)
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.RUNNING)
        for index in range(3):
            self.assertIsNotNone(self.row(f'block2:{index}'))

    def test_old_remote_context_cannot_adopt_retried_running_row(self):
        self.generate()
        self.complete_children()
        old_start = self.row('block2').started_at
        newer = old_start + timedelta(seconds=1)
        self.row('block2').update(started_at=newer)
        executor = BlockExecutor(
            self.pipeline,
            'block2',
            block_run_id=self.row('block2').id,
            execution_partition=self.run.execution_partition,
        )
        with patch.dict(
            os.environ,
            {
                '_MAGE_DYNAMIC_FACTORY_RUN_ID': str(self.row('block2').id),
                '_MAGE_DYNAMIC_FACTORY_STARTED_AT': old_start.isoformat(),
            },
        ):
            executor.execute(block_run_id=self.row('block2').id, pipeline_run_id=self.run.id)
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.RUNNING)
        self.assertEqual(self.row('block2').started_at, newer)

    def test_outer_k8s_reconciles_real_inner_completion_once(self):
        self.generate()
        self.complete_children()
        executor = K8sBlockExecutor(
            self.pipeline,
            'block2',
            block_run_id=self.row('block2').id,
            execution_partition=self.run.execution_partition,
        )
        calls = []

        def run_inner(command, k8s_config):
            context = {
                item['name']: item['value']
                for item in k8s_config.container_config['env']
                if item['name'].startswith('_MAGE_DYNAMIC_FACTORY_')
            }
            self.assertEqual(context['_MAGE_DYNAMIC_FACTORY_RUN_ID'], str(self.row('block2').id))
            with patch.dict(os.environ, context):
                BlockExecutor(
                    self.pipeline,
                    'block2',
                    block_run_id=self.row('block2').id,
                    execution_partition=self.run.execution_partition,
                ).execute(block_run_id=self.row('block2').id, pipeline_run_id=self.run.id)

        with patch('mage_ai.data_preparation.executors.k8s_block_executor.K8sJobManager') as jobs:
            jobs.return_value.run_job.side_effect = run_inner
            executor.execute(
                block_run_id=self.row('block2').id,
                pipeline_run_id=self.run.id,
                on_complete=lambda uuid: calls.append(uuid),
            )
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.COMPLETED)
        self.assertEqual(calls, [])

    def test_recovery_cannot_reset_a_newer_factory_attempt(self):
        br = self.row('block2')
        old = datetime.utcnow()
        newer = old + timedelta(seconds=1)
        br.update(status=BlockRun.BlockRunStatus.RUNNING, started_at=old)
        manager = MagicMock()

        def replaced_during_liveness(*args, **kwargs):
            self.row('block2').update(status=BlockRun.BlockRunStatus.RUNNING, started_at=newer)
            return False

        manager.has_block_run_job.side_effect = replaced_during_liveness
        with patch(
            'mage_ai.orchestration.pipeline_scheduler_original.get_job_manager',
            return_value=manager,
        ):
            PipelineScheduler(self.run)._PipelineScheduler__fetch_crashed_block_runs()
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.RUNNING)
        self.assertEqual(self.row('block2').started_at, newer)

    def test_completion_without_an_execution_token_is_rejected(self):
        br = self.row('block2')
        br.update(status=BlockRun.BlockRunStatus.RUNNING, started_at=None)
        self.assertFalse(BlockRun.complete_dynamic_factory_if_current(br.id, self.run.id, None))
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.RUNNING)

    def test_k8s_factory_context_preserves_nullable_and_model_environment(self):
        model = V1EnvVar(name='USER_SETTING', value='kept')
        for previous in [None, [model], [dict(name='USER_SETTING', value='kept')]]:
            with self.subTest(environment=previous):
                executor = K8sBlockExecutor(
                    self.pipeline,
                    'block2',
                    block_run_id=self.row('block2').id,
                    execution_partition=self.run.execution_partition,
                )
                executor._dynamic_factory_started_at = datetime.utcnow()
                original = dict(env=previous)
                executor.executor_config.container_config = original
                with patch(
                    'mage_ai.data_preparation.executors.k8s_block_executor.K8sJobManager'
                ) as cls:
                    executor._execute(block_run_id=self.row('block2').id)
                submitted = cls.return_value.run_job.call_args.kwargs['k8s_config']
                self.assertIs(executor.executor_config.container_config, original)
                self.assertIs(original['env'], previous)
                self.assertEqual(len(submitted.container_config['env']), 2 + bool(previous))
                if previous:
                    self.assertIs(submitted.container_config['env'][0], previous[0])

    def test_direct_claim_cannot_adopt_an_attempt_reclaimed_before_refresh(self):
        br = self.row('block2')
        executor = BlockExecutor(
            self.pipeline,
            'block2',
            block_run_id=br.id,
            execution_partition=self.run.execution_partition,
        )
        claim = BlockRun.claim_dynamic_factory_if_pending
        observed = {}

        def claim_then_reclaim(*args):
            token = claim(*args)
            self.assertTrue(token)
            br.refresh()
            observed['claimed_start'] = br.started_at
            br.update(status=BlockRun.BlockRunStatus.INITIAL)
            observed['newer_start'] = br.started_at + timedelta(seconds=1)
            br.update(
                status=BlockRun.BlockRunStatus.RUNNING,
                started_at=observed['newer_start'],
            )
            return token

        with patch.object(
            BlockRun,
            'claim_dynamic_factory_if_pending',
            side_effect=claim_then_reclaim,
        ):
            with patch.object(executor, '_execute', return_value={}) as execute:
                executor.execute(block_run_id=br.id, pipeline_run_id=self.run.id)
        execute.assert_not_called()
        br.refresh()
        self.assertEqual(br.status, BlockRun.BlockRunStatus.RUNNING)
        self.assertEqual(br.started_at, observed['newer_start'])
        self.assertNotEqual(br.started_at, observed['claimed_start'])

    def test_direct_claim_loses_to_cancellation_before_refresh(self):
        br = self.row('block2')
        executor = BlockExecutor(
            self.pipeline,
            'block2',
            block_run_id=br.id,
            execution_partition=self.run.execution_partition,
        )
        claim = BlockRun.claim_dynamic_factory_if_pending

        def claim_then_cancel(*args):
            token = claim(*args)
            self.assertTrue(token)
            self.run.update(status=PipelineRun.PipelineRunStatus.CANCELLED)
            br.update(status=BlockRun.BlockRunStatus.CANCELLED)
            return token

        with patch.object(
            BlockRun,
            'claim_dynamic_factory_if_pending',
            side_effect=claim_then_cancel,
        ):
            with patch.object(executor, '_execute', return_value={}) as execute:
                executor.execute(block_run_id=br.id, pipeline_run_id=self.run.id)
        execute.assert_not_called()
        br.refresh()
        self.assertEqual(br.status, BlockRun.BlockRunStatus.CANCELLED)
        self.assertEqual(self.run.status, PipelineRun.PipelineRunStatus.CANCELLED)

    def test_direct_claim_returns_only_its_own_persisted_invocation_token(self):
        br = self.row('block2')
        token = BlockRun.claim_dynamic_factory_if_pending(br.id, self.run.id, br.started_at)
        self.assertIsInstance(token, datetime)
        br.refresh()
        self.assertEqual(br.status, BlockRun.BlockRunStatus.RUNNING)
        self.assertEqual(br.started_at.replace(tzinfo=None), token.replace(tzinfo=None))
        self.assertIsNone(
            BlockRun.claim_dynamic_factory_if_pending(br.id, self.run.id, br.started_at)
        )

    def test_cancelled_factory_entry_does_not_generate_children(self):
        br = self.row('block2')
        br.update(status=BlockRun.BlockRunStatus.CANCELLED)
        self.run.update(status=PipelineRun.PipelineRunStatus.CANCELLED)
        BlockExecutor(
            self.pipeline, 'block2', block_run_id=br.id,
            execution_partition=self.run.execution_partition,
        ).execute(block_run_id=br.id, pipeline_run_id=self.run.id)
        self.assertIsNone(self.row('block2:0'))
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.CANCELLED)

    def compete_for_factory(self, transition):
        barrier = Barrier(2)
        db_connection.session.commit()

        def execute():
            try:
                barrier.wait(timeout=10)
                return transition()
            finally:
                db_connection.session.remove()

        with ThreadPoolExecutor(max_workers=2) as workers:
            pending = [workers.submit(execute) for _ in range(2)]
            return [future.result(timeout=15) for future in pending]

    def test_concurrent_pending_claim_has_one_winner(self):
        br = self.row('block2')
        br.update(status=BlockRun.BlockRunStatus.INITIAL, started_at=None)
        block_run_id, pipeline_run_id = br.id, self.run.id
        claims = self.compete_for_factory(lambda: BlockRun.claim_dynamic_factory_if_pending(
            block_run_id, pipeline_run_id, None,
        ))
        winners = [claim for claim in claims if claim is not None]
        self.assertEqual(len(winners), 1)
        br.refresh()
        self.assertEqual(br.status, BlockRun.BlockRunStatus.RUNNING)
        self.assertEqual(br.started_at.replace(tzinfo=None), winners[0].replace(tzinfo=None))

    def test_concurrent_completion_has_one_winner(self):
        br = self.row('block2')
        started_at = datetime.utcnow()
        br.update(status=BlockRun.BlockRunStatus.RUNNING, started_at=started_at)
        block_run_id, pipeline_run_id = br.id, self.run.id
        completed = self.compete_for_factory(lambda: BlockRun.complete_dynamic_factory_if_current(
            block_run_id, pipeline_run_id, started_at,
        ))
        self.assertEqual(sorted(completed), [False, True])
        br.refresh()
        self.assertEqual(br.status, BlockRun.BlockRunStatus.COMPLETED)
