{% extends "data_loaders/default.jinja" %}
{% block imports %}
import re

import pandas as pd
import requests

from mage_ai.data_preparation.shared.secrets import get_secret_value
{{ super() -}}
{% endblock %}

{% block content %}
@data_loader
def load_primitive_result(*args, **kwargs):
    """Read one saved run. Retrying this block never starts a new run."""
    run_id = kwargs.get('primitive_run_id')
    version_id = kwargs.get('primitive_version_id')
    if not isinstance(run_id, str) or not re.fullmatch(r'run_[a-f0-9]{32}', run_id):
        raise ValueError('Set primitive_run_id to the saved run ID.')
    if not isinstance(version_id, str) or not re.fullmatch(r'ver_[a-f0-9]{32}', version_id):
        raise ValueError('Set primitive_version_id to the expected job version ID.')

    key = get_secret_value('primitive_read_key')
    if not key:
        raise ValueError('Set the primitive_read_key secret to a read-only project key.')
    response = requests.get(
        f'https://primitivesystems.dev/v1/runs/{run_id}',
        headers={'Authorization': f'Bearer {key}'},
        allow_redirects=False,
        timeout=10,
    )
    if response.status_code != 200:
        raise RuntimeError(f'Primitive returned HTTP {response.status_code}.')

    run = response.json()
    if (
        not isinstance(run, dict)
        or run.get('id') != run_id
        or run.get('versionId') != version_id
    ):
        raise ValueError('Unexpected run or job version.')
    if run.get('status') != 'succeeded' or not run.get('finishedAt'):
        raise ValueError('No final successful result. Check the run status before retrying.')

    # A summary is a single row. Batch jobs can return a list or {"rows": [...]}.
    rows = run.get('output')
    if isinstance(rows, dict):
        if set(rows) == {'rows'} and isinstance(rows['rows'], list):
            rows = rows['rows']
        else:
            rows = [rows]
    if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) and r for r in rows):
        raise ValueError('Expected a non-empty JSON object or list of records.')

    return pd.DataFrame(rows)
{% endblock %}
