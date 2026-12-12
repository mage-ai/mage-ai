from unittest import TestCase

import pandas as pd

from mage_ai.data_cleaner.analysis import charts
from mage_ai.data_cleaner.analysis.constants import (
    DATA_KEY_CORRELATION,
    DATA_KEY_SCATTER_PLOT,
    DATA_KEY_SCATTER_PLOT_LABELS,
)
from mage_ai.data_cleaner.data_cleaner import clean


class TestAnalysis(TestCase):
    def setUp(self):
        self.df = pd.DataFrame({
            'units': [1, 2, 3, 4],
            'revenue': [5, 10, 15, 20],
            'region': ['east', 'west', 'east', 'west'],
        })

    def test_correlation_excludes_categorical_columns(self):
        by_column = charts.build_correlation_data(self.df)

        self.assertEqual(set(by_column), {'units', 'revenue'})
        self.assertEqual(by_column['units'][0]['x'], [{'label': 'revenue'}])
        self.assertAlmostEqual(by_column['units'][0]['y'][0]['value'], 1.0)

    def test_scatter_samples_include_eligible_categories(self):
        overview = charts.build_overview_data(self.df, [], ['units', 'revenue'])

        self.assertEqual(overview[DATA_KEY_SCATTER_PLOT]['region'], [0, 1, 0, 1])
        self.assertEqual(overview[DATA_KEY_SCATTER_PLOT_LABELS]['region'], ['east', 'west'])

    def test_block_output_analysis_with_numeric_and_categorical_columns(self):
        result = clean(self.df, transform=False, verbose=False)
        _, overview = result['insights']

        self.assertEqual(result['statistics']['count'], 4)
        self.assertEqual(overview[DATA_KEY_SCATTER_PLOT]['revenue'], [5, 10, 15, 20])
        self.assertEqual(overview[DATA_KEY_SCATTER_PLOT]['region'], [0, 1, 0, 1])
        self.assertEqual(
            {item['feature']['uuid'] for item in overview[DATA_KEY_CORRELATION]},
            {'units', 'revenue'},
        )
