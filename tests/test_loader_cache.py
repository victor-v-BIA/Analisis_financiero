import unittest
from unittest.mock import patch
from uuid import uuid4

import pandas as pd

from core.loader import cargar_base, leer_archivo
from utils import _ArchivoMem


class LoaderCacheTests(unittest.TestCase):
    def test_same_filename_with_different_contents_has_distinct_cache_entries(self):
        nombre = f"cache-key-{uuid4().hex}.csv"
        primero = _ArchivoMem(nombre, b"Fecha,Total\n2025-01-01,10\n")
        segundo = _ArchivoMem(nombre, b"Fecha,Total\n2025-01-01,20\n")

        df_primero = cargar_base(primero)
        df_segundo = cargar_base(segundo)

        self.assertEqual(df_primero["Total"].iloc[0], 10)
        self.assertEqual(df_segundo["Total"].iloc[0], 20)

    def test_csv_fallback_selects_columns_before_reading_rows(self):
        llamadas = []

        def fake_read_csv(_archivo, **kwargs):
            llamadas.append(kwargs)
            usecols = kwargs.get("usecols")
            if callable(usecols):
                raise ValueError("force explicit-usecols fallback")
            if kwargs.get("nrows") == 0:
                return pd.DataFrame(columns=["UUID", "unused", "Total"])
            self.assertEqual(usecols, ["UUID", "Total"])
            return pd.DataFrame({"UUID": ["abc"], "Total": ["5"]})

        with patch("core.loader.pd.read_csv", side_effect=fake_read_csv):
            resultado = leer_archivo("respaldo.csv", b"unused test input")

        self.assertEqual(resultado.columns.tolist(), ["UUID", "Total"])
        self.assertEqual(len(llamadas), 3)
        self.assertEqual(llamadas[1]["nrows"], 0)
        self.assertEqual(llamadas[2]["usecols"], ["UUID", "Total"])

    def test_grouped_file_content_is_normalized_and_read(self):
        grupo = _ArchivoMem(
            "grupo.csv",
            (
                ("parte-1.csv", b"Fecha,Total\n2025-01-01,10\n"),
                ("parte-2.csv", b"Fecha,Total\n2025-01-02,20\n"),
            ),
        )

        resultado = cargar_base(grupo)

        self.assertEqual(resultado["Total"].tolist(), [10, 20])


if __name__ == "__main__":
    unittest.main()
