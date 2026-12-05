from mage_ai.shared.enum import StrEnum

DBT_DIRECTORY_NAME = 'dbt'

# Env var that skips `dbt deps` before every dbt block run. Used by
# deployments that install dbt packages into the image at build time.
SKIP_DBT_DEPS_ENV_VAR = 'MAGE_DBT_SKIP_DEPS'

SQL_SERVER_ADAPTER_NAME = 'SQLServerAdapter'
SYNAPSE_ADAPTER_NAME = 'SynapseAdapter'
FABRIC_ADAPTER_NAME = 'FabricAdapter'

SKIP_LIMIT_ADAPTER_NAMES = [
    FABRIC_ADAPTER_NAME,
    SQL_SERVER_ADAPTER_NAME,
    SYNAPSE_ADAPTER_NAME,
]


class Flag(StrEnum):
    PROFILES_DIR = 'profiles-dir'
    PROJECT_DIR = 'project-dir'


class LogLevel(StrEnum):
    DEBUG = 'debug'
    INFO = 'info'
    WARN = 'warn'
    ERROR = 'error'
