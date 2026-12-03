import unittest

import pandas as pd

from core.loader import preparar_complementos_egresos


class EgresosComplementsTests(unittest.TestCase):
    def test_prepares_only_active_complements_with_valid_date_and_amount(self):
        pagos = pd.DataFrame({
            "Estatus": ["Activo", "VIGENTE", "Activo", "Cancelado", "Activo", "Activo"],
            "Monto MXN": ["$100.126", "-5.678", "20", "800", "ilegible", "20"],
            "Fecha Pago": [
                "15/02/2025",
                "2026-03-01",
                "2025-12-30",
                "2025-02-20",
                "2025-02-21",
                "fecha inválida",
            ],
            "UUID DR": [
                "sin-factura-1",
                "sin-factura-2",
                "sin-factura-3",
                "cancelado",
                "monto-invalido",
                "fecha-invalida",
            ],
        })

        resultado = preparar_complementos_egresos(pagos, "Monto MXN", "Fecha Pago")

        self.assertEqual(
            resultado["UUID DR"].tolist(),
            ["sin-factura-1", "sin-factura-2", "sin-factura-3"],
        )
        self.assertEqual(resultado["Monto_Num"].tolist(), [100.13, -5.68, 20.0])
        self.assertEqual(resultado["Año"].tolist(), [2025, 2026, 2025])
        self.assertEqual(
            resultado["Mes"].tolist(),
            [
                pd.Period("2025-02", freq="M"),
                pd.Period("2026-03", freq="M"),
                pd.Period("2025-12", freq="M"),
            ],
        )
        total_por_año = resultado.groupby("Año")["Monto_Num"].sum()
        self.assertEqual(total_por_año.loc[2025], 120.13)
        self.assertEqual(total_por_año.loc[2026], -5.68)


if __name__ == "__main__":
    unittest.main()
