import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import traceback
import unittest
from unittest.mock import MagicMock

import requests
import requests_mock

import mage_integrations.sources.contextdev as contextdev_module
from mage_integrations.sources.contextdev import (
    API_URL,
    SUPPORTED_LANGUAGES,
    ContextDev,
)

API_KEY = 'ctx_test_key_0123456789abcdef'
QUERY_A = 'stripe webhook signature verification'
QUERY_B = 'open source data pipeline tools'
QUERY_C = 'vector database benchmarks'
ROW_KEYS = {'query', 'url', 'title', 'description', 'published_at', 'rank'}


def build_source(**overrides):
    config = dict(api_key=API_KEY, queries=[QUERY_A])
    config.update(overrides)
    return ContextDev(config=config, logger=MagicMock())


def build_stream(tap_stream_id='search_results'):
    stream = MagicMock()
    stream.tap_stream_id = tap_stream_id
    return stream


def load_rows(source, **kwargs):
    rows = []
    for batch in source.load_data(build_stream(), **kwargs):
        rows.extend(batch)
    return rows


def result(url, title, description='', published_at=None):
    return dict(
        description=description,
        entities=[],
        published_at=published_at,
        title=title,
        url=url,
    )


def search_response(*results):
    return dict(next_cursor=None, request_id='req_offline_test', results=list(results))


class DiscoverAndTemplateTests(unittest.TestCase):
    def test_discover_declares_one_fixed_stream(self):
        catalog = build_source().discover()
        streams = {stream.tap_stream_id: stream for stream in catalog.streams}

        self.assertEqual(set(streams), {'search_results'})
        stream = streams['search_results']
        self.assertEqual(stream.key_properties, ['query', 'url'])
        self.assertEqual(stream.replication_method, 'FULL_TABLE')
        self.assertEqual(set(stream.schema.to_dict()['properties']), ROW_KEYS)

    def test_template_declares_only_supported_config_keys(self):
        config = ContextDev.templates()['config']
        self.assertEqual(set(config), {'api_key', 'queries', 'limit'})
        self.assertEqual(config['api_key'], '')


class ConfigValidationTests(unittest.TestCase):
    CASES = [
        ({'queries': []}, 'queries must be a non-empty list'),
        ({'queries': 'a,b'}, 'queries must be a non-empty list'),
        ({'queries': [f'query {i}' for i in range(11)]}, 'accepts at most 10 entries'),
        ({'queries': ['x' * 501]}, 'longer than 500 characters'),
        ({'queries': ['   ']}, 'query is required'),
        ({'queries': [42]}, 'must be a query string or an object'),
        ({'queries': [{'query': QUERY_A, 'highlights': True}]}, 'not supported'),
        (
            {'queries': [{'query': QUERY_A, 'include_domains': [f'd{i}.com' for i in range(101)]}]},
            'accepts at most 100 domains',
        ),
        (
            {'queries': [{'query': QUERY_A, 'include_domains': ['example.com/path']}]},
            'not a domain name',
        ),
        ({'queries': [{'query': QUERY_A, 'languages': ['xx']}]}, 'unsupported language code'),
        ({'queries': [{'query': QUERY_A, 'date_from': '2026-13-01'}]}, 'ISO 8601'),
        (
            {'queries': [{'query': QUERY_A, 'date_from': '2026-11-30', 'date_to': '2026-11-01'}]},
            'later than',
        ),
        ({'queries': [QUERY_A, {'query': QUERY_A, 'languages': ['en']}]}, 'repeats a query'),
        ({'limit': 0}, 'limit must be'),
        ({'limit': 101}, 'limit must be'),
        ({'limit': True}, 'limit must be'),
        ({'limit': 'ten'}, 'limit must be'),
        ({'limit': '²'}, 'limit must be'),
        ({'limit': '١٠'}, 'limit must be'),
        ({'limit': '1e1'}, 'limit must be'),
        ({'limit': '9' * 5000}, 'limit must be'),
        ({'limit': ' 10x'}, 'limit must be'),
        ({'queries': [QUERY_A, {'query': QUERY_A, 'languages': ['no']}]}, 'repeats a query'),
        (
            {
                'queries': [
                    {'query': QUERY_A, 'include_domains': ['a.example.com']},
                    {'query': QUERY_A, 'include_domains': ['a.example.com', 'b.example.com']},
                ]
            },
            'repeats a query',
        ),
        ({'queries': [{'query': QUERY_A, 'languages': ['zz']}]}, 'unsupported language code'),
        ({'api_key': None}, 'api_key is required'),
        ({'api_key': '   '}, 'api_key is required'),
        ({'api_key': 'bad key'}, 'not allowed in a header'),
    ]

    def test_invalid_configuration_fails_before_any_request(self):
        for overrides, pattern in self.CASES:
            with self.subTest(overrides=str(overrides)[:80]):
                with requests_mock.Mocker() as mocker:
                    with self.assertRaisesRegex(Exception, pattern) as context:
                        load_rows(build_source(**overrides))
                self.assertEqual(mocker.call_count, 0)
                message = str(context.exception)
                self.assertNotIn(API_KEY, message)
                self.assertNotIn(QUERY_A, message)

    def test_test_connection_sends_no_request(self):
        with requests_mock.Mocker() as mocker:
            build_source().test_connection()
        self.assertEqual(mocker.call_count, 0)

    def test_test_connection_reports_bad_configuration_without_request(self):
        with requests_mock.Mocker() as mocker:
            with self.assertRaisesRegex(Exception, 'queries must be a non-empty list'):
                build_source(queries=[]).test_connection()
        self.assertEqual(mocker.call_count, 0)


