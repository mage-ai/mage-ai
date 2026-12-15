from pathlib import Path
from unittest.mock import patch

from mage_ai.cache.mem_lru import file_cache
from mage_ai.data_preparation.models.block.dynamic.factory import DynamicBlockFactory
from mage_ai.orchestration.db.models.schedules import BlockRun, PipelineRun
from mage_ai.orchestration.pipeline_scheduler import run_block
from mage_ai.tests.base_test import DBTestCase
from mage_ai.tests.factory import (
    create_pipeline_run_with_schedule,
    create_pipeline_with_dynamic_blocks,
)


class DynamicFactorySettlementTestBase(DBTestCase):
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
