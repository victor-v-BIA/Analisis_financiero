import io
import re
import unittest
import zipfile
from unittest.mock import patch

import pandas as pd
from openpyxl import Workbook

from core.loader import (
    _columnas_archivo_clase_sat,
    _leer_excel_seguro,
    leer_archivo,
)


def _xlsx_bytes(show_zeroes: bool) -> bytes:
    libro = Workbook()
    hoja = libro.active
    hoja.append(["UUID", "Total"])
    hoja.append(["abc-123", 125.5])
    original = io.BytesIO()
    libro.save(original)

    resultado = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(original.getvalue())) as origen,
        zipfile.ZipFile(resultado, "w") as destino,
    ):
        for elemento in origen.infolist():
            datos = origen.read(elemento.filename)
            if show_zeroes and elemento.filename == "xl/worksheets/sheet1.xml":
                datos, reemplazos = re.subn(
                    b"<sheetView(?=[ >])",
                    b'<sheetView showZeroes="1"',
                    datos,
                    count=1,
                )
                if not reemplazos:
                    raise AssertionError("El XML de la hoja no contiene sheetView.")
            destino.writestr(elemento, datos)
    return resultado.getvalue()


class ExcelCalamineTests(unittest.TestCase):
    def test_external_show_zeroes_metadata_is_read_by_sat_and_regular_loaders(self):
        contenido = _xlsx_bytes(show_zeroes=True)

        self.assertEqual(
            _columnas_archivo_clase_sat("external.xlsx", contenido),
            ["UUID", "Total"],
        )
        resultado = leer_archivo("external.xlsx", contenido)
        self.assertEqual(resultado.columns.tolist(), ["UUID", "Total"])
        self.assertEqual(
            resultado.iloc[0].to_dict(),
            {"UUID": "abc-123", "Total": 125.5},
        )

    def test_fallback_rewinds_bytes_io_before_default_engine(self):
        contenido = _xlsx_bytes(show_zeroes=False)
        origen = io.BytesIO(contenido)
        excel_file_original = pd.ExcelFile
        engines = []

        def excel_file_falso(archivo, **kwargs):
            engine = kwargs.get("engine")
            engines.append(engine)
            if engine == "calamine":
                archivo.read(16)
                raise ValueError("calamine rejected this workbook")
            self.assertEqual(archivo.tell(), 0)
            return excel_file_original(archivo, **kwargs)

        with patch("core.loader.pd.ExcelFile", side_effect=excel_file_falso):
            resultado = _leer_excel_seguro(origen, dtype=object)

        self.assertEqual(engines, ["calamine", None])
        self.assertEqual(
            resultado.iloc[0].to_dict(),
            {"UUID": "abc-123", "Total": 125.5},
        )


if __name__ == "__main__":
    unittest.main()
