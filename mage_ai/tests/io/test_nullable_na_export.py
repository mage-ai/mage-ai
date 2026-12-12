import io
import sys
import types
import unittest
from unittest.mock import MagicMock

import duckdb
import numpy as np
import pandas as pd

from mage_ai.io.export_utils import PandasTypes, infer_dtypes, replace_na_with_none


class NullableNAExportTests(unittest.TestCase):
    def test_replace_na_with_none_handles_all_nullable_dtypes(self):
        df = pd.DataFrame(
            {
                'int_col': pd.Series([1, pd.NA, 3], dtype='Int64'),
                'float_col': pd.Series([1.5, pd.NA, 3.0], dtype='Float64'),
                'bool_col': pd.Series([True, pd.NA, False], dtype='boolean'),
                'str_col': pd.Series(['a', pd.NA, 'c'], dtype='string'),
                'nan_col': pd.Series([1.0, np.nan, 3.0], dtype='float64'),
                'ts_col': pd.Series(
                    [pd.Timestamp('2025-01-01'), pd.NaT, pd.Timestamp('2025-01-03')]
                ),
            }
        )

        cleaned = replace_na_with_none(df)

        self.assertEqual(cleaned.iloc[0].tolist()[:5], [1, 1.5, True, 'a', 1.0])
        for col in df.columns:
            self.assertIsNone(cleaned.loc[1, col], f'Expected None for column {col}')
        self.assertEqual(cleaned.iloc[2].tolist()[:5], [3, 3.0, False, 'c', 3.0])

    def test_replace_na_with_none_after_convert_dtypes(self):
        df = pd.DataFrame(
            {
                'id': [1, None, 3],
                'score': [10.5, np.nan, 20.0],
                'label': ['x', None, 'z'],
            }
        ).convert_dtypes()

        cleaned = replace_na_with_none(df)
        rows = [tuple(row) for _, row in cleaned.iterrows()]

        self.assertEqual(rows, [(1, 10.5, 'x'), (None, None, None), (3, 20.0, 'z')])

    def test_duckdb_get_type_and_export_with_pd_na(self):
        from mage_ai.io.duckdb import DuckDB

        all_na_int = pd.Series([pd.NA, pd.NA], dtype='Int64')
        db = DuckDB(':memory:', verbose=False)
        self.assertEqual(db.get_type(all_na_int, PandasTypes.INTEGER), 'BIGINT')

        df = pd.DataFrame(
            {
                'id': pd.Series([1, pd.NA, 3], dtype='Int64'),
                'name': pd.Series(['alice', pd.NA, 'charlie'], dtype='string'),
            }
        )
        conn = duckdb.connect(':memory:')
        conn.execute('CREATE TABLE items (id BIGINT, name TEXT)')
        db.upload_dataframe(
            conn.cursor(),
            df,
            db_dtypes=['BIGINT', 'TEXT'],
            dtypes=infer_dtypes(df),
            full_table_name='items',
        )
        result = conn.execute('SELECT id, name FROM items ORDER BY id NULLS LAST').fetchall()
        conn.close()

        self.assertEqual(result, [(1, 'alice'), (3, 'charlie'), (None, None)])

    def test_mysql_upload_dataframe_and_get_type_with_pd_na(self):
        # Stub optional mysql driver if not installed in the test environment.
        mysql_mod = types.ModuleType('mysql')
        connector_mod = types.ModuleType('mysql.connector')
        connector_mod.connect = MagicMock()
        cursor_mod = types.ModuleType('mysql.connector.cursor')
        cursor_mod.MySQLCursor = object
        sys.modules.setdefault('mysql', mysql_mod)
        sys.modules.setdefault('mysql.connector', connector_mod)
        sys.modules.setdefault('mysql.connector.cursor', cursor_mod)

        from mage_ai.io.mysql import MySQL

        mysql_io = MySQL('db', 'host', 'pw', 'user', verbose=False)
        all_na_int = pd.Series([pd.NA, pd.NA], dtype='Int64')
        self.assertEqual(mysql_io.get_type(all_na_int, PandasTypes.INTEGER), 'BIGINT')

        df = pd.DataFrame(
            {
                'id': [1, None, 3],
                'label': ['"quoted"', None, 'plain'],
            }
        ).convert_dtypes()

        cursor = MagicMock()
        mysql_io.upload_dataframe(
            cursor,
            df,
            db_dtypes=['BIGINT', 'TEXT'],
            dtypes=infer_dtypes(df),
            full_table_name='test_table',
        )

        cursor.executemany.assert_called_once()
        _, inserted_values = cursor.executemany.call_args[0]
        self.assertEqual(inserted_values, [(1, 'quoted'), (None, None), (3, 'plain')])

    def test_postgres_get_type_and_upload_dataframe_with_pd_na(self):
        psycopg2_mod = types.ModuleType('psycopg2')
        psycopg2_mod._psycopg = MagicMock()
        psycopg2_mod.connect = MagicMock()
        sshtunnel_mod = types.ModuleType('sshtunnel')
        sshtunnel_mod.SSHTunnelForwarder = MagicMock()
        sys.modules.setdefault('psycopg2', psycopg2_mod)
        sys.modules.setdefault('sshtunnel', sshtunnel_mod)

        from mage_ai.io.postgres import Postgres

        pg = Postgres('db', 'user', 'pw', 'host', verbose=False)
        self.assertEqual(
            pg.get_type(pd.Series([pd.NA, pd.NA], dtype='Int64'), PandasTypes.INTEGER),
            'bigint',
        )
        self.assertEqual(
            pg.get_type(pd.Series([1, pd.NA, 100], dtype='Int64'), PandasTypes.INTEGER),
            'smallint',
        )
        self.assertEqual(
            pg.get_type(pd.Series([100_000, pd.NA], dtype='Int64'), PandasTypes.INTEGER),
            'integer',
        )
        self.assertEqual(
            pg.get_type(pd.Series([10_000_000_000, pd.NA], dtype='Int64'), PandasTypes.INTEGER),
            'bigint',
        )

        df = pd.DataFrame(
            {
                'id': [1, None, 3],
                'val': [1.5, np.nan, 3.5],
            }
        ).convert_dtypes()

        cursor = MagicMock()
        pg.upload_dataframe(
            cursor,
            df,
            db_dtypes=['smallint', 'double precision'],
            dtypes=infer_dtypes(df),
            full_table_name='public.test_table',
            unique_constraints=['id'],
            unique_conflict_method='UPDATE',
        )

        cursor.executemany.assert_called_once()
        _, inserted_values = cursor.executemany.call_args[0]
        self.assertEqual(inserted_values, [(1, 1.5), (None, None), (3, 3.5)])

        # Also verify the COPY path writes empty CSV fields for pd.NA.
        copy_cursor = MagicMock()
        buf = io.StringIO()
        pg.upload_dataframe(
            copy_cursor,
            df,
            db_dtypes=['smallint', 'double precision'],
            dtypes=infer_dtypes(df),
            full_table_name='public.test_table',
            buffer=buf,
        )
        copy_cursor.copy_expert.assert_called_once()
        self.assertEqual(buf.getvalue().splitlines(), ['1,1.5', ',', '3,3.5'])
