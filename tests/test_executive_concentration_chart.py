import unittest

import pandas as pd

from components.charts import _serie_concentracion_mensual, _html_tabla_concentracion


class ExecutiveConcentrationChartTests(unittest.TestCase):
    def test_monthly_series_uses_selected_client_and_three_years(self):
        facturas = pd.DataFrame({
            "RFC_Receptor": ["A", "A", "A", "B", "B", "C"],
            "Nombre_Receptor": [
                "Cliente A", "Cliente A", "Cliente A",
                "Cliente B", "Cliente B", "Cliente C",
            ],
            "Fecha": pd.to_datetime([
                "2023-02-01", "2024-03-01", "2025-04-01",
                "2023-05-01", "2025-06-01", "2025-07-01",
            ]),
            "Total": [100.0, 200.0, 300.0, 400.0, 500.0, 600.0],
            "Es_NCR": [False] * 6,
        })

        serie = _serie_concentracion_mensual(
            facturas,
            "A",
            True,
            [2023, 2024, 2025],
        )

        self.assertEqual(len(serie), 36)
        self.assertEqual([int(value) for value in serie[:4]], [0, 100, 0, 0])
        self.assertEqual([int(value) for value in serie[14:18]], [200, 0, 0, 0])
        self.assertEqual([int(value) for value in serie[27:30]], [300, 0, 0])

    def test_concentration_table_sparklines_include_hover_details(self):
        tabla = pd.DataFrame({
            "RFC": ["A"],
            "Razón Social": ["Cliente A"],
            "Facturación Total": [1000.0],
            "%": [100.0],
            "Historial mensual": [[0.0] * 35 + [1000.0]],
        })

        html = _html_tabla_concentracion(tabla, [2023, 2024, 2025])

        self.assertIn('title="Ene 2023: $0.00"', html)
        self.assertIn('title="Dic 2025: $1,000.00"', html)
        self.assertEqual(html.count('title="'), 36)


if __name__ == "__main__":
    unittest.main()
