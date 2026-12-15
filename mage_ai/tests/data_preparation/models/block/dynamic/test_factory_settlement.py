import json
import os
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from mage_ai.cache.mem_lru import file_cache
from mage_ai.data_preparation.executors.block_executor import BlockExecutor
from mage_ai.data_preparation.executors.k8s_block_executor import K8sBlockExecutor
from mage_ai.data_preparation.models.block import Block
from mage_ai.data_preparation.models.block.dynamic.factory import (
    DynamicBlockFactory,
    build_counters,
)
from mage_ai.data_preparation.models.pipeline import Pipeline
from mage_ai.orchestration.db.models.schedules import BlockRun, PipelineRun
from mage_ai.orchestration.pipeline_scheduler import PipelineScheduler, run_block
from mage_ai.tests.data_preparation.models.block.dynamic.factory_settlement_test_base import (
    DynamicFactorySettlementTestBase,
)
from mage_ai.tests.factory import create_pipeline_run_with_schedule


class DynamicFactorySettlementTests(DynamicFactorySettlementTestBase):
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

    def test_k8s_factory_worker_completion_calls_success_once(self):
        self.check_k8s_factory_callback(complete_in_worker=True)

    def test_k8s_factory_launcher_completion_calls_success_once(self):
        self.check_k8s_factory_callback(complete_in_worker=False)

    def test_k8s_factory_executor_reuse_preserves_later_completion_callback(self):
        self.check_k8s_factory_callback(complete_in_worker=True, reuse=True)

    def check_k8s_factory_callback(self, complete_in_worker, reuse=False):
        if complete_in_worker:
            self.generate()
            self.complete_children()
        marker = Path(self.repo_path) / f'factory-completion-events-{self.pipeline.uuid}'
        self.addCleanup(marker.unlink, missing_ok=True)
        callback = Block.create(
            'completion_callback', 'callback', self.repo_path, language='python',
        )
        callback.configuration = {'dynamic': {'reduce_output_upstream': ['block2']}}
        callback.update_content(
            '@on_success\ndef callback(*args, **kwargs):\n'
            '    import json\n'
            '    from mage_ai.orchestration.db.models.schedules import BlockRun\n'
            '    row = BlockRun.query.filter(\n'
            '        BlockRun.pipeline_run_id == kwargs["pipeline_run"].id,\n'
            '        BlockRun.block_uuid == "block2",\n'
            '    ).populate_existing().one()\n'
            f'    with open({str(marker)!r}, "a") as output:\n'
            '        output.write(json.dumps({"status": row.status.value,\n'
            '            "index": kwargs.get("dynamic_block_index")}) + "\\n")\n'
        )
        self.pipeline.add_block(callback, upstream_block_uuids=['block2'])
        file_cache.pop(self.pipeline.config_path, None)
        self.pipeline = Pipeline.get(self.pipeline.uuid, repo_path=self.repo_path)
        executor = K8sBlockExecutor(
            self.pipeline, 'block2', block_run_id=self.row('block2').id,
            execution_partition=self.run.execution_partition,
        )

        def run_inner(command, k8s_config):
            context = {
                item['name']: item['value']
                for item in ((k8s_config.container_config or {}).get('env') or [])
                if isinstance(item, dict) and item['name'].startswith('_MAGE_DYNAMIC_FACTORY_')
            }
            with patch.dict(os.environ, context):
                BlockExecutor(
                    self.pipeline, 'block2', block_run_id=self.row('block2').id,
                    execution_partition=self.run.execution_partition,
                ).execute(block_run_id=self.row('block2').id, pipeline_run_id=self.run.id)
            if not complete_in_worker:
                self.complete_children()

        with patch('mage_ai.data_preparation.executors.k8s_block_executor.K8sJobManager') as jobs:
            jobs.return_value.run_job.side_effect = run_inner
            executor.execute(
                block_run_id=self.row('block2').id, pipeline_run_id=self.run.id,
                on_complete=PipelineScheduler(self.run).on_block_complete_without_schedule,
            )
            if reuse:
                complete_in_worker = False
                self.row('block2').update(status=BlockRun.BlockRunStatus.INITIAL)
                for index in range(3):
                    self.row(f'block2:{index}').update(status=BlockRun.BlockRunStatus.INITIAL)
                executor.execute(
                    block_run_id=self.row('block2').id, pipeline_run_id=self.run.id,
                    on_complete=PipelineScheduler(self.run).on_block_complete_without_schedule,
                )
        self.assertEqual(self.row('block2').status, BlockRun.BlockRunStatus.COMPLETED)
        events = [json.loads(line) for line in marker.read_text().splitlines()]
        completed = [e for e in events if e['status'] == 'completed' and e['index'] is None]
        self.assertEqual(len(completed), 2 if reuse else 1, events)

    def test_k8s_callback_delegation_preserves_other_blocks_and_failures(self):
        for uuid, callback in [('block1', 'on_success'), ('block2', 'on_failure')]:
            with self.subTest(block=uuid, callback=callback):
                executor = K8sBlockExecutor(
                    self.pipeline, uuid, block_run_id=self.row(uuid).id,
                    execution_partition=self.run.execution_partition,
                )
                with patch.object(
                    BlockExecutor, 'execute_callback', return_value='delegated',
                ) as run:
                    result = executor.execute_callback(callback, global_vars={})
                    self.assertEqual(result, 'delegated')
                run.assert_called_once_with(callback, global_vars={})

    def test_partial_producer_failure_does_not_create_child(self):
        self.pipeline.get_block('block1').update_content(
            '@data_loader\ndef root(**kwargs):\n'
            '    import pandas as pd\n    yield pd.DataFrame({"value": [0]})\n'
            '    raise RuntimeError("failed after published output")\n'
        )
        self.run = create_pipeline_run_with_schedule(
            pipeline_uuid=self.pipeline.uuid,
            pipeline_schedule_settings={'allow_blocks_to_fail': True},
        )
        self.run.update(status=PipelineRun.PipelineRunStatus.RUNNING)
        with patch.multiple(
            'mage_ai.settings.server', MEMORY_MANAGER_PANDAS_V2=True, MEMORY_MANAGER_POLARS_V2=True,
        ):
            with self.assertRaisesRegex(RuntimeError, 'failed after published output'):
                self.execute('block1')
            counters = build_counters(
                self.pipeline.get_block('block2'), self.run.execution_partition,
            )
            self.assertEqual(counters['block1'].item_count(), 1)
            self.row('block2').update(status=BlockRun.BlockRunStatus.RUNNING)
            self.assertEqual(self.factory().execute_sync(), [])
            self.assertIsNone(self.row('block2:0'))
