from pathlib import Path
from unittest.mock import patch

from sqlalchemy import event

from mage_ai.cache.mem_lru import file_cache
from mage_ai.data_preparation.models.block import Block
from mage_ai.data_preparation.models.block.dynamic.factory import DynamicBlockFactory
from mage_ai.orchestration.db import db_connection
from mage_ai.orchestration.db.models.schedules import BlockRun, PipelineRun
from mage_ai.tests.base_test import DBTestCase
from mage_ai.tests.factory import (
    create_pipeline_run_with_schedule,
    create_pipeline_with_dynamic_blocks,
)


class DynamicFactorySettlementEdgesTest(DBTestCase):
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

    def make_factory(self, second_count=3, replicated=False):
        pipeline = create_pipeline_with_dynamic_blocks(
            f'settlement edges {self.faker.uuid4()}',
            self.repo_path,
        )
        modes = [dict(type='stream', poll_interval=0)]
        root = pipeline.get_block('block1')
        root.configuration = dict(dynamic=dict(parent=True, modes=modes))
        Path(root.file_path).write_text(
            '@data_loader\ndef first_dimension(**kwargs):\n    return [[0, 1], [{}, {}]]\n'
        )
        upstream = root
        if replicated:
            upstream = Block.create(
                'first_dimension_replica',
                root.type,
                self.repo_path,
                language=root.language,
                replicated_block=root.uuid,
                configuration=dict(dynamic=dict(parent=True, modes=modes)),
            )
            pipeline.add_block(upstream)
        second = Block.create(
            'second_dimension',
            'data_loader',
            self.repo_path,
            language='python',
            configuration=dict(dynamic=dict(parent=True, modes=modes)),
        )
        pipeline.add_block(second)
        Path(second.file_path).write_text(
            '@data_loader\ndef second_dimension(**kwargs):\n'
            f'    return [list(range({second_count})), [{{}} for _ in range({second_count})]]\n'
        )
        worker = pipeline.get_block('block2')
        worker.configuration = dict(dynamic=dict(modes=modes))
        pipeline.update_block(worker, upstream_block_uuids=[upstream.uuid, second.uuid])
        pipeline.save()
        # Publish the finalized fixture graph before model code reloads it.
        file_cache.pop(pipeline.config_path, None)
        run = create_pipeline_run_with_schedule(
            pipeline_uuid=pipeline.uuid,
            pipeline_schedule_settings=dict(allow_blocks_to_fail=True),
        )
        run.update(status=PipelineRun.PipelineRunStatus.RUNNING)
        producer_rows = []
        for parent in [upstream, second]:
            parent.execute_sync(execution_partition=run.execution_partition, global_vars={})
            row = BlockRun.get(
                pipeline_run_id=run.id,
                block_uuid=parent.uuid_replicated if parent.replicated_block else parent.uuid,
            )
            self.assertIsNotNone(row)
            row.update(status=BlockRun.BlockRunStatus.COMPLETED)
            producer_rows.append(row)
        controller = BlockRun.get(pipeline_run_id=run.id, block_uuid=worker.uuid)
        factory = DynamicBlockFactory(
            worker,
            block_run_id=controller.id,
            execution_partition=run.execution_partition,
        )
        children = factory.execute_sync(execution_partition=run.execution_partition)
        self.assertEqual(len(children), 2 * second_count)
        self.assertEqual(
            {child.block_uuid for child in children},
            {f'block2:{index}' for index in range(2 * second_count)},
        )
        self.assertEqual(
            {child.metrics['dynamic_block_index'] for child in children},
            set(range(2 * second_count)),
        )
        return factory, run, producer_rows, children

    def finish_children(self, children):
        for child in children:
            child.update(status=BlockRun.BlockRunStatus.COMPLETED)

    def test_two_producers_settle_all_cartesian_obligations_without_erasing_failure(self):
        factory, _run, _parents, children = self.make_factory()
        self.finish_children(children)
        children[2].update(status=BlockRun.BlockRunStatus.FAILED)
        self.assertFalse(factory.is_complete())
        self.assertTrue(factory.is_complete(allow_blocks_to_fail=True))
        children[2].refresh()
        self.assertEqual(children[2].status, BlockRun.BlockRunStatus.FAILED)

    def test_two_producer_population_rejects_pending_and_missing_identity(self):
        factory, _run, _parents, children = self.make_factory()
        self.finish_children(children)
        children[3].update(status=BlockRun.BlockRunStatus.RUNNING)
        self.assertFalse(factory.is_complete(allow_blocks_to_fail=True))
        children[3].update(status=BlockRun.BlockRunStatus.COMPLETED)
        self.assertTrue(factory.is_complete(allow_blocks_to_fail=True))
        BlockRun.query.filter(BlockRun.id == children[3].id).delete(synchronize_session=False)
        db_connection.session.commit()
        self.assertFalse(factory.is_complete(allow_blocks_to_fail=True))

    def test_one_open_producer_prevents_cartesian_population_settlement(self):
        factory, _run, parents, children = self.make_factory()
        self.finish_children(children)
        parents[1].update(status=BlockRun.BlockRunStatus.RUNNING)
        self.assertFalse(factory.is_complete(allow_blocks_to_fail=True))
        parents[1].update(status=BlockRun.BlockRunStatus.COMPLETED)
        self.assertTrue(factory.is_complete(allow_blocks_to_fail=True))

    def test_replicated_producer_uses_its_persisted_alias_for_closure(self):
        factory, _run, parents, children = self.make_factory(replicated=True)
        self.assertEqual(parents[0].block_uuid, 'first_dimension_replica:block1')
        self.finish_children(children)
        self.assertTrue(factory.is_complete(allow_blocks_to_fail=True))
        parents[0].update(status=BlockRun.BlockRunStatus.RUNNING)
        self.assertFalse(factory.is_complete(allow_blocks_to_fail=True))
        parents[0].update(status=BlockRun.BlockRunStatus.COMPLETED)
        self.assertTrue(factory.is_complete(allow_blocks_to_fail=True))

    def test_settlement_query_count_stays_bounded_with_cartesian_population_growth(self):
        counts = []
        for second_count in [3, 12]:
            factory, _run, _parents, children = self.make_factory(second_count=second_count)
            self.finish_children(children)
            statements = []

            def record_query(
                _connection, _cursor, statement, _parameters, _context, _many,
                statements=statements,
            ):
                if statement.lstrip().upper().startswith('SELECT'):
                    statements.append(statement)

            engine = db_connection.session.bind
            event.listen(engine, 'before_cursor_execute', record_query)
            try:
                self.assertTrue(factory.is_complete(allow_blocks_to_fail=True))
            finally:
                event.remove(engine, 'before_cursor_execute', record_query)
            counts.append(len(statements))
        self.assertLessEqual(counts[0], 3)
        self.assertLessEqual(counts[1], 3)
        self.assertLessEqual(counts[1], counts[0] + 1)
