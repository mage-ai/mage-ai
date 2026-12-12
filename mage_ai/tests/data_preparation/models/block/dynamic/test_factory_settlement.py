import os
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from kubernetes.client import V1EnvVar

from mage_ai.cache.mem_lru import file_cache
from mage_ai.data_preparation.executors.block_executor import BlockExecutor
from mage_ai.data_preparation.executors.k8s_block_executor import K8sBlockExecutor
from mage_ai.data_preparation.models.block import Block
from mage_ai.data_preparation.models.block.dynamic.factory import DynamicBlockFactory
from mage_ai.orchestration.db.models.schedules import BlockRun, PipelineRun
from mage_ai.orchestration.pipeline_scheduler import PipelineScheduler, run_block
from mage_ai.tests.base_test import DBTestCase
from mage_ai.tests.factory import (
    create_pipeline_run_with_schedule,
    create_pipeline_with_dynamic_blocks,
)


class DynamicFactorySettlementTests(DBTestCase):
    def setUp(self):
        super().setUp()
        flags = patch.multiple(
            'mage_ai.settings.server',
            DYNAMIC_BLOCKS_V2=True,
            MEMORY_MANAGER_V2=True,
            VARIABLE_DATA_OUTPUT_META_CACHE=True,
        )
        flags.start()
        self.addCleanup(flags.stop)
        self.pipeline = create_pipeline_with_dynamic_blocks(
            f'stream settlement {self.faker.uuid4()}',
            self.repo_path,
        )
        modes = [{'type': 'stream', 'poll_interval': 0}]
        for block in self.pipeline.blocks_by_uuid.values():
            block.configuration = {'dynamic': {'modes': modes}}
        self.pipeline.get_block('block1').configuration['dynamic']['parent'] = True
        Path(self.pipeline.get_block('block1').file_path).write_text(
            '@data_loader\ndef root(**kwargs):\n    return [[0, 1, 2], [{}, {}, {}]]\n'
        )
        Path(self.pipeline.get_block('block2').file_path).write_text(
            '@transformer\ndef work(data, **kwargs):\n    return data\n'
        )
        Path(self.pipeline.get_block('block3').file_path).write_text(
            '@data_exporter\ndef consume(data=None, **kwargs):\n    return data\n'
        )
        self.pipeline.save()
        # Fixture graph creation performs several writes within one filesystem mtime tick.
        # Publish its final metadata before exercising the real scheduler/executor path.
        file_cache.pop(self.pipeline.config_path, None)
        self.run = create_pipeline_run_with_schedule(
            pipeline_uuid=self.pipeline.uuid,
            pipeline_schedule_settings={'allow_blocks_to_fail': True},
        )
        self.run.update(status=PipelineRun.PipelineRunStatus.RUNNING)
        self.execute('block1')

    def tearDown(self):
        self.pipeline.delete()
        super().tearDown()

    def row(self, uuid):
        return BlockRun.get(pipeline_run_id=self.run.id, block_uuid=uuid)

    def execute(self, uuid):
        return run_block(
            self.run.id,
            self.row(uuid).id,
            self.run.get_variables(),
            {},
            schedule_after_complete=False,
        )

    def factory(self):
        return DynamicBlockFactory(
            self.pipeline.get_block('block2'),
            block_run_id=self.row('block2').id,
            execution_partition=self.run.execution_partition,
        )

    def generate(self):
        self.execute('block2')

    def complete_children(self):
        for index in range(3):
            self.execute(f'block2:{index}')

    def test_failed_clones_are_settled_accounting_only_when_allowed(self):
        self.pipeline.get_block('block2').update_content(
            '@transformer\ndef work(data, **kwargs):\n'
            '    if data < 2:\n        raise RuntimeError("table failed")\n    return data\n'
        )
        self.generate()
        for index in range(3):
            if index < 2:
                with self.assertRaisesRegex(RuntimeError, 'table failed'):
                    self.execute(f'block2:{index}')
            else:
                self.execute(f'block2:{index}')
        self.assertFalse(self.factory().is_complete())
        self.assertTrue(self.factory().is_complete(allow_blocks_to_fail=True))
        self.execute('block2')
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.COMPLETED)
        for index in [0, 1]:
            self.assertEqual(self.row(f'block2:{index}').status, BlockRun.BlockRunStatus.FAILED)

    def test_initial_running_and_open_upstream_prevent_settlement(self):
        self.generate()
        self.execute('block2:0')
        for status in [BlockRun.BlockRunStatus.INITIAL, BlockRun.BlockRunStatus.RUNNING]:
            self.row('block2:1').update(status=status)
            self.assertFalse(self.factory().is_complete(allow_blocks_to_fail=True))
        self.row('block2:1').update(status=BlockRun.BlockRunStatus.INITIAL)
        self.execute('block2:1')
        self.execute('block2:2')
        self.row('block1').update(status=BlockRun.BlockRunStatus.RUNNING)
        self.assertFalse(self.factory().is_complete(allow_blocks_to_fail=True))
        self.row('block1').update(status=BlockRun.BlockRunStatus.COMPLETED)
        self.assertTrue(self.factory().is_complete(allow_blocks_to_fail=True))

    def test_cached_membership_is_refreshed(self):
        old = self.factory()
        self.assertEqual(len(old.block_runs()), 3)
        self.generate()
        self.complete_children()
        self.assertTrue(old.is_complete(allow_blocks_to_fail=True))

    def test_k8s_constructor_preserves_factory_context(self):
        executor = K8sBlockExecutor(
            self.pipeline,
            'block2',
            block_run_id=self.row('block2').id,
            execution_partition=self.run.execution_partition,
        )
        self.assertEqual(executor.block.block_run_id, self.row('block2').id)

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

    def test_missing_controller_context_fails_closed(self):
        missing = DynamicBlockFactory(self.pipeline.get_block('block2'))
        self.assertFalse(missing.is_complete(allow_blocks_to_fail=True))
        self.assertEqual(missing.execute_sync(), [])
        missing.block_run_id = -1
        self.assertFalse(missing.is_complete(allow_blocks_to_fail=True))

    def test_unrelated_callback_row_does_not_enter_owned_factory_scope(self):
        self.generate()
        self.complete_children()
        callback = Block.create('isolated_callback', 'callback', self.repo_path, language='python')
        self.pipeline.add_block(callback, upstream_block_uuids=['block2'])
        self.run.create_block_run(callback.uuid, status=BlockRun.BlockRunStatus.RUNNING)
        self.assertTrue(self.factory().is_complete(allow_blocks_to_fail=True))
        self.assertFalse(self.run.all_blocks_completed(True))

    def test_failed_required_producer_does_not_create_a_ghost_dependent(self):
        self.pipeline.get_block('block1').update_content(
            '@data_loader\ndef root(**kwargs):\n    raise RuntimeError("producer failed")\n'
        )
        self.run = create_pipeline_run_with_schedule(
            pipeline_uuid=self.pipeline.uuid,
            pipeline_schedule_settings={'allow_blocks_to_fail': True},
        )
        self.run.update(status=PipelineRun.PipelineRunStatus.RUNNING)
        self.row('block2').update(
            status=BlockRun.BlockRunStatus.RUNNING,
            started_at=datetime.utcnow(),
        )
        with self.assertRaisesRegex(RuntimeError, 'producer failed'):
            self.execute('block1')
        self.execute('block2')
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.UPSTREAM_FAILED)
        self.assertIsNone(self.row('block2:0'))
        self.run.update_block_run_statuses(self.run.initial_block_runs)
        self.assertEqual(self.row('block3').status, BlockRun.BlockRunStatus.UPSTREAM_FAILED)
        self.assertTrue(self.run.all_blocks_completed(True))
        self.assertTrue(self.run.any_blocks_failed())

    def test_all_failed_clones_finish_dispatcher_without_losing_failures(self):
        self.pipeline.get_block('block2').update_content(
            '@transformer\ndef work(data, **kwargs):\n    raise RuntimeError("all tables failed")\n'
        )
        self.generate()
        for index in range(3):
            with self.assertRaisesRegex(RuntimeError, 'all tables failed'):
                self.execute(f'block2:{index}')
        self.execute('block2')
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.COMPLETED)
        self.run.update_block_run_statuses(self.run.initial_block_runs)
        self.assertTrue(self.run.all_blocks_completed(True))
        self.assertTrue(self.run.any_blocks_failed())

    def test_successful_absent_and_empty_output_populations_are_preserved(self):
        for body, expected in [
            ('return None', 1),
            ('pass', 1),
            ('return []', 1),
            ('return [[]]', 3),
        ]:
            with self.subTest(body=body):
                self.pipeline.get_block('block2').update_content(
                    '@transformer\ndef work(data, **kwargs):\n    ' + body + '\n'
                )
                self.run = create_pipeline_run_with_schedule(
                    pipeline_uuid=self.pipeline.uuid,
                    pipeline_schedule_settings={'allow_blocks_to_fail': True},
                )
                self.run.update(status=PipelineRun.PipelineRunStatus.RUNNING)
                self.execute('block1')
                self.generate()
                self.complete_children()
                self.execute('block2')
                downstream = DynamicBlockFactory(
                    self.pipeline.get_block('block3'),
                    block_run_id=self.row('block3').id,
                    execution_partition=self.run.execution_partition,
                )
                self.assertEqual(len(downstream.execute_sync()), expected)

    def test_default_retry_of_failed_children_keeps_full_reducer_waiting(self):
        from mage_ai.api.resources.PipelineRunResource import PipelineRunResource
        from mage_ai.orchestration.db.models.dynamic.controller import (
            is_ready_to_process_data,
        )

        self.pipeline.get_block('block2').configuration['dynamic']['reduce_output'] = True
        self.pipeline.get_block('block2').update_content(
            '@transformer\ndef work(data, **kwargs):\n'
            '    if data == 0:\n        raise RuntimeError("retry this table")\n    return data\n'
        )
        self.pipeline.save()
        self.generate()
        for index in range(3):
            if index == 0:
                with self.assertRaisesRegex(RuntimeError, 'retry this table'):
                    self.execute(f'block2:{index}')
            else:
                self.execute(f'block2:{index}')
        self.execute('block2')
        self.run.update_block_run_statuses(self.run.initial_block_runs)
        self.run.update(status=PipelineRun.PipelineRunStatus.FAILED)
        PipelineRunResource(self.run, None).update({'pipeline_run_action': 'retry_blocks'})
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.COMPLETED)
        self.assertEqual(self.row('block2:0').status, BlockRun.BlockRunStatus.INITIAL)
        self.assertEqual(self.row('block2:1').status, BlockRun.BlockRunStatus.COMPLETED)
        self.assertFalse(
            is_ready_to_process_data(
                self.pipeline,
                self.row('block3'),
                self.run.block_runs,
            )
        )
        self.pipeline.get_block('block2').update_content(
            '@transformer\ndef work(data, **kwargs):\n    return data\n'
        )
        self.execute('block2:0')
        self.run.refresh()
        self.assertTrue(
            is_ready_to_process_data(
                self.pipeline,
                self.row('block3'),
                self.run.block_runs,
            )
        )
        self.execute('block3')
        self.execute('block3:0')
        self.execute('block3')
        self.assertTrue(self.run.all_blocks_completed(True))
        self.assertFalse(self.run.any_blocks_failed())

    def test_blocked_factory_does_not_call_a_success_completion_callable(self):
        self.row('block1').update(status=BlockRun.BlockRunStatus.FAILED)
        br = self.row('block2')
        br.update(status=BlockRun.BlockRunStatus.RUNNING, started_at=datetime.utcnow())
        called = []
        BlockExecutor(
            self.pipeline,
            'block2',
            block_run_id=br.id,
            execution_partition=self.run.execution_partition,
        ).execute(
            block_run_id=br.id,
            pipeline_run_id=self.run.id,
            on_complete=lambda uuid: called.append(uuid),
        )
        self.assertEqual(called, [])
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.UPSTREAM_FAILED)

    def test_actual_growing_producer_does_not_seal_after_completed_prefix(self):
        import threading
        import time

        from mage_ai.orchestration.db import db_connection

        published = Path(self.repo_path) / 'prefix-published'
        release = Path(self.repo_path) / 'release-producer'
        self.pipeline.get_block('block1').update_content(
            '@data_loader\ndef root(**kwargs):\n'
            '    import pandas as pd\n    import time\n    from pathlib import Path\n'
            '    yield pd.DataFrame({"value": [0]})\n'
            f'    Path({str(published)!r}).touch()\n'
            f'    while not Path({str(release)!r}).exists():\n        time.sleep(0.05)\n'
            '    yield pd.DataFrame({"value": [1]})\n'
        )
        # Keep this streaming-lifecycle fixture independent of Series serialization modes.
        self.pipeline.get_block('block2').update_content(
            '@transformer\ndef work(data, **kwargs):\n'
            '    assert len(data) == 1\n    return {"processed": True}\n'
        )
        self.run = create_pipeline_run_with_schedule(
            pipeline_uuid=self.pipeline.uuid,
            pipeline_schedule_settings={'allow_blocks_to_fail': True},
        )
        self.run.update(status=PipelineRun.PipelineRunStatus.RUNNING)
        run_id, root_id = self.run.id, self.row('block1').id
        errors = []

        def produce():
            try:
                run_block(run_id, root_id, {}, {}, schedule_after_complete=False)
            except Exception as error:
                errors.append(repr(error))
            finally:
                db_connection.session.remove()

        with patch.multiple(
            'mage_ai.settings.server',
            MEMORY_MANAGER_PANDAS_V2=True,
            MEMORY_MANAGER_POLARS_V2=True,
        ):
            thread = threading.Thread(target=produce)
            thread.start()
            try:
                deadline = time.monotonic() + 10
                while not published.exists() and thread.is_alive() and time.monotonic() < deadline:
                    time.sleep(0.05)
                self.assertTrue(published.exists(), errors)
                created = self.factory().execute_sync()
                self.assertEqual(len(created), 1)
                self.execute('block2:0')
                self.assertEqual(self.row('block2:0').status, BlockRun.BlockRunStatus.COMPLETED)
                self.assertFalse(self.factory().is_complete(allow_blocks_to_fail=True))
            finally:
                release.touch()
                thread.join(timeout=15)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            created = self.factory().execute_sync()
            self.assertEqual([br.block_uuid for br in created], ['block2:1'])
            self.execute('block2:1')
            self.assertTrue(self.factory().is_complete(allow_blocks_to_fail=True))

    def test_all_condition_skips_settle_without_inventing_failure(self):
        condition = Block.create('all_skip', 'conditional', self.repo_path, language='python')
        condition.update_content('@condition\ndef skip(*args, **kwargs):\n    return False\n')
        self.pipeline.add_block(condition, upstream_block_uuids=['block2'])
        self.generate()
        for index in range(3):
            self.execute(f'block2:{index}')
            self.assertEqual(
                self.row(f'block2:{index}').status, BlockRun.BlockRunStatus.CONDITION_FAILED
            )
        self.execute('block2')
        self.run.update_block_run_statuses(self.run.initial_block_runs)
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.COMPLETED)
        self.assertEqual(self.row('block3').status, BlockRun.BlockRunStatus.CONDITION_FAILED)
        self.assertTrue(self.run.all_blocks_completed(True))
        self.assertFalse(self.run.any_blocks_failed())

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

    def test_running_nonreduced_dependent_settles_when_all_upstream_clones_fail(self):
        from mage_ai.orchestration.db.models.dynamic.controller import (
            is_ready_to_process_data,
        )

        self.pipeline.get_block('block2').update_content(
            '@transformer\ndef work(data, **kwargs):\n    raise RuntimeError("all tables failed")\n'
        )
        self.generate()
        self.assertTrue(
            is_ready_to_process_data(
                self.pipeline,
                self.row('block3'),
                self.run.block_runs,
            )
        )
        self.execute('block3')
        self.assertEqual(self.row('block3').status, BlockRun.BlockRunStatus.RUNNING)
        self.assertIsNone(self.row('block3:0'))
        for index in range(3):
            with self.assertRaisesRegex(RuntimeError, 'all tables failed'):
                self.execute(f'block2:{index}')
        self.execute('block2')
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.COMPLETED)
        self.execute('block3')
        self.assertEqual(self.row('block3').status, BlockRun.BlockRunStatus.UPSTREAM_FAILED)
        self.assertIsNone(self.row('block3:0'))
        self.run.update_block_run_statuses(self.run.initial_block_runs)
        self.assertTrue(self.run.all_blocks_completed(True))
        PipelineScheduler(self.run).schedule()
        self.run.refresh()
        self.assertEqual(self.run.status, PipelineRun.PipelineRunStatus.FAILED)

    def test_running_nonreduced_dependent_settles_when_upstream_clones_are_skipped(self):
        condition = Block.create('all_skip', 'conditional', self.repo_path, language='python')
        condition.update_content('@condition\ndef skip(*args, **kwargs):\n    return False\n')
        self.pipeline.add_block(condition, upstream_block_uuids=['block2'])
        self.generate()
        self.execute('block3')
        self.assertEqual(self.row('block3').status, BlockRun.BlockRunStatus.RUNNING)
        for index in range(3):
            self.execute(f'block2:{index}')
            self.assertEqual(
                self.row(f'block2:{index}').status, BlockRun.BlockRunStatus.CONDITION_FAILED
            )
        self.execute('block2')
        self.execute('block3')
        self.assertEqual(self.row('block3').status, BlockRun.BlockRunStatus.CONDITION_FAILED)
        self.assertIsNone(self.row('block3:0'))
        PipelineScheduler(self.run).schedule()
        self.run.refresh()
        self.assertEqual(self.run.status, PipelineRun.PipelineRunStatus.COMPLETED)

    def test_running_nonreduced_dependent_keeps_healthy_output_after_sibling_failure(self):
        self.pipeline.get_block('block2').update_content(
            '@transformer\ndef work(data, **kwargs):\n'
            '    if data < 2:\n        raise RuntimeError("table failed")\n    return data\n'
        )
        self.generate()
        self.execute('block3')
        self.assertEqual(self.row('block3').status, BlockRun.BlockRunStatus.RUNNING)
        for index in range(2):
            with self.assertRaisesRegex(RuntimeError, 'table failed'):
                self.execute(f'block2:{index}')
        self.execute('block3')
        self.assertEqual(self.row('block3').status, BlockRun.BlockRunStatus.RUNNING)
        self.assertIsNone(self.row('block3:0'))
        self.execute('block2:2')
        self.execute('block2')
        self.execute('block3')
        self.assertIsNotNone(self.row('block3:0'))
        self.execute('block3:0')
        self.execute('block3')
        self.assertEqual(self.row('block3').status, BlockRun.BlockRunStatus.COMPLETED)
        PipelineScheduler(self.run).schedule()
        self.run.refresh()
        self.assertEqual(self.run.status, PipelineRun.PipelineRunStatus.FAILED)
