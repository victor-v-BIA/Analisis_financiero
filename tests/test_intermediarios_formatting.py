from html import escape
from io import BytesIO
import unittest

import pandas as pd
from pypdf import PdfReader

from components.charts import _html_tabla_intermediarios
from components.pdf_generator import generate_modular_pdf
from utils import _formatear_institucion_rfc


class IntermediariosFormattingTests(unittest.TestCase):
    def test_intermediary_html_table_normalizes_names_and_escapes_html(self):
        intermediarios = pd.DataFrame({
            "RFC": [
                "BBA830831LJ2",
                "VCB870729PH6",
                "BSM970519DU8",
                "BMI9704113PA",
                "XAXX010101000",
            ],
            "Institución": [
                "BBVA MEXICO, S.A., INSTITUCION DE BANCA MULTIPLE, "
                "GRUPO FINANCIERO BBVA MEXICO",
                "Vector Casa de Bolsa, S A de C V",
                "BANCO SANTANDER MEXICO S.A",
                "BANCO MONEX S.A. INSTITUCION DE BANCA MULTIPLE, "
                "MONEX GRUPO FINANCIERO",
                "Banco X & Y, S.A.",
            ],
            "Operaciones": [1] * 5,
            "Volumen divisa": [1.0] * 5,
            "Volumen MXN": [1.0] * 5,
            "Concentración %": [20.0] * 5,
            "TC facturado": [1.0] * 5,
            "TC referencia": [1.0] * 5,
            "Spread MXN": [0.0] * 5,
            "Spread %": [0.0] * 5,
            "Costo sobre referencia": [0.0] * 5,
        })

        html = _html_tabla_intermediarios(intermediarios, "USD")

        for institution in (
            "BBVA MEXICO (BBA830831LJ2)",
            "VECTOR CASA DE BOLSA (VCB870729PH6)",
            "BANCO SANTANDER MEXICO (BSM970519DU8)",
            "BANCO MONEX (BMI9704113PA)",
            "BANCO X &amp; Y (XAXX010101000)",
        ):
            self.assertIn(institution, html)
        self.assertNotIn("INSTITUCION DE BANCA MULTIPLE", html)
        self.assertNotIn("GRUPO FINANCIERO", html)
        self.assertNotIn("&amp;amp;", html)

    def test_normalized_name_is_rendered_in_pdf_table(self):
        institucion = _formatear_institucion_rfc({
            "Institución": (
                "BBVA MEXICO, S.A., INSTITUCION DE BANCA MULTIPLE, "
                "GRUPO FINANCIERO BBVA MEXICO"
            ),
            "RFC": "bba830831lj2",
        })
        pdf = generate_modular_pdf(
            "Reporte de prueba",
            "",
            [{
                "type": "table",
                "title": "Intermediarios",
                "df": pd.DataFrame({
                    "Institución (RFC)": [escape(institucion)],
                }),
            }],
        )

        texto = PdfReader(BytesIO(pdf)).pages[0].extract_text()

        self.assertIn("BBVA MEXICO (BBA830831LJ2)", texto)
        self.assertNotIn("BANCA MULTIPLE", texto)
        self.assertNotIn("GRUPO FINANCIERO", texto)
