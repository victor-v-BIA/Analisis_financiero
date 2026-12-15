import unittest

import pandas as pd

from components.charts import _grafica_concentracion_mensual


class ExecutiveConcentrationChartTests(unittest.TestCase):
    def test_monthly_chart_uses_selected_client_and_three_years(self):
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

        fig = _grafica_concentracion_mensual(
            facturas,
            "A",
            True,
            [2023, 2024, 2025],
            "Cliente A",
        )

        self.assertEqual(len(fig.data), 1)
        self.assertEqual(fig.data[0].orientation, "v")
        self.assertEqual(len(fig.data[0].x), 36)
        self.assertEqual([int(value) for value in fig.data[0].y[:4]], [0, 100, 0, 0])
        self.assertEqual([int(value) for value in fig.data[0].y[14:18]], [200, 0, 0, 0])
        self.assertEqual([int(value) for value in fig.data[0].y[27:30]], [300, 0, 0])


if __name__ == "__main__":
    unittest.main()