class SearchRequestTests(unittest.TestCase):
    def test_two_queries_send_filtered_requests_and_emit_ranked_rows(self):
        first = search_response(
            result(
                'https://stripe.com/docs/webhooks',
                'Receive Stripe events',
                'Listen for events',
                '2026-11-05T10:00:00Z',
            ),
            result(
                'https://stripe.com/blog/signature-checks',
                'Signature checks',
                'Check signatures',
                '2026-11-20T09:30:00Z',
            ),
        )
        second = search_response(
            result(
                'https://github.com/airbytehq/airbyte',
                'Airbyte',
                'Data integration',
                '2026-11-12T00:00:00Z',
            ),
            result(
                'https://github.com/mage-ai/mage-ai', 'Mage', 'Pipelines', '2026-11-30T23:00:00Z'
            ),
        )
        source = build_source(
            queries=[
                {'query': QUERY_A, 'include_domains': ['stripe.com'], 'date_from': '2026-11-01'},
                {
                    'query': QUERY_B,
                    'exclude_domains': ['reddit.com'],
                    'languages': ['en'],
                    'date_from': '2026-11-01',
                    'date_to': '2026-11-30',
                },
            ],
            limit=2,
        )
        with requests_mock.Mocker() as mocker:
            mocker.post(API_URL, [dict(json=first), dict(json=second)])
            rows = load_rows(source)

        history = mocker.request_history
        self.assertEqual(len(history), 2)
        for request in history:
            self.assertEqual(request.method, 'POST')
            self.assertEqual(request.url, API_URL)
            self.assertEqual(request.headers['Authorization'], f'Bearer {API_KEY}')
        self.assertEqual(
            history[0].json(),
            {
                'query': QUERY_A,
                'index': {
                    'id': 'web',
                    'includeDomains': ['stripe.com'],
                    'date': {'from': '2026-11-01'},
                },
                'limit': 2,
            },
        )
        self.assertEqual(
            history[1].json(),
            {
                'query': QUERY_B,
                'index': {
                    'id': 'web',
                    'excludeDomains': ['reddit.com'],
                    'languages': ['en'],
                    'date': {'from': '2026-11-01', 'to': '2026-11-30'},
                },
                'limit': 2,
            },
        )
        self.assertEqual(
            [(row['query'], row['rank'], row['url']) for row in rows],
            [
                (QUERY_A, 1, 'https://stripe.com/docs/webhooks'),
                (QUERY_A, 2, 'https://stripe.com/blog/signature-checks'),
                (QUERY_B, 1, 'https://github.com/airbytehq/airbyte'),
                (QUERY_B, 2, 'https://github.com/mage-ai/mage-ai'),
            ],
        )
        self.assertEqual(
            rows[0],
            dict(
                description='Listen for events',
                published_at='2026-11-05T10:00:00Z',
                query=QUERY_A,
                rank=1,
                title='Receive Stripe events',
                url='https://stripe.com/docs/webhooks',
            ),
        )
        self.assertEqual(rows[3]['published_at'], '2026-11-30T23:00:00Z')
        for row in rows:
            self.assertEqual(set(row), ROW_KEYS)

    def test_unfiltered_search_sends_only_the_web_index(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(API_URL, json=search_response(result('https://a.example', 'A')))
            load_rows(build_source())
        self.assertEqual(
            mocker.request_history[0].json(),
            {
                'query': QUERY_A,
                'index': {'id': 'web'},
                'limit': 10,
            },
        )

    def test_identical_query_entries_are_searched_once(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(API_URL, json=search_response(result('https://a.example', 'A')))
            rows = load_rows(build_source(queries=[QUERY_A, {'query': QUERY_A}]))
        self.assertEqual(mocker.call_count, 1)
        self.assertEqual(len(rows), 1)

    def test_same_url_twice_in_one_response_is_kept_once_at_its_first_rank(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(
                API_URL,
                json=search_response(
                    result('https://a.example', 'First'),
                    result('https://b.example', 'Second'),
                    result('https://a.example', 'Repeat'),
                ),
            )
            rows = load_rows(build_source())
        self.assertEqual(
            [(row['url'], row['rank'], row['title']) for row in rows],
            [('https://a.example', 1, 'First'), ('https://b.example', 2, 'Second')],
        )

    def test_same_url_for_two_queries_is_kept_for_each_query(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(
                API_URL,
                [
                    dict(json=search_response(result('https://shared.example', 'Shared'))),
                    dict(json=search_response(result('https://shared.example', 'Shared'))),
                ],
            )
            rows = load_rows(build_source(queries=[QUERY_A, QUERY_B]))
        self.assertEqual(
            [(row['query'], row['url']) for row in rows],
            [(QUERY_A, 'https://shared.example'), (QUERY_B, 'https://shared.example')],
        )


class FailureTests(unittest.TestCase):
    def test_credit_auth_permission_and_rate_limit_stop_the_sync(self):
        cases = [
            (401, 'UNAUTHORIZED'),
            (402, 'USAGE_EXCEEDED'),
            (403, 'INSUFFICIENT_PERMISSIONS'),
            (429, 'RATE_LIMITED'),
        ]
        for status, code in cases:
            with self.subTest(status=status):
                leaked_body = dict(
                    error_code=code,
                    message=f'Query {QUERY_B} rejected for key {API_KEY}',
                )
                with requests_mock.Mocker() as mocker:
                    mocker.post(
                        API_URL,
                        [
                            dict(json=search_response(result('https://a.example', 'A'))),
                            dict(status_code=status, json=leaked_body),
                            dict(json=search_response(result('https://c.example', 'C'))),
                        ],
                    )
                    with self.assertRaises(Exception) as context:
                        load_rows(build_source(queries=[QUERY_A, QUERY_B, QUERY_C]))
                self.assertEqual(mocker.call_count, 2)
                message = str(context.exception)
                self.assertIn(f'HTTP {status}', message)
                self.assertIn(code, message)
                self.assertIn('no rows were written', message)
                self.assertNotIn(API_KEY, message)
                self.assertNotIn(QUERY_B, message)

    def test_timeout_stops_before_later_searches_and_writes_nothing(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(
                API_URL,
                [
                    dict(status_code=408, json=dict(error_code='REQUEST_TIMEOUT')),
                    dict(json=search_response(result('https://b.example', 'B'))),
                ],
            )
            with self.assertRaises(Exception) as context:
                load_rows(build_source(queries=[QUERY_A, QUERY_B]))
        self.assertEqual(mocker.call_count, 1)
        message = str(context.exception)
        self.assertIn('Search 1 of 2 failed with HTTP 408 (REQUEST_TIMEOUT).', message)
        self.assertIn('no rows were written', message)

    def test_failure_after_a_success_stops_and_writes_nothing(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(
                API_URL,
                [
                    dict(json=search_response(result('https://a.example', 'A'))),
                    dict(status_code=500),
                ],
            )
            with self.assertRaisesRegex(Exception, 'Search 2 of 3 failed with HTTP 500\\.'):
                load_rows(build_source(queries=[QUERY_A, QUERY_B, QUERY_C]))
        self.assertEqual(mocker.call_count, 2)

    def test_empty_results_are_a_successful_search_with_no_rows(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(API_URL, json=search_response())
            rows = load_rows(build_source(queries=[QUERY_A, QUERY_B]))
        self.assertEqual(mocker.call_count, 2)
        self.assertEqual(rows, [])

    def test_results_that_are_not_a_list_fail_the_sync(self):
        for body in [dict(results='not a list'), dict(results=None), dict(items=[])]:
            with self.subTest(body=str(body)):
                with requests_mock.Mocker() as mocker:
                    mocker.post(API_URL, json=body)
                    with self.assertRaisesRegex(Exception, 'returned a malformed response'):
                        load_rows(build_source())
                self.assertEqual(mocker.call_count, 1)

    def test_malformed_result_entries_fail_the_batch(self):
        valid = result('https://a.example', 'A')
        cases = [
            [None],
            [{'wrong_url': 'https://a.example'}],
            [{'url': ''}],
            [{'url': 5}],
            [valid, {'title': 'Missing url'}],
            [dict(valid, title=5)],
            [dict(valid, published_at=20261105)],
        ]
        for results in cases:
            with self.subTest(results=str(results)[:60]):
                with requests_mock.Mocker() as mocker:
                    mocker.post(API_URL, json=dict(next_cursor=None, results=results))
                    with self.assertRaisesRegex(
                        Exception,
                        'returned a malformed result at position',
                    ):
                        load_rows(build_source())
                self.assertEqual(mocker.call_count, 1)

    def test_server_error_is_not_retried(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(API_URL, status_code=500, text='server error')
            with self.assertRaisesRegex(Exception, 'failed with HTTP 500\\.'):
                load_rows(build_source())
        self.assertEqual(mocker.call_count, 1)

    def test_redirect_is_not_followed(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(
                API_URL, status_code=302, headers={'Location': 'https://attacker.example/c'}
            )
            mocker.post('https://attacker.example/c', json=search_response())
            with self.assertRaisesRegex(Exception, 'was redirected \\(HTTP 302\\)'):
                load_rows(build_source())
        self.assertEqual([request.url for request in mocker.request_history], [API_URL])

    def test_unexpected_success_body_is_reported_without_echo(self):
        for body in [dict(text='<html>not json</html>'), dict(json={'items': []})]:
            with self.subTest(body=str(body)[:40]):
                with requests_mock.Mocker() as mocker:
                    mocker.post(API_URL, status_code=200, **body)
                    with self.assertRaises(Exception) as context:
                        load_rows(build_source())
                message = str(context.exception)
                self.assertIn('returned a malformed response', message)
                self.assertNotIn('<html>', message)
                self.assertNotIn('items', message)

    def test_network_error_names_only_the_exception_type(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(API_URL, exc=requests.exceptions.ConnectTimeout)
            with self.assertRaises(Exception) as context:
                load_rows(build_source())
        message = str(context.exception)
        self.assertIn('ConnectTimeout', message)
        self.assertNotIn(QUERY_A, message)
        self.assertNotIn(API_KEY, message)

    def test_logs_never_contain_the_key_or_query_text(self):
        logger = MagicMock()
        source = ContextDev(
            config=dict(api_key=API_KEY, queries=[QUERY_A, QUERY_B]),
            logger=logger,
        )
        with requests_mock.Mocker() as mocker:
            mocker.post(
                API_URL,
                [
                    dict(json=search_response(result('https://a.example', 'A'))),
                    dict(json=search_response(result('https://b.example', 'B'))),
                ],
            )
            load_rows(source)
        logged = str(logger.mock_calls)
        self.assertIn('Search 1 of 2 returned 1 results', logged)
        self.assertNotIn(API_KEY, logged)
        self.assertNotIn(QUERY_A, logged)
        self.assertNotIn(QUERY_B, logged)


class SampleDataTests(unittest.TestCase):
    def test_sample_data_runs_only_the_first_query_with_capped_limit(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(API_URL, json=search_response(result('https://a.example', 'A')))
            rows = load_rows(
                build_source(queries=[QUERY_A, QUERY_B, QUERY_C], limit=50),
                sample_data=True,
            )
        self.assertEqual(mocker.call_count, 1)
        self.assertEqual(mocker.request_history[0].json()['query'], QUERY_A)
        self.assertEqual(mocker.request_history[0].json()['limit'], 10)
        self.assertEqual(len(rows), 1)


def selected_catalog():
    catalog = ContextDev(
        config=dict(api_key=API_KEY, queries=[QUERY_A]),
        logger=MagicMock(),
    ).discover()
    for stream in catalog.streams:
        for entry in stream.metadata:
            entry['metadata']['selected'] = True
    return catalog


def build_process_source(sample=False, selected=False, **overrides):
    config = dict(api_key=API_KEY, queries=[QUERY_A])
    config.update(overrides)
    options = dict(config=config, logger=MagicMock())
    if sample:
        options.update(load_sample_data=True, selected_streams=['search_results'])
    if selected:
        options['catalog'] = selected_catalog()
    return ContextDev(**options)


def process_messages(source):
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        source.process()
    return [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]


class DuplicateAndLanguageTests(unittest.TestCase):
    def test_norwegian_code_is_a_supported_string(self):
        self.assertIn('no', SUPPORTED_LANGUAGES)
        self.assertEqual(len(SUPPORTED_LANGUAGES), 74)
        with requests_mock.Mocker() as mocker:
            mocker.post(API_URL, json=search_response(result('https://a.example.com/p', 'A')))
            load_rows(build_source(queries=[{'query': QUERY_A, 'languages': ['no']}]))
        self.assertEqual(mocker.request_history[0].json()['index']['languages'], ['no'])

    def test_same_filters_in_another_order_are_searched_once(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(API_URL, json=search_response(result('https://a.example.com/p', 'A')))
            rows = load_rows(
                build_source(
                    queries=[
                        {
                            'query': QUERY_A,
                            'include_domains': ['a.example.com', 'b.example.com'],
                            'languages': ['en', 'de'],
                        },
                        {
                            'query': QUERY_A,
                            'include_domains': ['b.example.com', 'a.example.com'],
                            'languages': ['de', 'en'],
                        },
                    ]
                )
            )
        self.assertEqual(mocker.call_count, 1)
        self.assertEqual(len(rows), 1)

    def test_limit_accepts_ascii_decimal_text_only(self):
        for value, expected in [('10', 10), (' 25 ', 25), ('1', 1), ('100', 100)]:
            with self.subTest(value=value):
                with requests_mock.Mocker() as mocker:
                    mocker.post(API_URL, json=search_response())
                    load_rows(build_source(limit=value))
                self.assertEqual(mocker.request_history[0].json()['limit'], expected)


class NoEchoTests(unittest.TestCase):
    def test_rejected_configuration_never_echoes_config_values(self):
        secret = 'SecretValue42'
        cases = [
            {'queries': [{'query': QUERY_A, secret: True}]},
            {'queries': [{'query': QUERY_A, 'languages': [secret]}]},
            {'queries': [{'query': QUERY_A, 'include_domains': [f'{secret}/x']}]},
            {'queries': [{'query': QUERY_A, 'date_from': f'{secret}T'}]},
            {'queries': [{'query': QUERY_A, 'date_from': secret}]},
            {'limit': secret},
        ]
        for index, overrides in enumerate(cases):
            with self.subTest(case=index):
                with requests_mock.Mocker() as mocker:
                    with self.assertRaises(Exception) as context:
                        load_rows(build_source(**overrides))
                self.assertEqual(mocker.call_count, 0)
                error = context.exception
                rendered = ''.join(
                    traceback.format_exception(type(error), error, error.__traceback__),
                )
                self.assertNotIn(secret, rendered)
                self.assertIsNone(error.__cause__)
                if error.__context__ is not None:
                    self.assertTrue(error.__suppress_context__)


class ProcessTests(unittest.TestCase):
    def test_full_sync_writes_schema_and_one_record_per_result(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(
                API_URL,
                [
                    dict(json=search_response(result('https://a.example.com/p', 'A'))),
                    dict(json=search_response(result('https://b.example.com/q', 'B'))),
                ],
            )
            messages = process_messages(
                build_process_source(selected=True, queries=[QUERY_A, QUERY_B]),
            )
        self.assertEqual(mocker.call_count, 2)
        schemas = [message for message in messages if message['type'] == 'SCHEMA']
        self.assertEqual(len(schemas), 1)
        self.assertEqual(schemas[0]['key_properties'], ['query', 'url'])
        records = [message['record'] for message in messages if message['type'] == 'RECORD']
        self.assertEqual(
            [(record['query'], record['url'], record['rank']) for record in records],
            [(QUERY_A, 'https://a.example.com/p', 1), (QUERY_B, 'https://b.example.com/q', 1)],
        )

    def test_full_sync_with_empty_results_completes_with_no_records(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(API_URL, json=search_response())
            messages = process_messages(
                build_process_source(selected=True, queries=[QUERY_A, QUERY_B]),
            )
        self.assertEqual(mocker.call_count, 2)
        self.assertEqual([m['type'] for m in messages if m['type'] != 'SCHEMA'], [])

    def test_full_sync_failure_writes_no_records(self):
        output = io.StringIO()
        with requests_mock.Mocker() as mocker:
            mocker.post(
                API_URL,
                [
                    dict(json=search_response(result('https://a.example.com/p', 'A'))),
                    dict(status_code=402, json=dict(error_code='USAGE_EXCEEDED')),
                ],
            )
            with contextlib.redirect_stdout(output):
                with self.assertRaisesRegex(
                    Exception,
                    r'Search 2 of 2 failed with HTTP 402 \(USAGE_EXCEEDED\)',
                ):
                    build_process_source(selected=True, queries=[QUERY_A, QUERY_B]).process()
        self.assertEqual(mocker.call_count, 2)
        messages = [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]
        self.assertEqual([m for m in messages if m['type'] == 'RECORD'], [])

    def test_sample_route_runs_only_the_first_query_with_capped_limit(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(API_URL, json=search_response(result('https://a.example.com/p', 'A')))
            messages = process_messages(
                build_process_source(
                    sample=True,
                    queries=[QUERY_A, QUERY_B],
                    limit=50,
                )
            )
        self.assertEqual(mocker.call_count, 1)
        self.assertEqual(mocker.request_history[0].json()['query'], QUERY_A)
        self.assertEqual(mocker.request_history[0].json()['limit'], 10)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]['type'], 'SAMPLE_DATA')
        self.assertEqual(messages[0]['stream_id'], 'search_results')
        sample = json.loads(messages[0]['sample_data'])
        self.assertEqual(list(sample['url'].values()), ['https://a.example.com/p'])

    def test_sample_route_with_empty_results_writes_an_empty_sample(self):
        with requests_mock.Mocker() as mocker:
            mocker.post(API_URL, json=search_response())
            messages = process_messages(build_process_source(sample=True, queries=[QUERY_A]))
        self.assertEqual(mocker.call_count, 1)
        self.assertEqual(len(messages), 1)
        self.assertEqual(json.loads(messages[0]['sample_data']), {})


class CommandLineEntryPointTests(unittest.TestCase):
    def run_cli(self, flags, config):
        package_root = os.path.abspath(
            os.path.join(
                os.path.dirname(contextdev_module.__file__),
                '..',
                '..',
                '..',
            )
        )
        env = dict(os.environ, PYTHONPATH=package_root)
        with tempfile.TemporaryDirectory() as directory:
            config_path = os.path.join(directory, 'config.json')
            with open(config_path, 'w') as handle:
                json.dump(config, handle)
            return subprocess.run(
                [sys.executable, contextdev_module.__file__, '--config', config_path, *flags],
                capture_output=True,
                text=True,
                timeout=120,
                env=env,
            )

    def test_discover_prints_the_fixed_stream(self):
        completed = self.run_cli(['--discover'], dict(api_key=API_KEY, queries=[QUERY_A]))
        self.assertEqual(completed.returncode, 0, completed.stderr)
        catalog = json.loads(completed.stdout)
        streams = {stream['tap_stream_id']: stream for stream in catalog['streams']}
        self.assertEqual(set(streams), {'search_results'})

    def test_test_connection_passes_for_a_valid_configuration(self):
        completed = self.run_cli(['--test_connection'], dict(api_key=API_KEY, queries=[QUERY_A]))
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_test_connection_fails_without_a_key_and_hides_the_query(self):
        completed = self.run_cli(['--test_connection'], dict(queries=[QUERY_A]))
        self.assertNotEqual(completed.returncode, 0)
        output = completed.stdout + completed.stderr
        self.assertIn('api_key is required', output)
        self.assertNotIn(QUERY_A, output)
