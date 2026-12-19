import io
import json
from contextlib import redirect_stdout
from unittest import TestCase
from unittest.mock import patch

from mage_integrations.sources.tensorust_research import TensorustResearch

CONFIG = dict(product='linkedin-jobs', keywords='data analyst', location='London')


def sample(product, records):
    return {
        'items': records,
        'sample_status': {
            'id': 'snapshot',
            'item_count': len(records),
            'product': product,
            'cap_reached': False,
        },
    }


@patch('mage_integrations.sources.tensorust_research.requests.get')
class TestTensorustResearch(TestCase):
    def test_full_table_sync(self, get):
        source = TensorustResearch(config={**CONFIG, 'target': 'ignored', 'token': 'ignored'})
        catalog = source.discover()
        for stream in catalog.streams:
            self.assertEqual(stream.key_properties, ['id'])
            self.assertEqual(stream.replication_method, 'FULL_TABLE')
            for entry in stream.metadata:
                entry['metadata']['selected'] = True

        get.return_value.status_code = 200
        get.return_value.json.return_value = sample(
            CONFIG['product'], [{'id': 'linkedin:12345', 'sample_id': 'snapshot'}],
        )
        output = io.StringIO()
        with redirect_stdout(output):
            source.sync(catalog)
        get.assert_called_once_with(
            'https://tools.tensorust.com/research-feeds/linkedin-jobs',
            params=dict(format='json', channel='mage', keywords='data analyst', location='London'),
            timeout=30,
            allow_redirects=False,
        )
        messages = [json.loads(line) for line in output.getvalue().splitlines()]
        records = {m['stream']: m['record'] for m in messages if m['type'] == 'RECORD'}
        self.assertEqual(records['research_items']['sample_id'], records['sample_status']['id'])

        # A later run must not return the previous sample.
        source.config = dict(product='instagram-posts', target='example')
        get.return_value.json.return_value = sample('instagram-posts', [])
        output = io.StringIO()
        with redirect_stdout(output):
            source.sync(catalog)
        self.assertEqual(get.call_count, 2)
        self.assertEqual(get.call_args.kwargs['params'], dict(
            format='json', channel='mage', target='example',
        ))
        messages = [json.loads(line) for line in output.getvalue().splitlines()]
        records = [m['record'] for m in messages if m['type'] == 'RECORD']
        self.assertEqual([r['item_count'] for r in records], [0])

    def test_invalid_input(self, get):
        for config in (
            TensorustResearch.templates()['config'],
            dict(product='linkedin-jobs', keywords='analyst'),
            dict(product='instagram-posts', target='https://example.org'),
            dict(product='other'),
        ):
            with self.assertRaises(ValueError):
                TensorustResearch(config=config).test_connection()
        get.assert_not_called()

    def test_failed_lookup(self, get):
        source = TensorustResearch(config=CONFIG)
        get.return_value.status_code = 503
        with self.assertRaisesRegex(RuntimeError, 'HTTP 503'):
            source.test_connection()
        get.return_value.status_code = 200
        get.return_value.json.return_value = sample(CONFIG['product'], [{'id': 'no-sample-id'}])
        with self.assertRaisesRegex(ValueError, 'mismatched'):
            source.test_connection()
