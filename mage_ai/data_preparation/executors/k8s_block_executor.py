import copy
from typing import Dict

from jinja2 import Template

from mage_ai.data_preparation.executors.block_executor import BlockExecutor
from mage_ai.data_preparation.models.block.dynamic.factory import DynamicBlockFactory
from mage_ai.data_preparation.shared.utils import get_template_vars
from mage_ai.orchestration.db import safe_db_query
from mage_ai.orchestration.db.models.schedules import BlockRun
from mage_ai.services.k8s.config import K8sExecutorConfig
from mage_ai.services.k8s.constants import DEFAULT_NAMESPACE
from mage_ai.services.k8s.job_manager import JobManager as K8sJobManager
from mage_ai.settings.server import MAGE_CLUSTER_UUID
from mage_ai.shared.hash import merge_dict
from mage_ai.shared.utils import clean_name


class K8sBlockExecutor(BlockExecutor):
    RETRYABLE = False

    def __init__(
        self, pipeline, block_uuid: str, execution_partition: str = None,
        block_run_id: int = None, **kwargs,
    ):
        super().__init__(
            pipeline, block_uuid, execution_partition=execution_partition,
            block_run_id=block_run_id,
        )
        self._dynamic_factory_completed_in_worker = False
        self.executor_config_dict = self.pipeline.repo_config.k8s_executor_config or dict()
        if self.block.executor_config is not None:
            self.executor_config_dict = merge_dict(
                self.executor_config_dict,
                self.block.executor_config,
            )
        self.executor_config = K8sExecutorConfig.load(config=self.executor_config_dict)

    def _execute(
        self,
        block_run_id: int = None,
        global_vars: Dict = None,
        **kwargs,
    ) -> None:
        job_name_prefix = self._get_job_name_prefix(block_run_id)

        if self.executor_config.namespace:
            namespace = Template(self.executor_config.namespace).render(
                variables=lambda x: global_vars.get(x) if global_vars else None,
                **get_template_vars()
            )
        else:
            namespace = DEFAULT_NAMESPACE

        job_manager = K8sJobManager(
            job_name=f'{MAGE_CLUSTER_UUID}-{job_name_prefix}-block-{block_run_id}',
            logger=self.logger,
            logging_tags=kwargs.get('tags', dict()),
            namespace=namespace,
        )
        executor_config = self.executor_config
        if isinstance(self.block, DynamicBlockFactory) and self._dynamic_factory_started_at:
            executor_config = copy.copy(executor_config)
            config = executor_config.container_config or {}
            names = {'_MAGE_DYNAMIC_FACTORY_RUN_ID', '_MAGE_DYNAMIC_FACTORY_STARTED_AT'}
            env = [
                item for item in (config.get('env') or [])
                if (item.get('name') if isinstance(item, dict) else item.name) not in names
            ]
            env.extend([
                {'name': '_MAGE_DYNAMIC_FACTORY_RUN_ID', 'value': str(block_run_id)},
                {
                    'name': '_MAGE_DYNAMIC_FACTORY_STARTED_AT',
                    'value': self._dynamic_factory_started_at.isoformat(),
                },
            ])
            executor_config.container_config = {**config, 'env': env}
        cmd = self._run_commands(
            block_run_id=block_run_id,
            global_vars=global_vars,
            **kwargs
        )
        self._dynamic_factory_completed_in_worker = False
        job_manager.run_job(
            cmd,
            k8s_config=executor_config,
        )

        if isinstance(self.block, DynamicBlockFactory) and self.block_run is not None:
            self.block_run.refresh()
            self._dynamic_factory_completed_in_worker = (
                self.block_run.status == BlockRun.BlockRunStatus.COMPLETED
            )

    def execute_callback(self, callback: str, *args, **kwargs):
        if callback == 'on_success' and isinstance(self.block, DynamicBlockFactory):
            if self.block_run:
                self.block_run.refresh()
            # A pending worker leaves settlement to the launcher. A completed worker
            # has already run its callback, so only the former needs another event.
            if self._dynamic_factory_completed_in_worker or (
                not self.block_run
                or self.block_run.status != BlockRun.BlockRunStatus.COMPLETED
            ):
                return
        return super().execute_callback(callback, *args, **kwargs)

    @safe_db_query
    def _get_job_name_prefix(
        self,
        block_run_id,
    ):
        if not self.executor_config.job_name_prefix:
            job_name_prefix = 'data-prep'
        else:
            job_name_prefix = self.executor_config.job_name_prefix
        if not block_run_id:
            return job_name_prefix

        if '{trigger_name}' in job_name_prefix:
            block_run = BlockRun.query.get(block_run_id)
            trigger = block_run.pipeline_run.pipeline_schedule
            job_name_prefix = job_name_prefix.format(
                trigger_name=clean_name(trigger.name).replace('_', '-'))

        return job_name_prefix
