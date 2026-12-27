import csv
from io import StringIO
from unittest import TestCase
from unittest.mock import Mock

import polars as pl

from mage_ai.data_preparation.models.block.outputs import get_outputs_for_display_sync
from mage_ai.data_preparation.models.constants import DATAFRAME_SAMPLE_COUNT_PREVIEW
from mage_ai.data_preparation.models.variables.constants import VariableType


class BlockOutputTest(TestCase):
    def setUp(self):
        self.block = Mock(
            uuid='transform', configuration={}, is_dynamic_v2=False, upstream_blocks=[],
        )
        self.block.get_variables_by_block.return_value = ['output_0']
        self.block.output_variables.return_value = ['output_0']
        self.variable = self.block.get_variable_object.return_value
        self.variable.variable_type = VariableType.POLARS_DATAFRAME

    def download_csv(self):
        return get_outputs_for_display_sync(
            self.block,
            csv_lines_only=True,
            include_print_outputs=False,
            sample=False,
            variable_type=VariableType.DATAFRAME,
        )

    def test_download_polars_as_csv(self):
        values = ['a,b', 'two\nlines', 'café "quoted"'] + ['tail'] * DATAFRAME_SAMPLE_COUNT_PREVIEW
        self.variable.read_data.return_value = pl.DataFrame({'label': values})

        outputs = self.download_csv()
        self.assertEqual(len(outputs), 1)
        rows = csv.reader(StringIO('\n'.join(outputs[0]['table'])))
        self.assertEqual(list(rows), [['label']] + [[value] for value in values])
        self.block.get_analysis.assert_not_called()

    def test_empty_polars_frame_keeps_its_header(self):
        self.variable.read_data.return_value = pl.DataFrame(schema={'label': pl.String})
        self.assertEqual(self.download_csv(), [dict(table=['label'])])

    def test_csv_still_skips_non_dataframe_variables(self):
        self.variable.variable_type = VariableType.CUSTOM_OBJECT
        self.assertEqual(self.download_csv(), [])
        self.variable.read_data.assert_not_called()

    def test_dataframe_preview_filter_still_excludes_polars(self):
        outputs = get_outputs_for_display_sync(self.block, variable_type=VariableType.DATAFRAME)
        self.assertEqual(outputs, [])
        self.variable.read_data.assert_not_called()
