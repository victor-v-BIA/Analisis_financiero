from io import BytesIO
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import numpy as np
import pandas as pd

from config import CLAVES_DIVISAS_EXCLUIR
from components.charts import _grafica_ciclos_lineas
from core.finance_logic import (
    _balance_documental_mensual,
    _anios_cobertura_completa,
    _flujo_bruto_mensual,
    _ohlc_mensual,
    _promedios_mensuales_historicos,
    _series_anuales_por_mes,
    _uuids_pue,
    _valor_mxn_facturas,
    _nomina_egresos_mensual_mxn,
    aplicar_factor_subtotal_complementos,
    anual_ppd_clientes,
    anual_ppd_proveedores,
    facturas_a_mxn,
    excluir_cfdis_divisas,
    excluir_complementos_de_cfdis,
    excluir_complementos_pue,
    excluir_cfdis_divisas_emitidos,
    matriz_anual,
    matriz_anual_egresos,
    ncr_por_año,
    ncr_por_año_egresos,
    resumen_mensual,
    resumen_mensual_egresos,
)
from core.loader import (
    _anios_analisis_cache,
    _egresos_productos_cache,
    _emitidos_productos_cache,
    _leer_archivo_clase_sat,
    _resumir_productos_sat,
    _anual_ppd_cache,
    _bytes_cacheables,
    _columnas_archivo,
    _concentracion_cache,
    _clasificar_base_clase_sat,
    _factor_mxn_productos,
    _operaciones_divisas_cache,
    _resumen_sf_cache,
    anios_5_archivos,
    cargar_base,
    emitidos_productos_sat,
    egresos_productos_sat,
    leer_archivo,
    leer_complementos,
    leer_facturas,
    leer_facturas_egresos,
    materializar_archivos_subidos,
    preparar_complementos_egresos,
)
from utils import _ArchivoMem, _ContenidoEnDisco
from views.income_view import (
    _excluir_divisas_productos_emitidos,
    _figura_ingresos_egresos,
    _calcular_facturacion_neta_mensual,
)


