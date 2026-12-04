import hashlib
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from core.finance_logic import (
    _tiempos_por_periodo,
    _tiempos_por_periodo_parquet,
)
from core.loader import (
    _egresos_productos_parquet,
    _emitidos_productos_parquet,
    _emitidos_productos_resumen_cache,
    _resumir_productos_sat,
    emitidos_productos_sat,
    egresos_productos_sat,
)
from utils import _ArchivoMem, _ContenidoEnDisco
from views.income_view import _excluir_divisas_productos_emitidos


class DuckDBParityTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.root = Path(self.temp_dir.name)

    def parquet_ref(self, name, frame):
        path = self.root / name
        frame.to_parquet(path, index=False)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        return _ContenidoEnDisco(path, digest)

    def test_issued_product_parquet_matches_pandas_for_multiple_batches(self):
        headers = pd.DataFrame({
            "UUID": ["A", "B", "C", "D"],
            "Estatus": ["Activo", "Cancelado", "Activo", "Activo"],
            "Tipo Documento": ["Factura", "Factura", "NCR", "Factura"],
            "Tipo de Cambio": [1, 1, 1, 1],
        })
        first = pd.DataFrame({
            "UUID CFDI Emitido": ["A", "A", "B"],
            "Clave SAT": ["10101010", "20202020", "10101010"],
            "Fecha": ["2025-01-01"] * 3,
            "Importe": [100, 50, 40],
            "Descuento": [10, 0, 0],
            "Moneda": ["USD", "USD", "MXN"],
            "Tipo de Cambio": [20, 20, 1],
            "Impuestos Trasladados": [16, 8, 0],
            "Impuestos Retenidos": [2, 0, 0],
            "Importe Local Trasladado": [5, 7, 0],
            "Importe Local Retenido": [1, 0, 0],
        })
        second = pd.DataFrame({
            "UUID CFDI Emitido": ["C", "D", "MISSING"],
            "Clave SAT": ["10101010", "10101010", "10101010"],
            "Fecha": ["2025-02-01"] * 3,
            "Importe": [20, None, 10],
            "Descuento": [0, 0, 0],
            "Moneda": ["MXN"] * 3,
            "Tipo de Cambio": [1] * 3,
            "Impuestos Trasladados": [0, 0, 0],
            "Impuestos Retenidos": [0, 0, 0],
        })
        first_ref = self.parquet_ref("issued-1.parquet", first)
        second_ref = self.parquet_ref("issued-2.parquet", second)
        headers_ref = self.parquet_ref("issued-headers.parquet", headers)

        actual = _emitidos_productos_parquet(
            [str(first_ref.path), str(second_ref.path)],
            [str(headers_ref.path)],
        )
        expected = _resumir_productos_sat(
            emitidos_productos_sat(
                pd.concat([first, second], ignore_index=True),
                headers,
                incluir_detalle=False,
                solo_resumen=True,
            )
        )

        pd.testing.assert_frame_equal(actual, expected, check_dtype=False)
        self.assertEqual(actual.attrs["filas_cancelados_excluidas"], 1)
        self.assertEqual(actual.attrs["filas_descartadas"], 1)

    def test_received_product_parquet_matches_pandas_across_files(self):
        headers = pd.DataFrame({
            "UUID": ["R1", "R2", "R3"],
            "Estatus": ["Activo", "Cancelado", "Activo"],
            "Tipo Documento": ["Factura", "Factura", "NCR"],
            "Tipo de Cambio": [20, 1, 1],
        })
        first = pd.DataFrame({
            "UUID CFDI Recibido": ["R1", "R1"],
            "Codigo SAT": ["10101010", "20202020"],
            "Fecha": ["2025-01-01", "2025-01-02"],
            "Importe": [100, 50],
            "Moneda": ["USD", "MXN"],
            "Tipo de Cambio": [0, 1],
            "Impuestos Trasladados": [10, 5],
            "Impuestos Retenidos": [1, 0],
            "Importe Local Trasladado": [3, 7],
            "Importe Local Retenido": [0, 1],
        })
        second = pd.DataFrame({
            "UUID CFDI Recibido": ["R2", "R3", "MISSING"],
            "Codigo SAT": ["10101010", "10101010", "10101010"],
            "Fecha": ["2025-02-01"] * 3,
            "Importe": [40, 30, 20],
            "Moneda": ["MXN"] * 3,
            "Tipo de Cambio": [1] * 3,
            "Impuestos Trasladados": [0, 0, 0],
            "Impuestos Retenidos": [0, 0, 0],
        })
        first_ref = self.parquet_ref("received-1.parquet", first)
        second_ref = self.parquet_ref("received-2.parquet", second)
        headers_ref = self.parquet_ref("received-headers.parquet", headers)

        actual = _egresos_productos_parquet(
            [str(first_ref.path), str(second_ref.path)],
            [str(headers_ref.path)],
        )
        expected = _resumir_productos_sat(
            egresos_productos_sat(
                pd.concat([first, second], ignore_index=True), headers
            )
        )

        pd.testing.assert_frame_equal(actual, expected, check_dtype=False)
        self.assertEqual(actual.attrs["filas_cancelados_excluidas"], 1)

    def test_payment_period_parquet_matches_pandas_for_month_and_year(self):
        invoices = pd.DataFrame({
            "UUID": ["A", "B", "C", "D", "D"],
            "Estatus": ["Vigente", "Activo", "Cancelado", "Activo", "Activo"],
            "Tipo Documento": ["Factura", "I", "Factura", "Factura", "Factura"],
            "Fecha y Hora": [
                "2025-01-01", "2024-12-30", "2025-01-01",
                "2025-01-01", "2025-02-01",
            ],
        })
        payments = pd.DataFrame({
            "UUID DR": ["A", "A", "A", "B", "C", "A", "D", "A"],
            "Fecha de Pago": [
                "2025-01-11", "2025-01-21", "2024-12-31", "2025-01-05",
                "2025-01-11", "invalid-date", "2025-02-11", "2025-01-15",
            ],
            "Monto MXN": ["100", "$300.00", "500", "100", "100", "50", "200", "NaN"],
            "Estatus": [
                "Activo", "Activo", "Activo", "Activo", "Activo", "Activo",
                "Cancelado", "Activo",
            ],
        })
        invoice_ref = self.parquet_ref("invoices.parquet", invoices)
        payment_ref = self.parquet_ref("payments.parquet", payments)

        for freq in ("M", "Y"):
            actual = _tiempos_por_periodo_parquet(
                [str(invoice_ref.path)], [str(payment_ref.path)], freq
            )
            expected = _tiempos_por_periodo(invoices, payments, freq)
            pd.testing.assert_frame_equal(actual, expected, check_dtype=False)
            self.assertEqual(actual.attrs["n_sin_periodo"], expected.attrs["n_sin_periodo"])

    def test_non_parquet_product_sources_fall_back_to_pandas(self):
        invoices = pd.DataFrame({"UUID": ["A", "B"]})
        products = pd.DataFrame({
            "UUID CFDI Emitido": ["A", "B"],
            "Clave SAT": ["84121600", "10101010"],
        })
        csv_content = products.to_csv(index=False).encode("utf-8")
        xlsx_buffer = tempfile.SpooledTemporaryFile()
        products.to_excel(xlsx_buffer, index=False)
        xlsx_buffer.seek(0)
        xlsx_content = xlsx_buffer.read()
        xlsx_buffer.close()

        for name, content in (
            ("products.csv", csv_content),
            ("products.xlsx", xlsx_content),
        ):
            actual, stats = _excluir_divisas_productos_emitidos(
                invoices, _ArchivoMem(name, content)
            )
            self.assertEqual(actual["UUID"].tolist(), ["B"])
            self.assertEqual(stats["partidas"], 1)
            self.assertEqual(stats["facturas_excluidas"], 1)

    def test_income_currency_exclusion_uses_duckdb_for_parquet(self):
        invoices = pd.DataFrame({"UUID": ["A", "B"]})
        products = pd.DataFrame({
            "UUID CFDI Emitido": ["A", None, "B"],
            "Clave SAT": ["84121600", "84121601", "10101010"],
        })
        products_ref = self.parquet_ref("income-products.parquet", products)

        actual, stats = _excluir_divisas_productos_emitidos(
            invoices,
            _ArchivoMem("income-products.parquet", products_ref),
        )

        self.assertEqual(actual["UUID"].tolist(), ["B"])
        self.assertEqual(stats, {
            "partidas": 2,
            "partidas_sin_uuid": 1,
            "facturas_excluidas": 1,
        })

    def test_income_currency_exclusion_handles_uploaded_file_groups(self):
        invoices = pd.DataFrame({"UUID": ["A", "B"]})
        first = self.parquet_ref(
            "income-group-1.parquet",
            pd.DataFrame({
                "UUID CFDI Emitido": ["A"],
                "Clave SAT": ["84121600"],
            }),
        )
        second = self.parquet_ref(
            "income-group-2.parquet",
            pd.DataFrame({
                "UUID CFDI Emitido": ["B"],
                "Clave SAT": ["10101010"],
            }),
        )
        archivo_grupo = _ArchivoMem(
            "productos-grupo",
            [
                _ArchivoMem(first.path.name, first),
                _ArchivoMem(second.path.name, second),
            ],
        )

        resultado, stats = _excluir_divisas_productos_emitidos(
            invoices, archivo_grupo
        )

        self.assertEqual(resultado["UUID"].tolist(), ["B"])
        self.assertEqual(stats["partidas"], 1)
        self.assertEqual(stats["facturas_excluidas"], 1)

    def test_product_summary_routes_xlsx_and_csv_to_pandas(self):
        products = pd.DataFrame({
            "UUID CFDI Emitido": ["A"],
            "Clave": ["10101010"],
            "Fecha": ["2025-01-01"],
            "Importe": [100],
            "Descuento": [0],
            "Moneda": ["MXN"],
            "Impuestos Trasladados": [16],
            "Impuestos Retenidos": [0],
        })
        headers = pd.DataFrame({
            "UUID": ["A"],
            "Estatus": ["Activo"],
            "Tipo Documento": ["Factura"],
            "Tipo de Cambio": [1],
        })
        for extension in ("csv", "xlsx"):
            if extension == "csv":
                products_bytes = products.to_csv(index=False).encode("utf-8")
                headers_bytes = headers.to_csv(index=False).encode("utf-8")
            else:
                products_buffer = tempfile.SpooledTemporaryFile()
                products.to_excel(products_buffer, index=False)
                products_buffer.seek(0)
                products_bytes = products_buffer.read()
                products_buffer.close()
                headers_buffer = tempfile.SpooledTemporaryFile()
                headers.to_excel(headers_buffer, index=False)
                headers_buffer.seek(0)
                headers_bytes = headers_buffer.read()
                headers_buffer.close()

            actual = _emitidos_productos_resumen_cache.__wrapped__(
                f"products.{extension}",
                products_bytes,
                f"headers.{extension}",
                headers_bytes,
                extension,
                "test-version",
            )
            expected = _resumir_productos_sat(
                emitidos_productos_sat(products, headers, solo_resumen=True)
            )
            pd.testing.assert_frame_equal(actual, expected, check_dtype=False)


if __name__ == "__main__":
    unittest.main()
