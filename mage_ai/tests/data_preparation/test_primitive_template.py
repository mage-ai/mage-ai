from unittest import TestCase
from unittest.mock import Mock, patch

from mage_ai.data_preparation.models.constants import BlockType
from mage_ai.data_preparation.templates.constants import TEMPLATES_BY_UUID
from mage_ai.data_preparation.templates.template import fetch_template_source


class PrimitiveTemplateTest(TestCase):
    def setUp(self):
        template = TEMPLATES_BY_UUID['Primitive run result']
        self.assertEqual(template['block_type'], BlockType.DATA_LOADER)
        source = fetch_template_source(
            BlockType.DATA_LOADER, {'template_path': template['path']}
        )
        self.block = {}
        exec(source, self.block)
        self.block['get_secret_value'] = Mock(return_value='test-key')
        self.config = dict(
            primitive_run_id='run_' + '1' * 32,
            primitive_version_id='ver_' + '2' * 32,
        )
        self.receipt = dict(
            id=self.config['primitive_run_id'],
            versionId=self.config['primitive_version_id'],
            status='succeeded',
            finishedAt='2026-01-02T00:00:00Z',
            output={'stockouts': 49415, 'trials': 100000},
        )

    def load(self):
        return self.block['load_primitive_result'](**self.config)

    @patch('requests.get')
    def test_load_summary_and_batch(self, get):
        get.return_value.status_code = 200
        get.return_value.json.return_value = self.receipt
        frame = self.load()
        self.block['test_output'](frame)
        self.assertEqual(frame.to_dict('records'), [self.receipt['output']])
        self.assertAlmostEqual((frame.stockouts / frame.trials).iloc[0], 0.49415)
        self.block['get_secret_value'].assert_called_once_with('primitive_read_key')
        get.assert_called_once_with(
            'https://primitivesystems.dev/v1/runs/' + self.receipt['id'],
            headers={'Authorization': 'Bearer test-key'},
            allow_redirects=False,
            timeout=10,
        )

        rows = [{'index': 0, 'stockouts': 17}, {'index': 1, 'stockouts': 0}]
        for output in (rows, {'rows': rows}):
            self.receipt['output'] = output
            self.assertEqual(self.load().to_dict('records'), rows)

    @patch('requests.get')
    def test_reject_incomplete_or_unrelated_results(self, get):
        get.return_value.status_code = 200
        for change in (
            dict(id='run_' + '3' * 32),
            dict(versionId='ver_' + '4' * 32),
            dict(status='running'),
            dict(status='failed'),
            dict(finishedAt=None),
            dict(output=None),
            dict(output={'rows': []}),
            dict(output=[1, 2]),
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                get.return_value.json.return_value = {**self.receipt, **change}
                self.load()
        get.return_value.status_code = 404
        with self.assertRaisesRegex(RuntimeError, '404'):
            self.load()

    @patch('requests.get')
    def test_required_configuration(self, get):
        self.block['get_secret_value'].return_value = None
        with self.assertRaisesRegex(ValueError, 'primitive_read_key'):
            self.load()
        self.config['primitive_version_id'] = self.config['primitive_run_id']
        with self.assertRaisesRegex(ValueError, 'primitive_version_id'):
            self.load()
        self.config['primitive_run_id'] = ''
        with self.assertRaisesRegex(ValueError, 'primitive_run_id'):
            self.load()
        get.assert_not_called()