class CurrencyConversionTests(unittest.TestCase):
    @staticmethod
    def _parquet_bytes(df):
        archivo = BytesIO()
        df.to_parquet(archivo, index=False)
        return archivo.getvalue()

    def test_uploaded_file_is_hashed_and_written_once_per_file_id(self):
        class UploadedFile(BytesIO):
            name = "sample.csv"
            file_id = "upload-1"
            size = 25

            def __init__(self, content):
                super().__init__(content)
                self.read_calls = 0

            def read(self, size=-1):
                self.read_calls += 1
                return super().read(size)

        uploaded = UploadedFile(b"UUID,Unused\nA,some-value\n")
        session_state = {}
        with TemporaryDirectory() as temp_dir:
            with (
                patch("core.loader.tempfile.gettempdir", return_value=temp_dir),
                patch("core.loader.st.session_state", session_state),
            ):
                primero = materializar_archivos_subidos(
                    [uploaded], scope="test"
                )[0]
                lecturas_iniciales = uploaded.read_calls
                segundo = materializar_archivos_subidos(
                    [uploaded], scope="test"
                )[0]

                self.assertEqual(uploaded.read_calls, lecturas_iniciales)
                self.assertEqual(
                    primero.contenido.file_hash, segundo.contenido.file_hash
                )
                self.assertTrue(primero.contenido.path.is_file())
                primero.contenido.path.unlink()
                tercero = materializar_archivos_subidos(
                    [uploaded], scope="test"
                )[0]
                self.assertTrue(tercero.contenido.path.is_file())
                self.assertEqual(
                    tercero.contenido.file_hash, primero.contenido.file_hash
                )
                self.assertGreater(uploaded.read_calls, lecturas_iniciales)
                resultado = leer_archivo(
                    tercero.name,
                    tercero.getvalue(),
                    columnas_objetivo={"UUID"},
                )
                self.assertEqual(resultado.columns.tolist(), ["UUID"])
                self.assertEqual(resultado["UUID"].tolist(), ["A"])

                materializar_archivos_subidos([], scope="test")
                self.assertFalse(tercero.contenido.path.exists())

    def test_materialized_upload_is_accepted_by_cache_content_normalizer(self):
        class UploadedFile(BytesIO):
            name = "sample.csv"
            file_id = "materialized-cacheable"
            size = 25

        uploaded = UploadedFile(b"UUID,Unused\nA,some-value\n")
        with TemporaryDirectory() as temp_dir:
            with (
                patch("core.loader.tempfile.gettempdir", return_value=temp_dir),
                patch("core.loader.st.session_state", {}),
            ):
                materialized = materializar_archivos_subidos(
                    [uploaded], scope="cacheable-test"
                )[0]
                cacheable = _bytes_cacheables(materialized)
                self.assertIsInstance(cacheable, _ContenidoEnDisco)
                self.assertEqual(
                    cacheable.path.read_bytes(), b"UUID,Unused\nA,some-value\n"
                )

    def test_cargar_base_parquet_reads_only_requested_columns(self):
        source = pd.DataFrame({
            "Clave": ["84121600"],
            "RFC Emisor": ["AAA010101AAA"],
            "Fecha": ["2025-01-01"],
            "Importe": [100],
            "Unused": ["not loaded"],
        })
        parquet = self._parquet_bytes(source)
        archivo = _ArchivoMem("egresos-productos.parquet", parquet)
        with patch(
            "core.loader.pd.read_parquet", wraps=pd.read_parquet
        ) as read_parquet:
            resultado = cargar_base(
                archivo,
                columnas_objetivo={"Clave", "RFC Emisor", "Fecha", "Importe"},
            )

        self.assertEqual(
            set(resultado.columns),
            {"Clave", "RFC Emisor", "Fecha", "Importe"},
        )
        self.assertEqual(
            set(read_parquet.call_args.kwargs["columns"]),
            {"Clave", "RFC Emisor", "Fecha", "Importe"},
        )

    def test_leer_archivo_accepts_tuple_of_named_file_parts(self):
        grupo = (
            ("primero.csv", b"UUID,Total\nA,100\n"),
            ("segundo.csv", b"UUID,Total\nB,200\n"),
        )

        resultado = leer_archivo("grupo", grupo)

        self.assertEqual(resultado["UUID"].tolist(), ["A", "B"])
        self.assertEqual(resultado["Total"].tolist(), [100, 200])

    def test_income_currency_filter_reads_each_product_part_with_two_columns(self):
        first = pd.DataFrame({
            "UUID CFDI Emitido": ["A"],
            "Clave SAT": ["84121600"],
            "Clave": ["not selected"],
            "Unused": ["not loaded"],
        })
        second = pd.DataFrame({
            "UUID CFDI Emitido": ["B", None],
            "Clave SAT": ["841216", "84121600"],
            "Unused": ["not loaded", "not loaded"],
        })
        archivo = _ArchivoMem(
            "productos.parquet",
            (
                ("productos-1.parquet", self._parquet_bytes(first)),
                ("productos-2.parquet", self._parquet_bytes(second)),
            ),
        )
        facturas = pd.DataFrame({"UUID": ["A", "B", "C"]})
        original_read_parquet = pd.read_parquet

        with patch(
            "core.loader.pd.read_parquet", wraps=original_read_parquet
        ) as read_parquet:
            resultado, estadisticas = _excluir_divisas_productos_emitidos(
                facturas, archivo
            )

        self.assertEqual(len(read_parquet.call_args_list), 2)
        for llamada in read_parquet.call_args_list:
            self.assertEqual(
                set(llamada.kwargs["columns"]),
                {"UUID CFDI Emitido", "Clave SAT"},
            )
        self.assertEqual(resultado["UUID"].tolist(), ["C"])
        self.assertEqual(estadisticas["partidas"], 3)
        self.assertEqual(estadisticas["partidas_sin_uuid"], 1)
        self.assertEqual(estadisticas["facturas_excluidas"], 2)

    def test_balance_accepts_preaggregated_pue_without_changing_results(self):
        facturas_ingresos = pd.DataFrame({
            "UUID": ["I1", "I2"],
            "Fecha y Hora": ["2025-01-12", "2025-02-05"],
            "Total MXN TC": [100.0, 50.0],
            "Estatus": ["Activo", "Activo"],
            "Tipo Documento": ["Factura", "Factura"],
            "Metodo de Pago": ["PUE", "PPD"],
        })
        facturas_egresos = pd.DataFrame({
            "UUID": ["E1", "E2"],
            "Fecha y Hora": ["2025-01-20", "2025-02-15"],
            "Total MXN TC": [40.0, 30.0],
            "Estatus": ["Activo", "Activo"],
            "Tipo Documento": ["Factura", "Factura"],
            "Metodo de Pago": ["PUE", "PPD"],
        })
        df_nomina = pd.DataFrame({
            "Fecha de Pago": ["2025-01-31", "2025-02-28"],
            "Total": [10.0, 10.0],
            "Estatus": ["Activo", "Activo"],
        })
        rep_ing = (pd.Series(
            [20.0], index=pd.PeriodIndex(["2025-01"], freq="M")
        ), None)
        rep_egr = (pd.Series(
            [5.0], index=pd.PeriodIndex(["2025-02"], freq="M")
        ), None)
        valores_pue = (
            _valor_mxn_facturas(facturas_ingresos, "PUE"),
            _valor_mxn_facturas(facturas_egresos, "PUE"),
        )

        referencia = _balance_documental_mensual(
            facturas_ingresos,
            None,
            facturas_egresos,
            None,
            df_nomina,
            rep_ing=rep_ing,
            rep_egr=rep_egr,
            anios=(2025,),
        )
        optimizado = _balance_documental_mensual(
            None,
            None,
            None,
            None,
            df_nomina,
            rep_ing=rep_ing,
            rep_egr=rep_egr,
            anios=(2025,),
            pue_precalculados=valores_pue,
        )

        pd.testing.assert_frame_equal(referencia["mensual"], optimizado["mensual"])
        pd.testing.assert_frame_equal(referencia["cobertura"], optimizado["cobertura"])
        self.assertEqual(referencia["balance_total"], optimizado["balance_total"])
        self.assertEqual(
            referencia["n_excluidas_moneda"],
            optimizado["n_excluidas_moneda"],
        )

    def test_partial_months_are_marked_and_excluded_from_cycle_candles(self):
        index = pd.period_range("2024-01", "2025-12", freq="M")
        mensual = pd.DataFrame({
            "Cobros": [500.0 if p == pd.Period("2025-01", freq="M") else 100.0 for p in index],
            "Pagos": [0.0 if p == pd.Period("2025-02", freq="M") else 50.0 for p in index],
            "Nomina": [0.0 if p == pd.Period("2025-01", freq="M") else 20.0 for p in index],
        }, index=index)
        mensual.index.name = "Mes"
        mensual["Balance"] = mensual["Cobros"] - mensual["Pagos"] - mensual["Nomina"]
        cobertura = pd.DataFrame(True, index=index, columns=["Cobros", "Pagos", "Nomina"])
        cobertura.loc[pd.Period("2025-01", freq="M"), "Nomina"] = False
        cobertura.loc[pd.Period("2025-02", freq="M"), "Pagos"] = False
        cobertura.loc[pd.Period("2025-03", freq="M"), "Cobros"] = False

        flujo = _flujo_bruto_mensual({
            "mensual": mensual,
            "cobertura": cobertura,
        })

        self.assertEqual(_anios_cobertura_completa(mensual, cobertura), [2024])
        self.assertFalse(flujo.loc[(flujo["Año"] == 2025) & (flujo["Mes"] == 1), "Completo"].iloc[0])
        self.assertEqual(
            flujo.loc[(flujo["Año"] == 2025) & (flujo["Mes"] == 1), "Pagos"].iloc[0],
            50.0,
        )

        series = _series_anuales_por_mes(flujo, [2024, 2025])
        self.assertTrue(series["Parcial_Pagos"].loc[1, 2025])
        self.assertTrue(series["Parcial_Cobros"].loc[3, 2025])
        figura = _grafica_ciclos_lineas(series, [2024, 2025], ["Pagos"])
        traza_2024, traza_2025 = figura.data[:2]
        self.assertEqual(traza_2024.marker.symbol[0], "square")
        self.assertEqual(traza_2025.marker.symbol[0], "square-open")
        self.assertEqual(traza_2025.customdata[0][1], "Parcial")
        self.assertEqual(figura.data[2].name, "Mes parcial")

        promedio = _promedios_mensuales_historicos(flujo, [2024, 2025])
        enero_promedio = promedio.loc[promedio["Mes_Num"] == 1].iloc[0]
        self.assertEqual(enero_promedio["Cobros_Promedio"], 300.0)
        self.assertEqual(enero_promedio["Anios_Cobros"], 2)
        marzo_promedio = promedio.loc[promedio["Mes_Num"] == 3].iloc[0]
        self.assertEqual(marzo_promedio["Cobros_Promedio"], 100.0)
        self.assertEqual(marzo_promedio["Anios_Cobros"], 1)

        velas_cobros = _ohlc_mensual(flujo, [2024, 2025], "Cobros")
        enero_vela = velas_cobros.loc[velas_cobros["Mes_Num"] == 1].iloc[0]
        self.assertEqual(enero_vela["Open"], 100.0)
        self.assertEqual(enero_vela["Close"], 500.0)
        self.assertEqual(enero_vela["N_Anios"], 2)

        velas_pagos = _ohlc_mensual(flujo, [2024, 2025], "Pagos")
        enero_pagos = velas_pagos.loc[velas_pagos["Mes_Num"] == 1].iloc[0]
        self.assertEqual(enero_pagos["Open"], 70.0)
        self.assertEqual(enero_pagos["Close"], 70.0)
        self.assertEqual(enero_pagos["N_Anios"], 1)
        marzo_pagos = velas_pagos.loc[velas_pagos["Mes_Num"] == 3].iloc[0]
        self.assertEqual(marzo_pagos["N_Anios"], 2)

    def test_annual_fiscal_flow_matches_income_and_expense_totals_after_pue_rep_exclusion(self):
        ejercicios = [2025]
        ingresos = pd.DataFrame({
            "UUID": ["ING-PUE", "ING-PPD"],
            "Fecha": pd.to_datetime(["2025-01-15", "2025-02-15"]),
            "Metodo_Pago": ["PUE", "PPD"],
            "Total": [100.0, 200.0],
            "Es_NCR": [False, False],
        })
        ingresos_rep = pd.DataFrame({
            "UUID_DR": ["ING-PUE", "ING-PPD"],
            "Fecha_Cobro": pd.to_datetime(["2025-02-01", "2025-03-01"]),
            "Cobro_Efectivo": [10.0, 80.0],
        })
        ingresos_rep_sin_filtrar = ingresos_rep.copy()
        ingresos_rep, pue_excluidos = excluir_complementos_pue(
            ingresos_rep, ingresos
        )
        self.assertEqual(pue_excluidos, 1)
        desglose_ingresos = matriz_anual(
            resumen_mensual(ingresos, ingresos_rep, ejercicios),
            ncr_por_año(ingresos),
        )
        cobrado_total = desglose_ingresos.loc[
            "2025", "Cobrado Total (PUE + Complementos)"
        ]
        with patch(
            "core.finance_logic._complementos_cache",
            return_value=(ingresos_rep_sin_filtrar, []),
        ):
            anual_ingresos_ppd = anual_ppd_clientes(
                _ArchivoMem("facturas.csv", b""),
                _ArchivoMem("complementos.csv", b""),
                anios=ejercicios,
                facturas=ingresos,
            )
        self.assertEqual(anual_ingresos_ppd.loc[0, "Complementos"], 80.0)

        egresos = pd.DataFrame({
            "UUID": ["EGR-PUE", "EGR-PPD"],
            "Fecha": pd.to_datetime(["2025-01-15", "2025-02-15"]),
            "Metodo_Pago": ["PUE", "PPD"],
            "Total": [50.0, 120.0],
            "Es_NCR": [False, False],
        })
        egresos_rep = pd.DataFrame({
            "UUID DR": ["EGR-PUE", "EGR-PPD"],
            "Fecha Pago": ["2025-02-01", "2025-03-01"],
            "Monto MXN": [30.0, 60.0],
            "Estatus": ["Activo", "Vigente"],
        })
        egresos_rep_sin_filtrar = egresos_rep.copy()
        egresos_rep = preparar_complementos_egresos(
            egresos_rep, "Monto MXN", "Fecha Pago"
        )
        egresos_rep, pue_excluidos = excluir_complementos_pue(
            egresos_rep, egresos
        )
        self.assertEqual(pue_excluidos, 1)
        resumen_egresos = resumen_mensual_egresos(
            egresos, egresos_rep, ejercicios
        )
        pagado_total = resumen_egresos["Pagado_Total"].sum()
        nomina_por_anio = pd.Series([25.0], index=pd.Index([2025], name="Año"))
        desglose_egresos = matriz_anual_egresos(
            egresos,
            egresos_rep.groupby("Año")["Monto_Num"].sum(),
            ncr_por_año_egresos(egresos),
            nomina_por_anio,
            ejercicios,
        )
        egreso_total = desglose_egresos.loc[
            "2025", "Egreso Total (Operación + Nómina)"
        ]
        with patch(
            "core.finance_logic.cargar_base",
            return_value=egresos_rep_sin_filtrar,
        ):
            anual_egresos_ppd = anual_ppd_proveedores(
                _ArchivoMem("facturas.csv", b""),
                _ArchivoMem("complementos.csv", b""),
                anios=ejercicios,
                facturas=egresos,
            )
        self.assertEqual(anual_egresos_ppd.loc[0, "Complementos"], 60.0)

        ingresos_flujo = ingresos.rename(
            columns={"Metodo_Pago": "Metodo de Pago"}
        ).assign(
            Estatus="Activo",
            **{"Tipo Documento": "Factura", "Moneda": "MXN"},
        )
        egresos_flujo = egresos.rename(
            columns={"Metodo_Pago": "Metodo de Pago"}
        ).assign(
            Estatus="Activo",
            **{"Tipo Documento": "Factura", "Moneda": "MXN"},
        )
        nomina = pd.DataFrame({
            "Fecha de Pago": ["2025-04-15"],
            "Total": [25.0],
            "Estatus": ["Activo"],
        })
        flujo = _balance_documental_mensual(
            None,
            None,
            None,
            None,
            nomina,
            rep_ing=(
                ingresos_rep.groupby(
                    ingresos_rep["Fecha_Cobro"].dt.to_period("M")
                )["Cobro_Efectivo"].sum(),
                None,
            ),
            rep_egr=(
                egresos_rep.groupby("Mes")["Monto_Num"].sum(),
                None,
            ),
            anios=tuple(ejercicios),
            pue_precalculados=(
                _valor_mxn_facturas(ingresos_flujo, "PUE"),
                _valor_mxn_facturas(egresos_flujo, "PUE"),
            ),
        )

        self.assertEqual(pagado_total, 110.0)
        self.assertEqual(cobrado_total, 180.0)
        self.assertEqual(egreso_total, 135.0)
        self.assertAlmostEqual(
            flujo["mensual"]["Balance"].sum(),
            cobrado_total - egreso_total,
        )

    def test_complement_reader_preserves_values_and_filters_with_reduced_intermediates(self):
        source = (
            b"UUID,Monto MXN,Fecha de Pago,Estatus,RFC Emisor,"
            b"Documento Relacionado,Forma de Pago\n"
            b"P1,100.126,2025-02-01,Activo,AAA010101AAA,ref-1,03\n"
            b"P2,-25.125,2025-01-01,Vigente,BBB010101BBB,ref-2,01\n"
            b"P3,200,2025-03-01,Cancelado,CCC010101CCC,ref-3,03\n"
            b"P4,broken,2025-04-01,Activo,DDD010101DDD,ref-4,03\n"
        )

        resultado, avisos = leer_complementos("complementos.csv", source)

        self.assertEqual(
            resultado.columns.tolist(),
            [
                "UUID", "RFC_Emisor", "Fecha_Cobro", "Monto_MXN",
                "Cobro_Efectivo", "UUID_DR", "Forma_Pago",
            ],
        )
        self.assertEqual(resultado["UUID"].tolist(), ["P2", "P1"])
        self.assertEqual(resultado["Monto_MXN"].tolist(), [-25.12, 100.13])
        self.assertEqual(resultado["Cobro_Efectivo"].tolist(), [-25.12, 100.13])
        self.assertEqual(resultado["UUID_DR"].tolist(), ["REF-2", "REF-1"])
        self.assertTrue(any("1 filas descartadas por Estatus" in aviso for aviso in avisos))
        self.assertTrue(any("1 filas con" in aviso and "Monto MXN" in aviso for aviso in avisos))

    def test_complement_reader_accepts_underscored_related_invoice_uuid(self):
        source = (
            b"UUID,Monto MXN,Fecha de Pago,UUID_DR\n"
            b"P1,25.00,2025-02-01,REF-1\n"
        )

        resultado, _ = leer_complementos("complementos.csv", source)

        self.assertEqual(resultado["UUID_DR"].tolist(), ["REF-1"])

    def test_income_complement_annual_breakdown_uses_payment_year_without_invoice_uuid_match(self):
        complements = pd.DataFrame({
            "Fecha_Cobro": pd.to_datetime(["2025-01-01", "2025-12-31", "2026-01-01"]),
            "Cobro_Efectivo": [10.25, -2.0, 4.0],
            "UUID_DR": ["NOT-LOADED", "ALSO-NOT-LOADED", "OTHER"],
        })
        invoices = pd.DataFrame({
            "Es_NCR": [False],
            "Fecha": pd.to_datetime(["2024-12-31"]),
            "Metodo_Pago": ["PPD"],
            "Total": [50.0],
        })

        monthly = resumen_mensual(invoices, complements, [2025, 2026])
        annual = matriz_anual(
            monthly,
            pd.DataFrame(columns=["NCR_Total", "NCR_PUE", "NCR_PPD"]),
        )

        self.assertEqual(monthly.loc["2025-01", "Cobrado_PPD"], 10.25)
        self.assertEqual(monthly.loc["2025-12", "Cobrado_PPD"], -2.0)
        self.assertEqual(annual.loc["2025", "Complementos de Pago Emitidos"], 8.25)
        self.assertEqual(annual.loc["2026", "Complementos de Pago Emitidos"], 4.0)

    def test_columnas_archivo_parquet_reads_schema_without_loading_rows(self):
        source = pd.DataFrame({
            "UUID": ["A"],
            "Fecha y Hora": ["2025-01-01"],
            "Unused": ["not loaded"],
        })
        parquet = self._parquet_bytes(source)
        with patch(
            "core.loader.pd.read_parquet",
            side_effect=AssertionError("No debe cargar filas para leer encabezados."),
        ):
            columnas = _columnas_archivo(
                "facturas.parquet", parquet, "test-version"
            )

        self.assertEqual(columnas, ["UUID", "Fecha y Hora", "Unused"])

    def test_excluir_cfdis_divisas_does_not_mutate_input_dataframes(self):
        facturas = pd.DataFrame({
            "UUID": ["MATCH", "KEEP"],
            "Fecha": pd.to_datetime(["2025-01-01", "2025-01-02"]),
            "Total": [100.0, 200.0],
            "Es_NCR": [False, False],
        })
        productos = pd.DataFrame({
            "Clave": ["84121600"],
            "Fecha": ["2025-01-01"],
            "Importe": [100.0],
        })
        facturas_originales = facturas.copy(deep=True)
        productos_originales = productos.copy(deep=True)

        resultado, uuids, estadisticas = excluir_cfdis_divisas(
            facturas, productos
        )

        self.assertEqual(resultado["UUID"].tolist(), ["KEEP"])
        self.assertEqual(uuids, {"MATCH"})
        self.assertEqual(estadisticas["coincidencias"], 1)
        pd.testing.assert_frame_equal(facturas, facturas_originales)
        pd.testing.assert_frame_equal(productos, productos_originales)

    def test_received_currency_fallback_leaves_date_amount_collisions_unmatched(self):
        facturas = pd.DataFrame({
            "UUID": ["SUPPLIER-A", "SUPPLIER-B"],
            "Fecha": pd.to_datetime(["2025-01-01", "2025-01-01"]),
            "Total": [100.0, 100.0],
            "Es_NCR": [False, False],
        })
        productos = pd.DataFrame({
            "Clave": ["84121600"],
            "Fecha": ["2025-01-01"],
            "Importe": [100.0],
        })

        resultado, uuids, estadisticas = excluir_cfdis_divisas(
            facturas, productos
        )

        self.assertEqual(resultado["UUID"].tolist(), ["SUPPLIER-A", "SUPPLIER-B"])
        self.assertEqual(uuids, set())
        self.assertEqual(estadisticas["ambiguos"], 1)

    def test_currency_operations_use_only_configured_sat_prefixes(self):
        claves = list(CLAVES_DIVISAS_EXCLUIR) + [
            "841216000",
            "84121608",
            "841216",
            "10101010",
        ]
        products = pd.DataFrame({
            "Clave": claves,
            "Descripcion": ["Compra USD"] * len(claves),
            "Fecha": ["2025-01-15"] * len(claves),
            "RFC Emisor": ["SUPPLIER"] * len(claves),
            "Razon Social Emisor": ["Proveedor"] * len(claves),
            "Cantidad": [1] * len(claves),
            "Valor Unitario": [18.5] * len(claves),
            "Importe": [18.5] * len(claves),
            "Moneda": ["USD"] * len(claves),
        })

        resultado = _operaciones_divisas_cache(
            "productos.csv",
            products.to_csv(index=False).encode("utf-8"),
            "test-version",
        )

        self.assertEqual(
            set(resultado["Clave"]),
            set(CLAVES_DIVISAS_EXCLUIR),
        )

    def test_received_currency_exclusion_uses_only_requested_prefixes_and_uuid(self):
        uuids = [f"DIVISA-{i}" for i in range(8)]
        facturas = pd.DataFrame({
            "UUID": uuids + ["OTRA-CLAVE"],
            "Total": [100.0] * 9,
            "Es_NCR": [False] * 9,
        })
        productos = pd.DataFrame({
            "UUID CFDI Recibido": uuids + ["OTRA-CLAVE"],
            "Clave": [f"841216{i:02d}" for i in range(8)] + ["84121608"],
        })

        resultado, uuids_excluidos, estadisticas = excluir_cfdis_divisas(
            facturas, productos
        )

        self.assertEqual(uuids_excluidos, set(uuids))
        self.assertEqual(resultado["UUID"].tolist(), ["OTRA-CLAVE"])
        self.assertEqual(estadisticas["conceptos"], 8)
        self.assertEqual(estadisticas["cfdis_excluidos"], 8)

    def test_upload_scopes_do_not_delete_each_others_files(self):
        class UploadedFile(BytesIO):
            name = "sample.csv"
            size = 25

            def __init__(self, file_id):
                super().__init__(b"UUID,Unused\nA,some-value\n")
                self.file_id = file_id

        session_state = {}
        with TemporaryDirectory() as temp_dir:
            with (
                patch("core.loader.tempfile.gettempdir", return_value=temp_dir),
                patch("core.loader.st.session_state", session_state),
            ):
                ingresos = materializar_archivos_subidos(
                    [UploadedFile("upload-ingresos")], scope="main_ingresos"
                )[0]
                egresos = materializar_archivos_subidos(
                    [UploadedFile("upload-egresos")], scope="main_egresos"
                )[0]

                materializar_archivos_subidos([], scope="main_nomina")
                self.assertTrue(ingresos.contenido.path.is_file())
                self.assertTrue(egresos.contenido.path.is_file())

                materializar_archivos_subidos([], scope="main_ingresos")
                self.assertFalse(ingresos.contenido.path.exists())
                self.assertTrue(egresos.contenido.path.is_file())

                materializar_archivos_subidos([], scope="main_egresos")
                self.assertFalse(egresos.contenido.path.exists())

    def test_parquet_reader_passes_only_requested_columns_to_pandas(self):
        source = pd.DataFrame({
            "UUID CFDI Emitido": ["A"],
            "Clave SAT": ["10101010"],
            "Fecha": ["2025-01-01"],
            "Importe": [100],
            "Unused": ["not loaded"],
        })
        original_read_parquet = pd.read_parquet
        with patch(
            "core.loader.pd.read_parquet", wraps=original_read_parquet
        ) as read_parquet:
            result = _leer_archivo_clase_sat(
                "productos.parquet",
                self._parquet_bytes(source),
                ("UUID CFDI Emitido", "Clave SAT", "Fecha", "Importe"),
            )

        self.assertEqual(
            read_parquet.call_args.kwargs["columns"],
            ["UUID CFDI Emitido", "Clave SAT", "Fecha", "Importe"],
        )
        self.assertEqual(
            result.columns.tolist(),
            ["UUID CFDI Emitido", "Clave SAT", "Fecha", "Importe"],
        )

    def test_issued_parquet_batches_match_full_processing_and_deduplicate_local_tax(self):
        headers = pd.DataFrame({
            "UUID": ["A", "B"],
            "Estatus": ["Activo", "Activo"],
            "Tipo Documento": ["Factura", "Factura"],
            "Tipo de Cambio": [1, 1],
            "Unused header field": ["x", "y"],
        })
        first = pd.DataFrame({
            "UUID CFDI Emitido": ["A"],
            "Clave SAT": ["10101010"],
            "Fecha": ["2025-01-01"],
            "Importe": [100],
            "Importe Local Trasladado": [5],
            "Impuestos Trasladados": [16],
            "Impuestos Retenidos": [0],
            "Unused product field": ["large but irrelevant"],
        })
        second = pd.DataFrame({
            "UUID CFDI Emitido": ["A", "B"],
            "Clave SAT": ["10101010", "20251010"],
            "Fecha": ["2025-01-02", "2025-02-01"],
            "Importe": [200, 300],
            "Importe Local Trasladado": [7, 0],
            "Impuestos Trasladados": [32, 48],
            "Impuestos Retenidos": [0, 0],
            "Unused product field": ["x", "y"],
        })

        resultado = _emitidos_productos_cache(
            "productos.parquet",
            (
                ("productos-1.parquet", self._parquet_bytes(first)),
                ("productos-2.parquet", self._parquet_bytes(second)),
            ),
            "encabezados.parquet",
            self._parquet_bytes(headers),
            "test-version",
        )
        referencia = _resumir_productos_sat(
            emitidos_productos_sat(
                pd.concat([first, second], ignore_index=True),
                headers,
                incluir_detalle=False,
            )
        )

        pd.testing.assert_frame_equal(resultado, referencia, check_dtype=False)

    def test_received_parquet_batches_preserve_uuid_cross_and_summary_attributes(self):
        headers = pd.DataFrame({
            "UUID": ["R1", "R2"],
            "Estatus": ["Activo", "Activo"],
            "Tipo Documento": ["Factura", "Factura"],
            "Tipo de Cambio": [20, 1],
            "Unused header field": ["x", "y"],
        })
        first = pd.DataFrame({
            "UUID CFDI Recibido": ["R1"],
            "Codigo SAT": ["10101010"],
            "Fecha": ["2025-01-01"],
            "Importe": [100],
            "Moneda": ["USD"],
            "Tipo de Cambio": [0],
            "Impuestos Trasladados": [10],
            "Impuestos Retenidos": [0],
            "Importe Local Trasladado": [3],
            "Unused product field": ["x"],
        })
        second = pd.DataFrame({
            "UUID CFDI Recibido": ["R1", "R2"],
            "Codigo SAT": ["10101010", "20251010"],
            "Fecha": ["2025-01-02", "2025-02-01"],
            "Importe": [50, 200],
            "Moneda": ["USD", "MXN"],
            "Tipo de Cambio": [0, 0],
            "Impuestos Trasladados": [5, 32],
            "Impuestos Retenidos": [0, 0],
            "Importe Local Trasladado": [7, 0],
            "Unused product field": ["y", "z"],
        })

        resultado = _egresos_productos_cache(
            "productos-recibidos.parquet",
            (
                ("productos-recibidos-1.parquet", self._parquet_bytes(first)),
                ("productos-recibidos-2.parquet", self._parquet_bytes(second)),
            ),
            "encabezados-recibidos.parquet",
            self._parquet_bytes(headers),
            "test-version",
        )
        referencia = _resumir_productos_sat(
            egresos_productos_sat(
                pd.concat([first, second], ignore_index=True), headers
            )
        )

        pd.testing.assert_frame_equal(resultado, referencia, check_dtype=False)
        self.assertEqual(resultado.attrs["filas_sin_cruce"], 0)
        self.assertEqual(resultado.attrs["comprobantes_sin_cruce"], 0)

    def test_received_parquet_partida_batch_keeps_cross_file_continuations(self):
        headers = pd.DataFrame({
            "UUID": ["R1"],
            "Estatus": ["Activo"],
            "Tipo Documento": ["Factura"],
            "Tipo de Cambio": [1],
            "Fecha": ["2025-01-01"],
            "RFC Emisor": ["SUP"],
            "Moneda": ["MXN"],
            "SubTotal": [200],
            "Total": [220],
        })
        first = pd.DataFrame({
            "Codigo SAT": ["10101010"],
            "Fecha": ["2025-01-01"],
            "RFC Emisor": ["SUP"],
            "Importe": [100],
            "Moneda": ["MXN"],
            "Impuestos Trasladados": [10],
            "Impuestos Retenidos": [0],
            "Partida": [1],
        })
        second = pd.DataFrame({
            "Codigo SAT": ["10101010"],
            "Fecha": ["2025-01-01"],
            "RFC Emisor": ["SUP"],
            "Importe": [100],
            "Moneda": ["MXN"],
            "Impuestos Trasladados": [10],
            "Impuestos Retenidos": [0],
            "Partida": [2],
        })

        resultado = _egresos_productos_cache(
            "productos-recibidos.parquet",
            (
                ("productos-recibidos-1.parquet", self._parquet_bytes(first)),
                ("productos-recibidos-2.parquet", self._parquet_bytes(second)),
            ),
            "encabezados-recibidos.parquet",
            self._parquet_bytes(headers),
            "test-version",
        )
        referencia = _resumir_productos_sat(
            egresos_productos_sat(pd.concat([first, second], ignore_index=True), headers)
        )

        pd.testing.assert_frame_equal(resultado, referencia, check_dtype=False)

    def test_product_exchange_rate_priority_and_mxn_default(self):
        factor, usa_dof = _factor_mxn_productos(
            pd.Series(["", "USD", "USD", "USD", "USD"]),
            pd.Series([0, 18, 0, np.nan, 0]),
            pd.Series([np.nan, 19, 19, np.nan, 0]),
            pd.Series([20, 20, 20, 21, 0]),
        )

        self.assertEqual(factor.iloc[:4].tolist(), [1, 18, 19, 21])
        self.assertTrue(usa_dof.iloc[3])
        self.assertTrue(pd.isna(factor.iloc[4]))

    def test_issued_products_use_active_invoice_uuid_and_mxn_amounts(self):
        headers = pd.DataFrame({
            "UUID": ["A", "B", "C", "D"],
            "Estatus": ["Activo", "Activo", "Activo", "Cancelado"],
            "Tipo Documento": ["Factura", "Factura", "NCR", "Factura"],
            "Tipo de Cambio": [20, 19, 18, 17],
        })
        products = pd.DataFrame({
            "UUID CFDI Emitido": ["A", "A", "B", "C", "D", "X"],
            "Clave": ["10101010"] * 6,
            "Fecha": ["2025-01-01"] * 6,
            "Estatus": ["Activo"] * 6,
            "Tipo Documento": ["Factura"] * 6,
            "Importe": [100] * 6,
            "Descuento": [10, 10, 0, 0, 0, 0],
            "Moneda": ["MXN", "USD", "USD", "USD", "USD", "USD"],
            "Tipo de Cambio": [0] * 6,
            "Tipo de Cambio DOF": [21] * 6,
            "Impuestos Trasladados": [15] * 6,
            "Impuestos Retenidos": [2] * 6,
        })

        result = emitidos_productos_sat(products, headers)

        self.assertEqual(result["UUID"].tolist(), ["A", "A", "B"])
        self.assertEqual(result["Tipo_Cambio_Aplicado"].tolist(), [1, 20, 19])
        self.assertEqual(result.loc[1, "SubTotal_Neto_MXN"], 1800)
        self.assertEqual(result.loc[1, "Monto_MXN"], 2060)
        self.assertEqual(result["Clase"].tolist(), ["10101010"] * 3)
        self.assertEqual(result.attrs["filas_sin_cruce"], 1)
        detalle = result.attrs["detalle_partidas_sin_cruce"]
        self.assertEqual(detalle["UUID CFDI Emitido"].tolist(), ["X"])
        self.assertEqual(detalle["Clave"].tolist(), ["10101010"])

    def test_issued_products_accept_ccr_rows_and_prefer_sat_key(self):
        headers = pd.DataFrame({
            "UUID": ["A"],
            "Estatus": ["Activo"],
            "Tipo Documento": ["Factura"],
            "Tipo de Cambio": [1],
        })
        products = pd.DataFrame({
            "UUID CFDI Emitido": ["A"],
            "Clave": ["INTERNAL-CODE"],
            "Clave SAT": ["10101010"],
            "Fecha": ["2025-01-01"],
            "Importe": [100],
            "Descuento": [0],
            "Moneda": ["MXN"],
            "Tipo de Cambio": [0],
            "Impuestos Trasladados": [16],
            "Impuestos Retenidos": [0],
        })

        result = emitidos_productos_sat(products, headers)

        self.assertEqual(len(result), 1)
        self.assertEqual(result.iloc[0]["Clave"], "10101010")
        self.assertEqual(result.iloc[0]["Clase"], "10101010")
        self.assertEqual(result.iloc[0]["Monto_MXN"], 116)

    def test_issued_currency_exchange_products_exclude_linked_invoice_uuid(self):
        invoices = pd.DataFrame({
            "UUID": ["A", "B", "C"],
            "Fecha": pd.to_datetime(["2025-01-01", "2025-02-01", "2025-03-01"]),
            "Total": [1000, 2000, 3000],
            "Es_NCR": [False, False, False],
        })
        products = pd.DataFrame({
            "UUID CFDI Emitido": ["B", "C"],
            "Clave": ["10101010", "84121600"],
            "Clave SAT": ["84121600", "10101010"],
        })

        result, uuids, stats = excluir_cfdis_divisas_emitidos(invoices, products)

        self.assertEqual(uuids, {"B"})
        self.assertEqual(result["UUID"].tolist(), ["A", "C"])
        self.assertEqual(stats["partidas"], 1)
        self.assertEqual(stats["facturas_excluidas"], 1)

    def test_currency_exclusion_uses_only_the_nine_requested_codes(self):
        claves = [f"841216{i:02d}" for i in range(8)]
        uuids = [f"DIVISA-{i}" for i in range(8)]
        facturas = pd.DataFrame({
            "UUID": uuids + ["OTRA-CLAVE"],
            "Total": [100.0] * 9,
            "Es_NCR": [False] * 9,
        })
        productos = pd.DataFrame({
            "UUID CFDI Emitido": uuids + ["OTRA-CLAVE"],
            "Clave SAT": claves + ["84121608"],
        })

        resultado, uuids_excluidos, estadisticas = excluir_cfdis_divisas_emitidos(
            facturas, productos
        )

        self.assertEqual(uuids_excluidos, set(uuids))
        self.assertEqual(resultado["UUID"].tolist(), ["OTRA-CLAVE"])
        self.assertEqual(estadisticas["partidas"], 8)
        self.assertEqual(estadisticas["facturas_excluidas"], 8)

    def test_linked_payment_complements_are_removed_by_related_invoice_uuid(self):
        complementos = pd.DataFrame({
            "UUID DR": ["DIVISA-1", "NORMAL-1", "DIVISA-2"],
            "Monto MXN": [100.0, 200.0, 300.0],
        })

        resultado, excluidos = excluir_complementos_de_cfdis(
            complementos, {"DIVISA-1", "DIVISA-2"}
        )

        self.assertEqual(resultado["UUID DR"].tolist(), ["NORMAL-1"])
        self.assertEqual(excluidos, 2)

    def test_issued_product_detail_excludes_every_line_of_currency_invoice(self):
        headers = pd.DataFrame({
            "UUID": ["DIVISA", "NORMAL"],
            "Estatus": ["Activo", "Activo"],
            "Tipo Documento": ["Factura", "Factura"],
            "Tipo de Cambio": [1, 1],
        })
        products = pd.DataFrame({
            "UUID CFDI Emitido": ["DIVISA", "DIVISA", "NORMAL"],
            "Clave": ["10101010", "84121600", "84121608"],
            "Fecha": ["2025-01-01"] * 3,
            "Importe": [100, 50, 25],
            "Descuento": [0, 0, 0],
            "Moneda": ["MXN"] * 3,
            "Tipo de Cambio": [1] * 3,
            "Impuestos Trasladados": [0] * 3,
            "Impuestos Retenidos": [0] * 3,
        })

        resultado = emitidos_productos_sat(products, headers)

        self.assertEqual(resultado["UUID"].tolist(), ["NORMAL"])
        self.assertEqual(resultado["Clase"].tolist(), ["84121608"])
        self.assertEqual(resultado.attrs["comprobantes_divisas_excluidos"], 1)

    def test_received_product_detail_excludes_every_line_of_currency_invoice(self):
        headers = pd.DataFrame({
            "UUID": ["DIVISA", "NORMAL"],
            "Estatus": ["Activo", "Activo"],
            "Tipo Documento": ["Factura", "Factura"],
            "Tipo de Cambio": [1, 1],
        })
        products = pd.DataFrame({
            "UUID CFDI Recibido": ["DIVISA", "DIVISA", "NORMAL"],
            "Codigo SAT": ["10101010", "84121600", "84121608"],
            "Fecha": ["2025-01-01"] * 3,
            "Importe": [100, 50, 25],
            "Descuento": [0, 0, 0],
            "Moneda": ["MXN"] * 3,
            "Tipo de Cambio": [1] * 3,
            "Impuestos Trasladados": [0] * 3,
            "Impuestos Retenidos": [0] * 3,
        })

        resultado = egresos_productos_sat(products, headers)

        self.assertEqual(resultado["UUID"].tolist(), ["NORMAL"])
        self.assertEqual(resultado["Clase"].tolist(), ["84121608"])

    def test_received_products_prefer_header_rate_to_dof(self):
        headers = pd.DataFrame({
            "UUID": ["R1", "R2"],
            "Estatus": ["Activo", "Cancelado"],
            "Tipo Documento": ["Factura", "Factura"],
            "Tipo de Cambio": [19, 17],
        })
        products = pd.DataFrame({
            "UUID CFDI Recibido": ["R1", "R2"],
            "Codigo SAT": ["10101010"] * 2,
            "Fecha": ["2025-01-01"] * 2,
            "Importe": [100] * 2,
            "Moneda": ["USD"] * 2,
            "Tipo de Cambio": [0] * 2,
            "Tipo de Cambio DOF": [21] * 2,
            "Impuestos Trasladados": [15] * 2,
            "Impuestos Retenidos": [2] * 2,
        })

        result = egresos_productos_sat(products, headers)

        self.assertEqual(len(result), 1)
        self.assertEqual(result.iloc[0]["Clase"], "10101010")
        self.assertEqual(result.iloc[0]["Tipo_Cambio_Aplicado"], 19)
        self.assertEqual(result.iloc[0]["SubTotal_Neto_MXN"], 1900)
        self.assertEqual(result.iloc[0]["Monto_MXN"], 2147)

    def test_received_products_without_uuid_inherit_header_rate_by_partida(self):
        headers = pd.DataFrame({
            "UUID": ["R1"],
            "Estatus": ["Activo"],
            "Tipo Documento": ["Factura"],
            "Fecha": ["2025-01-01"],
            "RFC Emisor": ["SUP"],
            "Moneda": ["USD"],
            "SubTotal": [200],
            "Total": [220],
            "Tipo de Cambio": [20],
        })
        products = pd.DataFrame({
            "Codigo SAT": ["10101010", "10101010"],
            "Fecha": ["2025-01-01", "2025-01-01"],
            "RFC Emisor": ["SUP", "SUP"],
            "Importe": [100, 100],
            "Descuento": [0, 0],
            "Moneda": ["USD", "USD"],
            "Tipo de Cambio": [0, 0],
            "Tipo de Cambio DOF": [21, 21],
            "Impuestos Trasladados": [10, 10],
            "Impuestos Retenidos": [0, 0],
            "Partida": [1, 2],
        })

        result = egresos_productos_sat(products, headers)

        self.assertEqual(result["Tipo_Cambio_Aplicado"].tolist(), [20, 20])
        self.assertEqual(result["SubTotal_Neto_MXN"].sum(), 4000)
        self.assertEqual(result["Monto_MXN"].sum(), 4400)

    def test_invoice_headers_use_mxn_columns_or_received_fallback(self):
        emitted_csv = (
            b"UUID,Fecha y Hora,RFC Emisor,Nombre Emisor,Estatus,Tipo Documento,"
            b"Metodo de Pago,Total,Total MXN TC,Subtotal MXN TC\n"
            b"E1,2025-01-01,X,Y,Activo,Factura,PUE,100,2000,1800\n"
        )
        emitted, _ = leer_facturas("SAT CFDIs Emitidos.csv", emitted_csv)
        self.assertEqual(emitted.iloc[0]["Total"], 2000)
        self.assertEqual(emitted.iloc[0]["SubTotal"], 1800)
        self.assertEqual(emitted.iloc[0]["SubTotal_MXN"], 1800)
        self.assertAlmostEqual(emitted.iloc[0]["Factor_SubTotal"], 0.9)

        received_csv = (
            b"UUID,Fecha y Hora,RFC Emisor,Nombre Emisor,Estatus,Tipo Documento,"
            b"Metodo de Pago,Total,Total MXN TC,SubTotal,Moneda,Tipo de Cambio\n"
            b"R1,2025-01-01,X,Y,Activo,Factura,PUE,100,1900,80,USD,19\n"
            b"R2,2025-01-01,X,Y,Activo,Factura,PUE,100,,80,USD,0\n"
        )
        received, _ = leer_facturas_egresos(
            "SAT CFDIs Recibidos.csv", received_csv
        )
        converted, excluded = facturas_a_mxn(received)
        self.assertEqual(converted.loc[converted["UUID"] == "R1", "Total"].iloc[0], 1900)
        self.assertEqual(converted.loc[converted["UUID"] == "R1", "SubTotal_MXN"].iloc[0], 1520)
        self.assertAlmostEqual(
            converted.loc[converted["UUID"] == "R1", "Factor_SubTotal"].iloc[0],
            0.8,
        )
        self.assertTrue(pd.isna(received.loc[received["UUID"] == "R2", "Total"]).all())
        self.assertEqual(excluded, 1)

    def test_subtotal_mxn_and_complement_factor_are_propagated(self):
        emitted_csv = (
            b"UUID,Fecha y Hora,RFC Emisor,Nombre Emisor,Estatus,Tipo Documento,"
            b"Metodo de Pago,Total,Total MXN TC,SubTotal\n"
            b"E1,2025-01-01,X,Y,Activo,Factura,PPD,100,2000,80\n"
        )
        emitted, _ = leer_facturas("SAT CFDIs Emitidos.csv", emitted_csv)
        self.assertEqual(emitted.iloc[0]["SubTotal_MXN"], 1600)
        self.assertAlmostEqual(emitted.iloc[0]["Factor_SubTotal"], 0.8)

        complementos = pd.DataFrame({
            "UUID_DR": ["E1", "SIN_FACTURA"],
            "Cobro_Efectivo": [1000.0, 500.0],
        })
        result = aplicar_factor_subtotal_complementos(complementos, emitted)
        self.assertEqual(result["Cobro_SubTotal"].tolist(), [800.0, 500.0])

        sin_relacion = pd.DataFrame({"Cobro_Efectivo": [300.0]})
        result_sin_relacion = aplicar_factor_subtotal_complementos(
            sin_relacion, emitted
        )
        self.assertEqual(result_sin_relacion["Cobro_SubTotal"].tolist(), [300.0])

    def test_nomina_uses_perceptions_and_payment_date_for_billing_and_flow(self):
        nomina = pd.DataFrame({
            "Estatus": ["Activo", "Activo"],
            "Fecha de Certificación": ["2025-01-10", "2025-02-10"],
            "Fecha de Pago": ["2025-01-20", "2025-02-20"],
            "Total Percepciones": [1000.0, 2000.0],
            "Total": [900.0, 1800.0],
        })
        periodos = pd.period_range("2025-01", periods=2, freq="M")

        facturacion_neta, motivo_facturacion_neta = _nomina_egresos_mensual_mxn(
            nomina,
            periodos,
            col_importe="Total Percepciones",
            fecha_preferida="pago",
        )
        flujo, motivo_flujo = _nomina_egresos_mensual_mxn(
            nomina,
            periodos,
            col_importe="Total Percepciones",
            fecha_preferida="pago",
        )

        self.assertIsNone(motivo_facturacion_neta)
        self.assertIsNone(motivo_flujo)
        self.assertEqual(facturacion_neta.tolist(), [1000.0, 2000.0])
        self.assertEqual(flujo.tolist(), [1000.0, 2000.0])

    def test_nomina_reader_keeps_total_perceptions(self):
        nomina_csv = (
            b"UUID,Fecha Pago,Estatus,Total Percepciones,Total\n"
            b"N1,2021-01-04,Activo,9699.27,9699.27\n"
        )

        nomina = leer_archivo("SAT CFDI Nomina.csv", nomina_csv)

        self.assertIn("Total Percepciones", nomina.columns)
        self.assertEqual(nomina.iloc[0]["Total Percepciones"], 9699.27)

    def test_outgoing_payment_subtotal_and_chart_difference_include_payroll(self):
        facturas = pd.DataFrame({
            "UUID": ["E1"],
            "Factor_SubTotal": [0.8],
        })
        pagos = pd.DataFrame({
            "Monto MXN": [1000.0],
            "Fecha Pago": ["2025-01-15"],
            "Documento Relacionado": [" E 1 "],
            "Estatus": ["Activo"],
        })
        preparados = preparar_complementos_egresos(
            pagos,
            "Monto MXN",
            "Fecha Pago",
            facturas=facturas,
        )
        self.assertEqual(preparados.iloc[0]["Pago_SubTotal"], 800.0)

        periodos = pd.period_range("2025-01", periods=1, freq="M")
        figura = _figura_ingresos_egresos(
            periodos,
            pd.Series([1000.0], index=periodos),
            pd.Series([600.0], index=periodos),
            egresos_nomina=pd.Series([200.0], index=periodos),
        )
        self.assertEqual(len(figura.data), 3)
        self.assertEqual(figura.data[1].name, "Egresos")
        self.assertEqual(figura.data[1].y.tolist(), [-800.0])
        self.assertEqual(figura.data[2].y.tolist(), [200.0])

    def test_edag_net_billing_january_includes_payroll(self):
        periodos = pd.period_range("2021-01", periods=1, freq="M")
        fac_ing = pd.DataFrame({
            "Fecha": pd.to_datetime(["2021-01-15"]),
            "SubTotal_MXN": [15072760.33],
            "Es_NCR": [False],
        })
        fac_egr = pd.DataFrame({
            "Fecha": pd.to_datetime(["2021-01-15"]),
            "SubTotal_MXN": [7556507.04],
            "Es_NCR": [False],
        })
        nomina = pd.Series([6796169.40], index=periodos)

        ingresos, egresos, diferencia = _calcular_facturacion_neta_mensual(
            fac_ing,
            fac_egr,
            periodos,
            nomina,
        )

        self.assertAlmostEqual(ingresos.loc["2021-01"], 15072760.33, places=2)
        self.assertAlmostEqual(egresos.loc["2021-01"], 14352676.44, places=2)
        self.assertAlmostEqual(diferencia.loc["2021-01"], 720083.89, places=2)

    def test_issued_sat_export_without_issuer_rfc_does_not_use_customer_rfc(self):
        emitted_csv = (
            b"UUID,Fecha y Hora,RFC Receptor,Razon Social,Estatus,Tipo Documento,"
            b"Metodo de Pago,Total,Total MXN TC\n"
            b"E1,2025-01-01,CUSTOMER1,Cliente Uno,Activo,Factura,PUE,100,2000\n"
        )

        emitted, _ = leer_facturas(
            "SAT CFDIs Emitidos Nuevo CCR.csv", emitted_csv
        )

        self.assertEqual(emitted.iloc[0]["Total"], 2000)
        self.assertEqual(emitted.iloc[0]["RFC_Receptor"], "CUSTOMER1")
        self.assertEqual(emitted.iloc[0]["Nombre_Receptor"], "Cliente Uno")
        self.assertEqual(emitted.iloc[0]["RFC_Emisor"], "")

    def test_annual_ppd_cache_reprocesses_updated_ccr_invoice_file(self):
        _anual_ppd_cache.clear()
        self.addCleanup(_anual_ppd_cache.clear)

        invalid_invoice = (
            b"Fecha y Hora,RFC Receptor,Razon Social,Estatus,Tipo Documento\n"
            b"2025-01-15,CUSTOMER1,Cliente Uno,Activo,Factura\n"
        )
        complement = (
            b"UUID,Monto MXN,Fecha de Pago\n"
            b"PAY1,2000,2025-02-01\n"
        )
        args = ("clientes", ("emitidos.csv", invalid_invoice),
                ("complementos.csv", complement), (2025,), "cache-test")
        failed, error = _anual_ppd_cache(*args)
        self.assertIsNone(failed)
        self.assertIsNotNone(error)

        valid_invoice = (
            b"UUID,Fecha y Hora,RFC Receptor,Razon Social,Estatus,Tipo Documento,"
            b"Metodo de Pago,Total,Total MXN TC,Moneda\n"
            b"E1,2025-01-15,CUSTOMER1,Cliente Uno,Activo,Factura,PPD,100,2000,USD\n"
        )
        result, error = _anual_ppd_cache(
            "clientes", ("emitidos.csv", valid_invoice),
            ("complementos.csv", complement), (2025,), "cache-test"
        )

        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertEqual(result.iloc[0]["Facturación PPD"], 2000)
        self.assertEqual(result.iloc[0]["Complementos"], 2000)

    def test_annual_ppd_uses_shared_normalized_invoice_dataframe(self):
        facturas = pd.DataFrame({
            "Fecha": pd.to_datetime(["2025-01-15"]),
            "Es_NCR": [False],
            "Metodo_Pago": ["PPD"],
            "Total": [2000.0],
            "UUID": ["E1"],
        })
        complementos = pd.DataFrame({
            "Fecha_Cobro": pd.to_datetime(["2025-02-01"]),
            "Cobro_Efectivo": [2000.0],
            "UUID_DR": ["E1"],
        })

        with (
            patch(
                "core.finance_logic._facturas_cache",
                side_effect=AssertionError("facturas se deben reutilizar"),
            ),
            patch(
                "core.finance_logic._complementos_cache",
                return_value=(complementos, None),
            ),
        ):
            resultado = anual_ppd_clientes(
                _ArchivoMem("emitidos.csv", b""),
                _ArchivoMem("complementos.csv", b""),
                (2025,),
                facturas=facturas,
            )

        self.assertEqual(resultado.iloc[0]["Facturación PPD"], 2000)
        self.assertEqual(resultado.iloc[0]["Complementos"], 2000)

    def test_analysis_years_use_shared_normalized_invoice_dataframe(self):
        _anios_analisis_cache.clear()
        self.addCleanup(_anios_analisis_cache.clear)
        facturas = pd.DataFrame({
            "Fecha": pd.to_datetime(["2025-01-15"]),
            "Es_NCR": [False],
        })

        with patch(
            "core.loader._facturas_cache",
            side_effect=AssertionError("facturas se deben reutilizar"),
        ):
            anios = anios_5_archivos(
                _ArchivoMem("emitidos.csv", b""),
                None,
                facturas_emitidas=facturas,
                facturas_emitidas_proporcionada=True,
            )

        self.assertEqual(anios, (2021, 2022, 2023, 2024, 2025))

    def test_income_dashboard_caches_reprocess_updated_ccr_invoice_file(self):
        _concentracion_cache.clear()
        _resumen_sf_cache.clear()
        self.addCleanup(_concentracion_cache.clear)
        self.addCleanup(_resumen_sf_cache.clear)

        invalid_invoice = (
            b"Fecha y Hora,RFC Receptor,Razon Social,Estatus,Tipo Documento\n"
            b"2025-01-15,CUSTOMER1,Cliente Uno,Activo,Factura\n"
        )
        valid_invoice = (
            b"UUID,Fecha y Hora,RFC Receptor,Razon Social,Estatus,Tipo Documento,"
            b"Metodo de Pago,Total,Total MXN TC,Moneda\n"
            b"E1,2025-01-15,CUSTOMER1,Cliente Uno,Activo,Factura,PPD,100,2000,USD\n"
        )
        file_name = "emitidos.csv"
        args = (file_name, invalid_invoice)
        bad_concentracion = _concentracion_cache(args, (2025,), "cache-test")
        bad_resumen = _resumen_sf_cache(args, (2025,), "cache-test")
        self.assertIsNotNone(bad_concentracion["motivo"])
        self.assertIsNotNone(bad_resumen["motivo"])

        args = (file_name, valid_invoice)
        concentracion = _concentracion_cache(args, (2025,), "cache-test")
        resumen = _resumen_sf_cache(args, (2025,), "cache-test")

        self.assertIsNone(concentracion["motivo"])
        self.assertEqual(concentracion["total_general"], 2000)
        self.assertIsNone(resumen["motivo"])
        self.assertIn(2025, resumen["anios"])

    def test_module_classifier_distinguishes_issued_products_from_received(self):
        emitted_products = (
            b"UUID CFDI Emitido,Clave SAT,Fecha,Importe,Impuestos Trasladados,"
            b"Impuestos Retenidos\n"
            b"E1,10101010,2025-01-15,100,16,0\n"
        )
        received_products = (
            b"UUID CFDI Recibido,Codigo SAT,Fecha,Importe,Impuestos Trasladados,"
            b"Impuestos Retenidos\n"
            b"R1,10101010,2025-01-15,100,16,0\n"
        )

        self.assertEqual(
            _clasificar_base_clase_sat(
                "CFDIs Emitidos Productos (6) Nuevo CCR.csv",
                emitted_products,
                "classifier-test",
            ),
            "emitidos",
        )
        self.assertEqual(
            _clasificar_base_clase_sat(
                "CFDI Recibidos Productos CCR Nuevo.csv",
                received_products,
                "classifier-test",
            ),
            "egresos",
        )

    def test_module_classifier_accepts_materialized_upload_reference(self):
        class UploadedFile(BytesIO):
            name = "CFDIs Recibidos Productos.csv"
            file_id = "classifier-materialized-upload"
            size = 120

        uploaded = UploadedFile(
            b"UUID CFDI Recibido,Codigo SAT,Fecha,Importe,"
            b"Impuestos Trasladados,Impuestos Retenidos\n"
            b"R1,10101010,2025-01-15,100,16,0\n"
        )
        with TemporaryDirectory() as temp_dir:
            with (
                patch("core.loader.tempfile.gettempdir", return_value=temp_dir),
                patch("core.loader.st.session_state", {}),
            ):
                materialized = materializar_archivos_subidos(
                    [uploaded], scope="classifier-test"
                )[0]
                self.assertIsInstance(materialized.getvalue(), _ContenidoEnDisco)

                result = _clasificar_base_clase_sat(
                    materialized.name,
                    materialized.getvalue(),
                    "classifier-test",
                )

                self.assertEqual(result, "egresos")
                materializar_archivos_subidos([], scope="classifier-test")


if __name__ == "__main__":
    unittest.main()
