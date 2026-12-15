# Módulo 2: Auditoría Operativa de Ingresos
'''
Contiene la vista completa de Facturación Emitida e
Ingresos Corporativos (incluyendo su Vista Económica y concentraciones).
'''
import gc
import streamlit as st
import plotly.graph_objects as go
import pandas as pd
import numpy as np
from views.controls import barra_control
from utils import (dinero, _nb, _rango_base100, buscar_columna)
from components.pdf_generator import generate_modular_pdf

from components.charts import (_grafica_ingresos_gastos,
                               _layout_eco, _fig_facturacion_tiempo,
                               _fig_ingresos_facturados, _fig_pie_metodo_cobro,
                               _html_resumen_metodo_cobro, _fig_bump_anual, render_grafica,
                               _fig_poder_adquisitivo)

from core.loader import (obtener_anios_analisis, _facturas_cache, excluir_años_incompletos,
                         _complementos_cache, _facturas_egresos_cache, cargar_base,
                         preparar_complementos_egresos, _facturacion_anual_cache, _cargar_bases_economicas,
                         _columnas_archivo, _liberar_memoria_arrow, leer_archivo,
                         _partes_archivo_clase_sat, _preparar_archivos_cache)
from core.duckdb_engine import (
    column_expression,
    duckdb_session,
    parquet_paths,
    parquet_scan_sql,
    parquet_schema,
)

from config import (CODIGO_VERSION, REP_VACIO, VISTAS_MODULO, NOMBRE_FECHA,
                    AYUDA_TOTAL, CSS_VISTA_ECONOMICA, ETIQUETA_SELECTOR_SERIE,
                    MENSAJE_CARGA_ECONOMICA, AYUDA_TOP10_ANUAL, ESTADOS_INEGI,
                    CLAVES_DIVISAS_EXCLUIR)

from core.finance_logic import (resumen_mensual, ncr_por_año, complementos_vigentes,
                                excluir_complementos_de_cfdis, excluir_complementos_pue,
                                diferencia_ppd, excluir_cfdis_divisas,
                                aplicar_factor_subtotal_complementos,
                                matriz_anual, _preparar_concentracion, _pagos_por_factura,
                                _anio_base, _rebase, _desglose_cobros,_resumen_metodo_cobro_global,
                                _resumen_metodo_cobro, facturas_a_mxn,
                                _nomina_ingresos_mensual_mxn,
                                _nomina_egresos_mensual_mxn)
from debug_log import log_df, log_paso

_VERSION_CACHE_INGRESOS = "2026-12-15-facturacion-neta-nomina-percepciones"


@st.cache_data(show_spinner=False, max_entries=4, ttl=600)
def _uuids_divisas_emitidos_parquet_cache(
    _nombre: str, _contenido, file_hash: str
) -> tuple[list[str], int, int]:
    partes = _partes_archivo_clase_sat(_nombre, _contenido)
    rutas = parquet_paths(partes)
    if rutas is None:
        raise ValueError("La consulta DuckDB requiere archivos Parquet existentes.")

    with duckdb_session() as conexion:
        columnas = parquet_schema(conexion, rutas)
        expresion_clave = column_expression(columnas, ("Clave SAT", "Clave"))
        expresion_uuid = column_expression(columnas, ("UUID CFDI Emitido",))
        if expresion_clave == "NULL" or expresion_uuid == "NULL":
            raise ValueError(
                "Faltan columnas requeridas en el archivo de productos emitidos: "
                "Clave SAT o Clave, UUID CFDI Emitido."
            )
        filtro_claves = "clave IN (" + ", ".join(
            f"'{clave}'" for clave in CLAVES_DIVISAS_EXCLUIR
        ) + ")"
        consulta = f"""
            WITH productos AS (
                SELECT
                    regexp_replace(
                        trim(coalesce({expresion_clave}, '')), '\\.0$', ''
                    ) AS clave,
                    upper(trim(coalesce({expresion_uuid}, ''))) AS uuid
                FROM {parquet_scan_sql()}
            )
            SELECT
                count(*) FILTER (WHERE {filtro_claves}),
                count(*) FILTER (
                    WHERE ({filtro_claves})
                        AND uuid IN ('', 'NAN', 'NONE', '<NA>')
                )
            FROM productos
        """
        partidas, sin_uuid = conexion.execute(consulta, [rutas]).fetchone()
        uuids = conexion.execute(
            f"""
                WITH productos AS (
                    SELECT
                        regexp_replace(
                            trim(coalesce({expresion_clave}, '')), '\\.0$', ''
                        ) AS clave,
                        upper(trim(coalesce({expresion_uuid}, ''))) AS uuid
                    FROM {parquet_scan_sql()}
                )
                SELECT DISTINCT uuid
                FROM productos
                WHERE ({filtro_claves})
                    AND uuid NOT IN ('', 'NAN', 'NONE', '<NA>')
            """,
            [rutas],
        ).fetchall()
    return [fila[0] for fila in uuids], int(partidas), int(sin_uuid)


def _excluir_divisas_productos_emitidos(
    facturas: pd.DataFrame, archivo_productos
) -> tuple[pd.DataFrame, dict[str, int]]:
    nombre, contenido = _nb(archivo_productos)
    partes = _partes_archivo_clase_sat(nombre, contenido)

    uuids_divisas: set[str] = set()
    cantidad_partidas = 0
    partidas_sin_uuid = 0
    rutas_parquet = parquet_paths(partes)
    if rutas_parquet is not None:
        archivos, huella = _preparar_archivos_cache((nombre, contenido))
        uuids, cantidad_partidas, partidas_sin_uuid = (
            _uuids_divisas_emitidos_parquet_cache(
                archivos[0][0], archivos[0][1], huella
            )
        )
        uuids_divisas.update(uuids)
        log_paso("Ingresos | Productos emitidos | Motor DuckDB")
    else:
        log_paso("Ingresos | Productos emitidos | Motor Pandas")

    for nombre_parte, contenido_parte in (() if rutas_parquet is not None else partes):
        columnas_disponibles = _columnas_archivo(
            nombre_parte, contenido_parte, CODIGO_VERSION
        )
        columna_clave = (
            buscar_columna(columnas_disponibles, "Clave SAT")
            or buscar_columna(columnas_disponibles, "Clave")
        )
        columna_uuid = buscar_columna(columnas_disponibles, "UUID CFDI Emitido")
        if columna_clave is None or columna_uuid is None:
            faltantes = [
                nombre_columna
                for nombre_columna, columna in (
                    ("Clave SAT o Clave", columna_clave),
                    ("UUID CFDI Emitido", columna_uuid),
                )
                if columna is None
            ]
            raise ValueError(
                f"Faltan columnas requeridas en el archivo de productos emitidos: {faltantes}"
            )

        log_paso(f"Ingresos | Lectura recortada de productos emitidos: {nombre_parte}")
        productos = leer_archivo(
            nombre_parte,
            contenido_parte,
            columnas_objetivo={columna_clave, columna_uuid},
        )
        log_df(f"Ingresos | Productos emitidos leídos: {nombre_parte}", productos)
        columna_clave = buscar_columna(productos.columns, columna_clave)
        columna_uuid = buscar_columna(productos.columns, columna_uuid)
        if columna_clave is None or columna_uuid is None:
            raise ValueError(
                f"No se pudieron leer las columnas requeridas del archivo {nombre_parte}."
            )

        claves = (
            productos[columna_clave]
            .fillna("")
            .astype(str)
            .str.strip()
            .str.replace(r"\.0$", "", regex=True)
        )
        partidas = productos.loc[claves.isin(CLAVES_DIVISAS_EXCLUIR)]
        cantidad_partidas += len(partidas)
        uuids = (
            partidas[columna_uuid]
            .fillna("")
            .astype(str)
            .str.strip()
            .str.upper()
        )
        validos = ~uuids.isin({"", "NAN", "NONE", "<NA>"})
        partidas_sin_uuid += int((~validos).sum())
        uuids_divisas.update(uuids.loc[validos])
        del productos, claves, partidas, uuids, validos
        gc.collect()
        _liberar_memoria_arrow()

    uuid_facturas = (
        facturas["UUID"].fillna("").astype(str).str.strip().str.upper()
    )
    excluir = uuid_facturas.isin(uuids_divisas)
    resultado = facturas.loc[~excluir].copy()
    return resultado, {
        "partidas": cantidad_partidas,
        "partidas_sin_uuid": partidas_sin_uuid,
        "facturas_excluidas": int(excluir.sum()),
    }


def _figura_ingresos_egresos(periodos: pd.PeriodIndex, ingresos: pd.Series,
                             egresos: pd.Series, ingresos_nomina: pd.Series | None = None,
                             egresos_nomina: pd.Series | None = None,
                             mostrar_diferencia: bool = True,
                             forzar_egresos_negativos: bool = False) -> go.Figure:
    
    """Crea una serie mensual con ingresos y egresos alrededor de cero y su diferencia."""
    x = [str(periodo) for periodo in periodos]
    ingresos_totales = ingresos + ingresos_nomina if ingresos_nomina is not None else ingresos
    egresos_totales = egresos + egresos_nomina if egresos_nomina is not None else egresos
    egresos_negativos = (
        -egresos_totales.abs()
        if forzar_egresos_negativos
        else -egresos_totales
    )
    diferencia = ingresos_totales - egresos_totales
    fig = go.Figure()
    fig.add_trace(go.Bar(
        x=x, y=ingresos, name="Ingresos", marker_color="#2563EB",
        hovertemplate="<b>%{x}</b><br>Ingresos: $%{y:,.2f}<extra></extra>",
    ))
    if ingresos_nomina is not None:
        fig.add_trace(go.Bar(
            x=x, y=ingresos_nomina, name="Ingresos por Nómina", marker_color="#F59E0B",
            hovertemplate="<b>%{x}</b><br>Ingresos por Nómina: $%{y:,.2f}<extra></extra>",
        ))
    fig.add_trace(go.Bar(
        x=x, y=egresos_negativos, name="Egresos", marker_color="#60A5FA",
        customdata=egresos_totales,
        hovertemplate="<b>%{x}</b><br>Egresos: $%{customdata:,.2f}<extra></extra>",
    ))
    if mostrar_diferencia:
        fig.add_trace(go.Scatter(
            x=x, y=diferencia, name="Diferencia", mode="lines+markers",
            line=dict(color="#F97316", width=3), marker=dict(size=6),
            hovertemplate="<b>%{x}</b><br>Diferencia: $%{y:,.2f}<extra></extra>",
        ))
    fig.add_hline(y=0, line_width=1, line_color="#9CA3AF")
    fig.update_layout(
        barmode="relative", height=330,
        margin=dict(l=120, r=20, t=55, b=55),
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(0,0,0,0)",
        hovermode="x unified", legend=dict(orientation="h", yanchor="bottom", y=1.02, xanchor="left", x=0),
        xaxis_title=None, yaxis_title="MXN",)
    fig.update_xaxes(type="category", categoryorder="array", categoryarray=x, tickangle=-45)
    fig.update_yaxes(tickformat=",.0f", zeroline=False, gridcolor="rgba(128,128,128,0.18)")
    return fig


def _sumar_por_mes(
    df: pd.DataFrame,
    fecha: str,
    monto: str,
    periodos: pd.PeriodIndex,
) -> pd.Series:
    fechas = df[fecha]
    periodos_df = (
        fechas
        if isinstance(fechas.dtype, pd.PeriodDtype)
        else fechas.dt.to_period("M")
    )
    serie = df.assign(_Periodo=periodos_df).groupby("_Periodo")[monto].sum()
    return serie.reindex(periodos, fill_value=0.0).astype(float)


def _calcular_facturacion_neta_mensual(
    fac_ing: pd.DataFrame,
    fac_egr: pd.DataFrame,
    periodos: pd.PeriodIndex,
    egresos_nomina_devengada: pd.Series | None,
) -> tuple[pd.Series, pd.Series, pd.Series]:
    facturas_ing = fac_ing[~fac_ing["Es_NCR"]]
    facturas_egr = fac_egr[~fac_egr["Es_NCR"]]
    ncr_ing = _sumar_por_mes(
        fac_ing[fac_ing["Es_NCR"]].assign(
            SubTotal_MXN=lambda d: d["SubTotal_MXN"].abs()
        ),
        "Fecha",
        "SubTotal_MXN",
        periodos,
    )
    ncr_egr = _sumar_por_mes(
        fac_egr[fac_egr["Es_NCR"]].assign(
            SubTotal_MXN=lambda d: d["SubTotal_MXN"].abs()
        ),
        "Fecha",
        "SubTotal_MXN",
        periodos,
    )
    ingresos_devengados = (
        _sumar_por_mes(
            facturas_ing, "Fecha", "SubTotal_MXN", periodos
        )
        - ncr_ing
    )
    egresos_devengados = (
        _sumar_por_mes(
            facturas_egr, "Fecha", "SubTotal_MXN", periodos
        )
        - ncr_egr
        + (
            egresos_nomina_devengada
            if egresos_nomina_devengada is not None
            else 0.0
        )
    )
    diferencia_devengada = ingresos_devengados - egresos_devengados
    return ingresos_devengados, egresos_devengados, diferencia_devengada


def _bloque_neta_y_flujo_ingresos(fac_ing: pd.DataFrame, rep_ing: pd.DataFrame,
                                   f_fac_egr, f_pago_egr, f_pago_ing, f_nomina,
                                   anios_5, ejercicios, pdf_elements: list,
                                   f_productos_egr=None) -> None:
    """Muestra facturación devengada y flujo fiscal mensual de ingresos frente a egresos."""
    st.divider()
    st.subheader(
        "Facturación Neta y Flujo Fiscal",
        help=("Facturación Neta: subtotal sin IVA de facturas emitidas menos NCR y facturas recibidas menos NCR, "
              "por fecha de emisión, más nómina bruta. "
              "Flujo Fiscal: subtotal sin IVA de facturas PUE por fecha de emisión más complementos, "
              "y nómina neta por fecha de pago; "
              "excluye NCR y elimina CFDI vinculados a claves SAT de divisas. "
              "En ambas, la línea es ingresos menos egresos."),)
    if f_fac_egr is None:
        st.info("Para mostrar la Facturación Neta Mensual falta la Facturación Recibida.")
        return

    try:
        fac_egr, _ = _facturas_egresos_cache(
            f_fac_egr.name, f_fac_egr.getvalue(), CODIGO_VERSION)
        fac_egr, _ = excluir_años_incompletos(fac_egr, "Fecha", "Facturación recibida", anios_5)
    except KeyError as e:
        st.info(f"Información insuficiente en la Facturación Recibida: {e.args[0]}")
        return

    fac_egr = fac_egr[fac_egr["Fecha"].dt.year.isin(ejercicios)]
    uuids_egr_divisas: set[str] = set()
    if f_productos_egr is not None:
        try:
            productos_egr = cargar_base(
                f_productos_egr,
                columnas_objetivo={
                    "Clave", "Codigo SAT", "UUID CFDI Recibido",
                    "RFC Emisor", "Fecha", "Importe",
                },
            )
            fac_egr, uuids_egr_divisas, estadisticas = excluir_cfdis_divisas(
                fac_egr, productos_egr
            )
            if estadisticas["cfdis_excluidos"]:
                st.caption(
                    f"Se excluyeron {estadisticas['cfdis_excluidos']} CFDI recibido(s) "
                    f"con claves {', '.join(CLAVES_DIVISAS_EXCLUIR)}."
                )
        except (KeyError, ValueError) as exc:
            st.error(
                f"No se pudieron depurar CFDI recibidos con claves "
                f"{', '.join(CLAVES_DIVISAS_EXCLUIR)}: {exc}"
            )
            return
    fac_egr, n_sin_tc = facturas_a_mxn(fac_egr)
    if n_sin_tc:
        st.warning(f"{n_sin_tc} factura(s) recibida(s) sin Tipo de Cambio válido se excluyeron de las gráficas.")

    anios = sorted(int(anio) for anio in ejercicios)
    periodos = pd.PeriodIndex(
        [pd.Period(f"{anio}-{mes:02d}", freq="M") for anio in anios for mes in range(1, 13)],
        freq="M",)

    nomina_raw = cargar_base(f_nomina) if f_nomina is not None else None
    egresos_nomina_devengada, _ = (
        _nomina_egresos_mensual_mxn(
            nomina_raw,
            periodos,
            col_importe="Total Percepciones",
            fecha_preferida="pago",
        )
        if nomina_raw is not None else (None, None)
    )
    ingresos_devengados, egresos_devengados, _ = (
        _calcular_facturacion_neta_mensual(
            fac_ing,
            fac_egr,
            periodos,
            egresos_nomina_devengada,
        )
    )
    egresos_sin_nomina = egresos_devengados - (
        egresos_nomina_devengada if egresos_nomina_devengada is not None else 0.0
    )
    fig_neta = _figura_ingresos_egresos(
        periodos, ingresos_devengados,
        egresos_sin_nomina,
        egresos_nomina=egresos_nomina_devengada,
        forzar_egresos_negativos=True,
    )
    st.markdown("**Facturación Neta Mensual**")
    render_grafica(fig_neta, key="ing_fig_neta",  width="stretch")

    pdf_elements.append({
        "type": "image",
        "section_title": "5. Facturación Neta y Flujo Fiscal",
        "title": "Facturación Neta Mensual",
        "fig": fig_neta,
        "custom_height": 170,
    })

    facturas_ing = fac_ing[~fac_ing["Es_NCR"]]
    facturas_egr = fac_egr[~fac_egr["Es_NCR"]]
    ingresos_pue = _sumar_por_mes(
        facturas_ing[facturas_ing["Metodo_Pago"].eq("PUE")],
        "Fecha",
        "SubTotal_MXN",
        periodos,
    )
    egresos_pue = _sumar_por_mes(
        facturas_egr[facturas_egr["Metodo_Pago"].eq("PUE")],
        "Fecha",
        "SubTotal_MXN",
        periodos,
    )
    rep_ing = aplicar_factor_subtotal_complementos(rep_ing, fac_ing)
    ingresos_complementos = (
        _sumar_por_mes(
            rep_ing, "Fecha_Cobro", "Cobro_SubTotal", periodos
        )
        if f_pago_ing is not None
        else None
    )

    pagos_egr = None
    if f_pago_egr is not None:
        base_pago_egr = cargar_base(f_pago_egr)
        col_monto = buscar_columna(base_pago_egr.columns, "Monto MXN")
        col_fecha = buscar_columna(base_pago_egr.columns, "Fecha Pago")
        if col_monto is None or col_fecha is None:
            st.info("Los pagos de Egresos requieren las columnas 'Monto MXN' y 'Fecha Pago'; se excluyen del flujo parcial.")
        else:
            col_estatus = buscar_columna(base_pago_egr.columns, "Estatus")
            if col_estatus is not None:
                base_pago_egr = base_pago_egr[
                    base_pago_egr[col_estatus].astype(str).str.strip().str.upper().isin(["ACTIVO", "VIGENTE"])
                ]
            if uuids_egr_divisas:
                pagos_egr, excluidos = excluir_complementos_de_cfdis(
                    base_pago_egr, uuids_egr_divisas
                )
                if excluidos is None:
                    st.error(
                        "Los pagos de Egresos no incluyen UUID DR ni Documento Relacionado "
                        "para excluir CFDI de divisas."
                    )
                    return
            else:
                pagos_egr = base_pago_egr
            pagos_egr = preparar_complementos_egresos(
                pagos_egr, col_monto, col_fecha, facturas=fac_egr
            )
            pagos_egr = pagos_egr[pagos_egr["Año"].isin(ejercicios)]
    egresos_complementos = (
        _sumar_por_mes(pagos_egr, "Mes", "Pago_SubTotal", periodos)
        if pagos_egr is not None
        else None
    )

    egresos_nomina_flujo, _ = (
        _nomina_egresos_mensual_mxn(
            nomina_raw,
            periodos,
            col_importe="Total Percepciones",
            fecha_preferida="pago",
        )
        if nomina_raw is not None else (None, None)
    )

    flujo_completo = (
        ingresos_complementos is not None
        and egresos_complementos is not None
        and egresos_nomina_flujo is not None
    )
    ingresos_flujo = ingresos_pue + (ingresos_complementos if ingresos_complementos is not None else 0)
    egresos_proveedores_flujo = egresos_pue + (
        egresos_complementos if egresos_complementos is not None else 0
    )
    st.markdown("**Flujo Fiscal Mensual**" if flujo_completo else "**Flujo Fiscal**")
    fig_flujo = _figura_ingresos_egresos(
        periodos, ingresos_flujo, egresos_proveedores_flujo,
        egresos_nomina=egresos_nomina_flujo,
        mostrar_diferencia=True)
    render_grafica(fig_flujo, key="ing_fig_flujo",  width="stretch")
    pdf_elements.append({
        "type": "image",
        "title": ("Flujo Fiscal Mensual" if flujo_completo
                  else "Flujo Neto Mensual"),
        "fig": fig_flujo,
        "custom_height": 170,
    })


def _limpiar_y_formatear(val, prefijo="", sufijo=""):
    """Función auxiliar para formatear valores numéricos a moneda/porcentaje de forma segura."""
    if pd.isnull(val):
        return val
    try:
        num = float(val)
        return f"{prefijo}{num:,.2f}{sufijo}"
    except (ValueError, TypeError):
        return val


def modulo_ingresos(file_ingresos_facturas, file_ingresos_pago, anios_5=None,
                    file_egresos_facturas=None, file_egresos_pago=None, file_nomina=None,
                    file_ingresos_productos=None, file_egresos_productos=None) -> None:
    st.title("Facturación Emitida e Ingresos")

    if st.session_state.get("_cache_ingresos_version") != _VERSION_CACHE_INGRESOS:
        st.cache_data.clear()
        st.session_state["_cache_ingresos_version"] = _VERSION_CACHE_INGRESOS

    if file_ingresos_facturas is None:
        st.info("Falta el archivo de Facturación Emitida")
        st.stop()
    errores: list[str] = []
    facturas = None
    avisos_f: list[str] = []
    avisos_c: list[str] = []
    try:
        facturas, avisos_f = _facturas_cache(file_ingresos_facturas.name, file_ingresos_facturas.getvalue(),
                                             CODIGO_VERSION)
        if anios_5 is None:
            anios_5 = obtener_anios_analisis(facturas, None)
    except KeyError as e:
        errores.append(f"'{file_ingresos_facturas.name}' no tiene el formato esperado de facturación emitida. "
                       f"{e.args[0]}")

    rep_total = REP_VACIO.copy()
    if file_ingresos_pago is not None:
        try:
            rep_total, av = _complementos_cache(file_ingresos_pago.name, file_ingresos_pago.getvalue(), CODIGO_VERSION)
            avisos_c += av
        except KeyError as e:
            errores.append(f"'{file_ingresos_pago.name}' no tiene el formato esperado de complementos de pago. {e.args[0]}")

    if errores:
        for msg in errores:
            st.error(msg)
        return
    uuids_divisas_emitidos: set[str] = set()
    if file_ingresos_productos is not None:
        try:
            uuids_antes = set(
                facturas["UUID"].fillna("").astype(str).str.strip().str.upper()
            )
            facturas, estadisticas_divisas = _excluir_divisas_productos_emitidos(
                facturas, file_ingresos_productos
            )
            uuids_despues = set(
                facturas["UUID"].fillna("").astype(str).str.strip().str.upper()
            )
            uuids_divisas_emitidos = uuids_antes - uuids_despues
            st.caption(
                "Exclusión financiera por clave SAT: se excluyeron "
                f"{estadisticas_divisas['facturas_excluidas']:,} CFDI completos "
                f"con partidas de las claves {', '.join(CLAVES_DIVISAS_EXCLUIR)}."
            )
            if estadisticas_divisas["partidas_sin_uuid"]:
                st.warning(
                    f"{estadisticas_divisas['partidas_sin_uuid']:,} partida(s) con claves "
                    f"{', '.join(CLAVES_DIVISAS_EXCLUIR)} "
                    "no tenían UUID CFDI Emitido y no pudieron depurarse."
                )
        except (KeyError, ValueError) as exc:
            st.error(
                f"No se pudieron depurar CFDI con claves "
                f"{', '.join(CLAVES_DIVISAS_EXCLUIR)} de "
                f"«{file_ingresos_productos.name}»: {exc}"
            )
            return
    else:
        st.warning(
            f"No se aplicó la depuración de las claves {', '.join(CLAVES_DIVISAS_EXCLUIR)} "
            "en Ingresos: "
            "falta la base CFDIs Emitidos Productos."
        )
    if file_ingresos_pago is not None and not rep_total.empty:
        rep_total, pagos_pue_excluidos = excluir_complementos_pue(
            rep_total, facturas
        )
        if pagos_pue_excluidos is None:
            st.error(
                "No se pueden excluir complementos relacionados con facturas PUE: "
                "la Base de PAGO no incluye UUID DR ni Documento Relacionado."
            )
            return
        if pagos_pue_excluidos:
            st.caption(
                f"Se excluyeron {pagos_pue_excluidos} complemento(s) "
                "relacionado(s) con facturas PUE ya contabilizadas por emisión."
            )
        if uuids_divisas_emitidos:
            rep_total, pagos_divisas_excluidos = excluir_complementos_de_cfdis(
                rep_total, uuids_divisas_emitidos
            )
            if pagos_divisas_excluidos is None:
                st.error(
                    "No se pueden excluir complementos vinculados con CFDI que "
                    f"contienen las claves {', '.join(CLAVES_DIVISAS_EXCLUIR)}: "
                    "la Base de PAGO no incluye UUID DR ni Documento Relacionado."
                )
                return
            if pagos_divisas_excluidos:
                st.caption(
                    f"Se excluyeron {pagos_divisas_excluidos} complemento(s) "
                    f"relacionado(s) con CFDI que contienen las claves "
                    f"{', '.join(CLAVES_DIVISAS_EXCLUIR)}."
                )
    try:
        facturas, av_años = excluir_años_incompletos(
            facturas, "Fecha", "Facturas", anios_5
        )
        avisos_f += av_años
        if file_ingresos_pago is not None:
            rep_total, av_años = excluir_años_incompletos(
                rep_total, "Fecha_Cobro", "Complementos de pago", anios_5
            )
            avisos_c += av_años
    except KeyError as e:
        st.error(f"No se pudo filtrar por ejercicios: {e.args[0]}")
        return
    if facturas.empty:
        st.warning("No quedaron facturas tras aplicar los filtros (Estatus 'Activo', Tipo 'Factura' y la "
                   f"ventana de análisis {anios_5[0] if anios_5 else ''}–{anios_5[-1] if anios_5 else ''}).")
        return

    '''rfc_empresa = facturas["RFC_Emisor"].iloc[0]
    nombre_empresa = facturas["Nombre_Emisor"].iloc[0]
    st.markdown(f"### Empresa: **{nombre_empresa}** ({rfc_empresa})")'''

    vista_modulo = st.radio("Vista", VISTAS_MODULO, horizontal=True, key="ing_vista_modulo", label_visibility="collapsed")
    econ = vista_modulo == "Vista Económica"
    ejercicios = barra_control([int(a) for a in anios_5])

    if not ejercicios:
        st.warning("Selecciona al menos un ejercicio fiscal en la barra de filtros.")
        return
    complementos_disponibles = file_ingresos_pago is not None
    if not complementos_disponibles:
        st.warning(
            "Análisis parcial: falta la base de Complementos de Clientes (PAGO - Flujo Efectivo). "
            "La facturación se mostrará, pero no se pueden determinar los cobros PPD, el saldo por cobrar "
            "ni el flujo de efectivo.")

    fac = facturas[facturas["Fecha"].dt.year.isin(ejercicios)]
    rep = rep_total[rep_total["Fecha_Cobro"].dt.year.isin(ejercicios)]
    if len(rep_total) - len(rep):
        avisos_c = avisos_c + [
            f"Complementos (Flujo de Efectivo): {len(rep_total) - len(rep)} filas "
            f"(${rep_total['Cobro_Efectivo'].sum() - rep['Cobro_Efectivo'].sum():,.2f}) con {NOMBRE_FECHA} "
            f"fuera de los ejercicios seleccionados excluidas."]
    if fac.empty:
        st.warning("No hay facturas para los ejercicios seleccionados.")
        return

    nomina_ingresos_total = None
    nomina_ingresos_por_anio = None
    nomina_ingresos = None
    if file_nomina is not None:
        nomina_ingresos, motivo_nomina = _nomina_ingresos_mensual_mxn(cargar_base(file_nomina))
        if motivo_nomina or nomina_ingresos is None:
            pass
        else:
            nomina_ingresos = nomina_ingresos[nomina_ingresos.index.year.isin(ejercicios)]
            nomina_ingresos_total = float(nomina_ingresos.sum())
            nomina_ingresos_por_anio = nomina_ingresos.groupby(nomina_ingresos.index.year).sum()

    res = resumen_mensual(fac, rep, ejercicios)
    if abs(res["Cobrado_PPD"].sum() - rep["Cobro_Efectivo"].sum()) > 0.01:
        st.error("El resumen mensual no cuadra con el total de cobros filtrado; revisa el registro de limpieza.")

    df_facturas = fac[~fac["Es_NCR"]]
    df_ncr = fac[fac["Es_NCR"]]
    ncr_anual = ncr_por_año(fac)
    n_facturas = df_facturas["UUID"].nunique()
    n_reps = rep["UUID"].nunique()
    fact_total = df_facturas["Total"].sum()
    fact_pue = df_facturas.loc[df_facturas["Metodo_Pago"] == "PUE", "Total"].sum()
    fact_ppd = df_facturas.loc[df_facturas["Metodo_Pago"] == "PPD", "Total"].sum()
    cobr_ppd = complementos_vigentes(rep)
    cobr_total = fact_pue + cobr_ppd if complementos_disponibles else None
    ncr_total = ncr_anual["NCR_Total"].sum()
    ingreso_neto = cobr_total - ncr_total if cobr_total is not None else None

    if complementos_disponibles:
        try:
            total_ppd_facturado = float(
                facturas.loc[
                    ~facturas["Es_NCR"] & (facturas["Metodo_Pago"] == "PPD"),
                    "Total",
                ].sum()
            )
            total_cobrado_rep = complementos_vigentes(rep_total)
            saldo_ppd_macro = dinero(diferencia_ppd(total_ppd_facturado, total_cobrado_rep))
        except KeyError:
            saldo_ppd_macro = "$0"
    else:
        saldo_ppd_macro = "$0"

    pdf_elements = []

    if not econ:
        # Fila 1 - Ingresos / facturación
        with st.container(key="ing_kpis_facturacion_pdf"):
            k = st.columns(3)
            k[0].metric("**Facturación Emitida Total**", dinero(fact_total), f"{n_facturas} facturas emitidas",
                        delta_color="off", delta_arrow="off", help=AYUDA_TOTAL)
            k[1].metric("Facturación PUE", dinero(fact_pue), f"{fact_pue / fact_total:.1%} del total",
                        delta_color="off", delta_arrow="off", help=AYUDA_TOTAL)
            k[2].metric("Facturación PPD", dinero(fact_ppd), f"{fact_ppd / fact_total:.1%} del total",
                        delta_color="off", delta_arrow="off", help=AYUDA_TOTAL)
        # Fila 2 - Cobranza y saldos
        with st.container(key="ing_kpis_cobranza_pdf"):
            k = st.columns(4)
            k[0].metric("Cobrado Total (PUE + Complementos)", dinero(cobr_total) if cobr_total is not None else "$0",
                        f"{cobr_total / fact_total:.1%} de lo facturado" if cobr_total is not None and fact_total else "PUE conocido; PPD no disponible",
                        delta_color="off", delta_arrow="off",
                        help="PUE (cobrado al facturar) más el Cobro Efectivo de los Complementos de Pago Emitidos (por su fecha de pago).")
            k[1].metric("Complementos de Pago Emitidos", dinero(cobr_ppd) if complementos_disponibles else "$0",
                        f"{n_reps} complementos de pago" if complementos_disponibles else "Base PAGO no disponible",
                        delta_color="off", delta_arrow="off",
                        help=f"Suma del Monto MXN de los complementos cuya {NOMBRE_FECHA} cae en los ejercicios seleccionados. "
                             f"El importe se asigna por fecha de pago, sin requerir que exista la factura relacionada entre las "
                             f"facturas cargadas. El conteo corresponde a UUID únicos.")
            k[2].metric("Saldo PPD por Cobrar", saldo_ppd_macro,
                        help="Macro-cálculo: Total Facturado menos el Total Cobrado vía Complementos de Pago Emitidos.")
            k[3].metric("% Cobranza PPD",
                        f"{cobr_ppd / fact_ppd:.1%}" if complementos_disponibles and fact_ppd
                        else "0" if complementos_disponibles else "0",
                        help="Complementos de Pago Emitidos entre Facturación PPD.")

        # Fila 3 - Cierre
        with st.container(key="ing_kpis_cierre_pdf"):
            k = st.columns(2)
            k[0].metric("Notas de Crédito", dinero(ncr_total), f"{df_ncr['UUID'].nunique()} Notas de Crédito",
                        delta_color="off", delta_arrow="off",
                        help="Suma del Total de las Notas de Crédito emitidas.")
            k[1].metric("Ingreso Neto", dinero(ingreso_neto) if ingreso_neto is not None else "$0", delta_color="off", delta_arrow="off",
                        help="Ingreso Neto = Cobrado Total (PUE + Complementos) - Notas de Crédito.")
        # Métricas para el PDF Financiero
        metrics_kpis = [
            ("Facturación Emitida Total", dinero(fact_total), f"{n_facturas} facturas"),
            ("Facturacion PUE", dinero(fact_pue), f"{fact_pue / fact_total:.1%} del total" if fact_total else "0%"),
            ("Facturación PPD", dinero(fact_ppd), f"{fact_ppd / fact_total:.1%} del total" if fact_total else "0%"),
            ("Cobrado Total", dinero(cobr_total) if cobr_total is not None else "n/d",
             f"{cobr_total / fact_total:.1%} lo facturado" if cobr_total is not None and fact_total else "PUE conocido; PPD no disponible"),
            ("Complementos de Pago Emitidos", dinero(cobr_ppd) if complementos_disponibles else "n/d",
             f"{n_reps} complementos" if complementos_disponibles else "Base PAGO no disponible"),
            ("Saldo PPD por Cobrar", saldo_ppd_macro, "Total Facturado menos Total Cobrado" if complementos_disponibles else "No disponible sin la base PAGO"),
            ("% Cobranza PPD",
             f"{cobr_ppd / fact_ppd:.1%}" if complementos_disponibles and fact_ppd
             else "$0" if complementos_disponibles else "$0",
             "Complementos de Pago Emitidos entre Facturación PPD"),
            ("Notas de Crédito", dinero(ncr_total), f"{df_ncr['UUID'].nunique()} Notas de Crédito"),
            ("Ingreso Neto", dinero(ingreso_neto) if ingreso_neto is not None else "$0",
             "Cobrado menos Notas de Crédito" if ingreso_neto is not None else "No disponible sin la base PAGO")
        ]
        # 2. Las dividimos automáticamente en bloques de 3 en 3 para que salgan filas perfectas
        for i in range(0, len(metrics_kpis), 3):
            bloque_tres = metrics_kpis[i:i+3]
            titulo_bloque = "Resumen General de Facturación e Ingresos" if i == 0 else ""
            
            pdf_elements.append({
                "type": "metrics", 
                "title": titulo_bloque, 
                "data": bloque_tres
            })


    matriz = matriz_anual(res, ncr_anual)

    if nomina_ingresos_por_anio is not None:
        matriz["Ingresos por Nómina"] = [
            nomina_ingresos_por_anio.get(int(anio), 0.0) for anio in matriz.index
        ]
    if not complementos_disponibles:
        columnas_sin_pagos = [
            "Complementos de Pago Emitidos", "Cobrado Total (PUE + Complementos)",
            "Ingreso Neto", "Ingreso por Cobrar", "% Cobranza PPD",
        ]
        matriz[columnas_sin_pagos] = np.nan
    texto = matriz.apply(lambda col: col.map(
        lambda v: "0" if pd.isna(v) else (f"{v / 100:.1%}" if col.name.startswith("%") else f"${v:,.2f}")))
    try:
        columna_texto = st.column_config.TextColumn(alignment="right")
    except TypeError:
        columna_texto = st.column_config.TextColumn()
    tabla = texto.T.rename_axis(index="Concepto").reset_index()

    def _mostrar_desglose():
        with st.container(key="ing_desglose_anual_pdf"):
            st.markdown("**Desglose año con año**")
            st.dataframe(tabla, hide_index=True, key="ing_desglose_anual",
                         column_config={año: columna_texto for año in texto.index})

    # ==================================================
    # MAQUETACION PARA EL PDF
    # ==================================================
    
    tabla_pdf = tabla.copy()
    for col in tabla_pdf.columns:
        if col != "Concepto":
            tabla_pdf[col] = tabla_pdf[col].apply(_limpiar_y_formatear)

    st.divider()
    if econ:
        _mostrar_desglose()
        pdf_elements.append({"type": "heading",
                             "text": "1. Evolución de Ingresos y Egresos"})
        
        pdf_elements.append({"type": "table",
                             "title": "Desglose Año con Año Ingresos",
                             "df": tabla_pdf})
        st.divider()
        _vista_economica(
            "ingresos", file_ingresos_facturas, file_egresos_facturas,
            ejercicios, anios_5, pdf_elements, ingresos_facturas=facturas,
        )
        return

    facturas_concentracion = df_facturas.copy()
    for columna in ("Nombre_Receptor", "RFC_Receptor"):
        if columna in facturas_concentracion.columns:
            valores = facturas_concentracion[columna].fillna("").astype(str).str.strip()
            faltantes = valores.str.casefold().isin({"", "nan", "none", "null", "<na>"})
            facturas_concentracion[columna] = valores.mask(faltantes, "")

    _bloque_concentracion(
        _preparar_concentracion(
            facturas_concentracion,
            "Nombre_Receptor" if "Nombre_Receptor" in facturas_concentracion.columns else None,
            "RFC_Receptor" if "RFC_Receptor" in facturas_concentracion.columns else None,
        ),
        etiqueta="Clientes",
        pagos_agrupados=(_pagos_por_factura(cargar_base(file_ingresos_pago))
                         if complementos_disponibles else None),
        complementos_periodo=cobr_ppd if complementos_disponibles else None,
        desglose=_mostrar_desglose, tabla_pdf=tabla_pdf, pdf_elements=pdf_elements,
        nomina_mensual=nomina_ingresos
    )
    _bloque_neta_y_flujo_ingresos(
        fac, rep, file_egresos_facturas, file_egresos_pago, file_ingresos_pago,
        file_nomina, anios_5, ejercicios, pdf_elements,
        f_productos_egr=file_egresos_productos)

    st.divider()
    st.subheader("Exportación de Reporte - Vista Financiera")
    col_pdf_desc, _ = st.columns([1, 1])

    with col_pdf_desc:
        st.write("Genera un PDF con las gráficas, conclusiones, tablas y desglose de este módulo.")
        if st.button("Generar PDF Vista Financiera", key="btn_generar_pdf_fin", type="primary"):
            with st.spinner("Generando reporte financiero en PDF..."):
                final_elements = [
                    {"type": "heading",
                     "text": "Detalle del reporte"},
                    {"type": "callout"},
                    *pdf_elements,
                ]
                pdf_bytes = generate_modular_pdf(
                    title="Reporte de Auditoría de Ingresos — Vista Financiera",
                    subtitle="Análisis extraido del modulo de ingresos",
                    elements=final_elements)
                
                st.download_button(
                    label="Descargar PDF Financiero",
                    data=pdf_bytes,
                    file_name="Reporte_Ingresos_Vista_Financiera.pdf",
                    mime="application/pdf",
                    key="btn_download_pdf_fin",)


def _vista_economica(lado: str, f_ingresos_fac, f_egresos_fac, ejercicios, anios_5, pdf_elements: list,
                     egresos_facturas: pd.DataFrame | None = None,
                     ingresos_facturas: pd.DataFrame | None = None) -> None:
    st.markdown(CSS_VISTA_ECONOMICA, unsafe_allow_html=True)
    if f_ingresos_fac is None or f_egresos_fac is None:
        st.info("La Vista Económica compara Ingresos contra Gastos: carga también la Facturación "
                f"{'Recibida' if f_egresos_fac is None else 'Emitida'} en la zona de carga.")
        return
    anios = sorted(int(a) for a in ejercicios)
    anios_str = [str(a) for a in anios]

    def seleccionar_anios_grafica(key: str, label: str) -> list[int]:
        seleccion_previa = list(st.session_state.get(key, anios) or [])
        seleccion_valida = [
            int(anio) for anio in seleccion_previa
            if str(anio).isdigit() and int(anio) in anios
        ]
        if key not in st.session_state:
            st.session_state[key] = seleccion_valida or anios
        elif len(seleccion_valida) != len(seleccion_previa) and not seleccion_valida:
            st.session_state[key] = anios
        else:
            st.session_state[key] = seleccion_valida
        seleccion = st.pills(label, options=anios, selection_mode="multi", key=key)
        return sorted(int(anio) for anio in (seleccion or []))

    def informar_anios_excluidos(seleccionados: list[int]) -> None:
        excluidos = [str(anio) for anio in anios if anio not in seleccionados]
        if excluidos:
            st.info(
                f"No se han seleccionado los años {', '.join(excluidos)}. "
                "La gráfica mostrará únicamente los años seleccionados.")

    if lado == "ingresos" and ingresos_facturas is not None:
        facturas_ingresos = ingresos_facturas
        facturas_ingresos = facturas_ingresos[~facturas_ingresos["Es_NCR"]]
        totales_ingresos = facturas_ingresos.groupby(
            facturas_ingresos["Fecha"].dt.year
        )["Total"].sum()
        ing_d = {
            int(anio): float(monto)
            for anio, monto in totales_ingresos.reindex(
                [int(a) for a in anios_5], fill_value=0.0
            ).items()
        }
    else:
        ing_d = _facturacion_anual_cache(
            _nb(f_ingresos_fac), "ingresos", anios_5, CODIGO_VERSION
        )
    if lado == "egresos" and egresos_facturas is not None:
        facturas_gastos = egresos_facturas[~egresos_facturas["Es_NCR"]]
        totales_gastos = facturas_gastos.groupby(facturas_gastos["Fecha"].dt.year)["Total"].sum()
        gas_d = {
            int(anio): float(monto)
            for anio, monto in totales_gastos.reindex([int(a) for a in anios_5], fill_value=0.0).items()
        }
    else:
        gas_d = _facturacion_anual_cache(_nb(f_egresos_fac), "egresos", anios_5, CODIGO_VERSION)
    for d in (ing_d, gas_d):
        if "motivo" in d:
            st.info(f"Información insuficiente: {d['motivo']}")
            return
    ing, gas = [ing_d.get(a, 0.0) / 1e6 for a in anios], [gas_d.get(a, 0.0) / 1e6 for a in anios]
    ext = _cargar_bases_economicas(lado)
    ingresos = lado == "ingresos"

    def tarjeta_serie(clave, etiqueta_extra="", sufijo_key=""):
        series = ext.get(clave)
        if not series:
            return None, None
        nombre = st.selectbox(ETIQUETA_SELECTOR_SERIE + etiqueta_extra, list(series), key=f"eco_sel_{lado}_{clave}{sufijo_key}")
        return nombre, series[nombre]

    fila1 = st.columns(2)
    with fila1[0], st.container(border=True):
        st.markdown("**Ingresos vs Gastos Anuales (Millones MXN)**")
        anios_ing_gas = seleccionar_anios_grafica(
            f"eco_{lado}_anios_ing_gas", "Años a mostrar"
        )
        informar_anios_excluidos(anios_ing_gas)
        if anios_ing_gas:
            indices_ing_gas = [anios.index(anio) for anio in anios_ing_gas]
            anios_ing_gas_str = [str(anio) for anio in anios_ing_gas]
            ing_ing_gas = [ing[i] for i in indices_ing_gas]
            gas_ing_gas = [gas[i] for i in indices_ing_gas]
            fig_ing_gas = _grafica_ingresos_gastos(anios_ing_gas_str, ing_ing_gas, gas_ing_gas)
            render_grafica(fig_ing_gas, key=f"eco_{lado}_ingresos_gastos")

            nota_ing_gas = st.text_area("Insight - Ingresos vs Gastos Anuales", max_chars=600, key="note_eco_ing_gas")
            # pdf_elements.append({"type": "heading", "text": "2. Evolución de Ingresos"})
            pdf_elements.append({
                "type": "image",
                "section_title": "2. Evolución de Ingresos",
                "title": "Ingresos vs Gastos Anuales (Millones MXN)",
                "fig": fig_ing_gas,
                "note": nota_ing_gas
            })
        else:
            st.info("Selecciona al menos un año para mostrar esta gráfica.")

    with fila1[1], st.container(border=True):
        clave, empresa, color_barra, nombre_barra = (
            ("itaee", ing, "#2563EB", "Ingresos (Base 100)") if ingresos
            else ("inpp", gas, "#991B1B", "Gastos Operativos (Base 100)")
        )
        titulo_ref = "ITAEE" if ingresos else "INPP"
        titulo_base100 = st.empty()
        anios_base100 = seleccionar_anios_grafica(
            f"eco_{lado}_anios_base100", "Años a mostrar"
        )
        informar_anios_excluidos(anios_base100)
        indices_base100 = [anios.index(anio) for anio in anios_base100]
        empresa_base100 = [empresa[i] for i in indices_base100]
        anios_base100_str = [str(anio) for anio in anios_base100]

        estado_nombre = None
        if ingresos and "itaee_estados" in ext:
            estados_disponibles = sorted(
                (cve for cve in ext["itaee_estados"] if cve in ESTADOS_INEGI),
                key=lambda cve: ESTADOS_INEGI[cve],
            )
            if estados_disponibles:
                indice_default = (
                    estados_disponibles.index("09") if "09" in estados_disponibles else 0
                )
                clave_estado = st.selectbox(
                    "Selecciona la entidad federativa:",
                    estados_disponibles,
                    index=indice_default,
                    format_func=ESTADOS_INEGI.get,
                    key="eco_sel_ingresos_estado",
                )
                estado_nombre = ESTADOS_INEGI[clave_estado]
                ext["itaee"] = ext["itaee_estados"].get(clave_estado, {})

        sector, serie = tarjeta_serie(clave)
        base = _anio_base(anios_base100, empresa_base100, serie) if serie else None
        sufijo_estado = f" · {estado_nombre}" if estado_nombre else ""
        if serie is None:
            titulo_base100.markdown(f"**{'Ingresos' if ingresos else 'Gastos'} vs {titulo_ref}{sufijo_estado} (Base 100 = Año Base)**")
            st.info(MENSAJE_CARGA_ECONOMICA)
        elif base is None or len(anios_base100) < 2:
            titulo_base100.markdown(f"**{'Ingresos' if ingresos else 'Gastos'} vs {titulo_ref}{sufijo_estado} (Base 100 = Año Base)**")
            st.info("Selecciona dos o más ejercicios que existan en la base cargada para calcular el índice Base 100.")
        else:
            titulo_base100.markdown(f"**{'Ingresos' if ingresos else 'Gastos'} vs {titulo_ref}{sufijo_estado} (Base 100 = {base})**")
            idx_emp = [(v / empresa_base100[anios_base100.index(base)] * 100) if a >= base else float("nan")
                       for a, v in zip(anios_base100, empresa_base100)]
            idx_ext = [v if a >= base else float("nan")
                       for a, v in zip(anios_base100, _rebase(serie, anios_base100, base))]
            fig_base100 = go.Figure()
            fig_base100.add_trace(go.Bar(x=anios_base100_str, y=idx_emp, name=nombre_barra, marker_color=color_barra, texttemplate="%{y:.1f}",
                                         textposition="outside", cliponaxis=False,
                                         hovertemplate=f"<b>%{{x}}</b><br>{nombre_barra}: %{{y:.1f}}<extra></extra>"))
            if ingresos:
                fig_base100.add_trace(go.Scatter(
                        x=anios_base100_str,
                        y=idx_ext, 
                        name="ITAEE (Índice Referencia)", 
                        
                        # 1. Añadimos "+text" al mode
                        mode="lines+markers+text", 
                        
                        line=dict(color="#10B981", dash="dot", width=3), 
                        marker=dict(size=9, color="#10B981"),
                        connectgaps=True, 
                        
                        # 2. Definimos el texto a mostrar en cada punto (con 1 decimal, omitiendo nulos)
                        text=[f"{y:.1f}" if y is not None else "" for y in idx_ext],
                        
                        # 3. Posición del texto respecto al marcador (ej. "top center" para que aparezca arriba del punto)
                        textposition="bottom right",
                        textfont=dict(size=11, color="white"),
                        cliponaxis=False, # Evita que los números muy altos se corten en el borde superior de la gráfica
                        
                        hovertemplate="<b>%{x}</b><br>ITAEE (Base 100): %{y:.1f}<extra></extra>"
                    ))
            else:
                fig_base100.add_trace(go.Scatter(
                        x=anios_base100_str,
                        y=idx_ext,
                        name="INPP (Inflación Productor)", 
                                                    
                        mode="lines+markers+text",                             
                        line=dict(color="#FACC15", width=3),
                        marker=dict(size=9, color="#FACC15"),
                        connectgaps=False,
                        # 2. Definimos el texto a mostrar en cada punto (con 1 decimal, omitiendo nulos)
                        text=[f"{y:.1f}" if y is not None else "" for y in idx_ext],
                                                
                        # 3. Posición del texto respecto al marcador (ej. "top center" para que aparezca arriba del punto)
                        textposition="bottom right",
                        textfont=dict(size=11,color="white"),
                        cliponaxis=False, # Evita que los números muy altos se corten en el borde superior de la gráfica
                                                          
                        hovertemplate="<b>%{x}</b><br>INPP (Base 100): %{y:.1f}<extra></extra>"))
            
            fig_base100 = _layout_eco(fig_base100, anios_base100_str, "Índice (Base 100)")
            fig_base100.update_yaxes(range=_rango_base100(idx_emp, idx_ext))
            render_grafica(fig_base100, key=f"eco_{lado}_base_100")
            if not ingresos:
                nota_base100 = st.text_area(f"Insight - Egresos vs {titulo_ref}", max_chars=600, key="note_eco_base100")
                pdf_elements.append({
                                "type": "image",
                                "section_title": f"3. Egresos vs INPP",
                                "title": f"Egresos vs {titulo_ref} (Base 100 = {base}, Sector: {sector})",
                                "fig": fig_base100,
                                "note": nota_base100})
                
            else:
                nota_base100 = st.text_area(f"Insight - Ingresos vs {titulo_ref}",
                                            max_chars=600,
                                            key="note_eco_base100")
 
                pdf_elements.append({
                    "type": "image",
                    "section_title": "3. Ingresos vs ITAEE",
                    "title": f"Ingresos vs {titulo_ref}{sufijo_estado} (Base 100 = {base}, Sector: {sector})",
                    "fig": fig_base100,
                    "note": nota_base100,
                })

     
    if ingresos:
        with st.container(border=True):
            titulo_ingresos_inpc = "Ingresos (Base 100) vs. INPC (Base 100) - Nivel Nacional"
            titulo_inpc = st.empty()
            series_inpc = ext.get("inpc")
            anios_poder_adquisitivo = seleccionar_anios_grafica(
                f"eco_{lado}_anios_poder_adquisitivo", "Años a mostrar"
            )
            informar_anios_excluidos(anios_poder_adquisitivo)

            if not series_inpc:
                titulo_inpc.markdown(f"**{titulo_ingresos_inpc}**")
                st.info("No se dispone de datos del INPC para generar el comparativo.")
            elif not anios_poder_adquisitivo:
                titulo_inpc.markdown(f"**{titulo_ingresos_inpc}**")
                st.info("Selecciona al menos un año para mostrar esta gráfica.")
            else:
                if len(series_inpc) > 1:
                    nombre_inpc = st.selectbox(
                        "Selecciona la serie de INPC:",
                        list(series_inpc),
                        key="eco_sel_ingresos_inpc",
                    )
                    serie_inpc = series_inpc[nombre_inpc]
                else:
                    serie_inpc = next(iter(series_inpc.values()))

                ing_pa = [ing[anios.index(anio)] for anio in anios_poder_adquisitivo]
                base_inpc = _anio_base(anios_poder_adquisitivo, ing_pa, serie_inpc)

                if base_inpc is None or len(anios_poder_adquisitivo) < 2:
                    titulo_inpc.markdown(f"**{titulo_ingresos_inpc}**")
                    st.info(
                        "Selecciona dos o más ejercicios con información de Ingresos e INPC "
                        "para calcular el índice Base 100."
                    )
                else:
                    titulo_inpc.markdown(
                        f"**{titulo_ingresos_inpc} (Base 100 = {base_inpc})**"
                    )
                    anios_pa_str = [str(anio) for anio in anios_poder_adquisitivo]
                    idx_emp_inpc = [
                        (v / ing_pa[anios_poder_adquisitivo.index(base_inpc)] * 100)
                        if a >= base_inpc else float("nan")
                        for a, v in zip(anios_poder_adquisitivo, ing_pa)
                    ]
                    idx_inpc = [
                        v if a >= base_inpc else float("nan")
                        for a, v in zip(
                            anios_poder_adquisitivo,
                            _rebase(serie_inpc, anios_poder_adquisitivo, base_inpc),
                        )
                    ]
                    fig_ing = _fig_poder_adquisitivo(anios_pa_str, idx_emp_inpc, idx_inpc)
                    fig_ing.update_yaxes(range=_rango_base100(idx_emp_inpc, idx_inpc))
                    render_grafica(fig_ing, key="exec_poder_adquisitivo")

                    nota_poder_adq = st.text_area(
                        f"Insight - {titulo_ingresos_inpc}",
                        max_chars=600,
                        key="note_poder_adq",
                    )
                    pdf_elements.append({
                        "type": "image",
                        "section_title": "4. Comportamiento de Ingresos",
                        "title": f"{titulo_ingresos_inpc}",
                        "fig": fig_ing,
                        "custom_height": 230,
                        "note": nota_poder_adq.strip() if nota_poder_adq and nota_poder_adq.strip() else "",
                    })
    
   
    # ---------------------------------------------------------------
    # SECCIÓN DE DESCARGA PDF - VISTA ECONÓMICA
    # ---------------------------------------------------------------
    st.divider()
    st.subheader("Exportación de Reporte - Vista Económica")
    
    col_pdf_desc, col_pdf_info = st.columns([1, 1])
 
    with col_pdf_desc:
        st.write("Genera un PDF con las gráficas de contexto macroeconómico e indicadores.")
        if st.button("Generar PDF Vista Económica", key=f"btn_generar_pdf_eco_{lado}", type="primary"):
            with st.spinner("Generando reporte económico en PDF..."):
                final_elements = []
                final_elements.extend(pdf_elements)

                titulo_pdf = ("Reporte de Auditoría de Ingresos — Vista Económica" if ingresos
                              else "Reporte de Egresos — Vista Económica")
                subtitulo_pdf = ("Contexto Macroeconómico" if ingresos
                                 else "Vista Económica y Evolución Anual")
                nombre_archivo_pdf = ("Reporte_Ingresos_Vista_Economica.pdf" if ingresos
                                      else "Reporte_Egresos_Vista_Economica.pdf")
                etiqueta_descarga = ("Descargar PDF Económico" if ingresos
                                     else "Descargar Reporte PDF (Vista Económica)")
                pdf_bytes = generate_modular_pdf(
                    title=titulo_pdf,
                    subtitle=subtitulo_pdf,
                    elements=final_elements
                )
                st.download_button(
                    label=etiqueta_descarga,
                    data=pdf_bytes,
                    file_name=nombre_archivo_pdf,
                    mime="application/pdf",
                    key=f"btn_download_pdf_eco_{lado}")


def _bloque_concentracion(df: pd.DataFrame, etiqueta: str = "Clientes", pagos_agrupados: pd.DataFrame | None = None,
                          complementos_periodo: float | None = None, desglose=None, tabla_pdf=None,
                          pdf_elements=None, nomina_mensual: pd.Series | None = None) -> None:
    col_monto = "Total"
    if desglose is not None:
        
        desglose()
        if tabla_pdf is not None and pdf_elements is not None:
            pdf_elements.append({
                "type": "table",
                "section_title": "1. Facturación PPD y Complementos: Diferencias Anuales",
                "title": "Desglose Año con Año Ingresos",
                "df": tabla_pdf
            })

    if df.empty or float(df[col_monto].sum()) <= 0:
        st.subheader("Concentración y Riesgo de Dependencia")
        st.info("Sin facturación en los ejercicios seleccionados para graficar la concentración.")
        return

    if pagos_agrupados is not None:
        d, dif = _desglose_cobros(df, pagos_agrupados, col_monto)
        if abs(dif) > 0.005:
            st.error(f"El desglose PUE / PPD cobrado / PPD pendiente no cuadra con el total de {col_monto}; revisa los datos.")
        st.divider()
        st.markdown("**Facturación emitida en el tiempo**")
        fig_tiempo = _fig_facturacion_tiempo(d, col_monto)
        render_grafica(fig_tiempo, key="ing_facturacion_tiempo")
        
        if pdf_elements is not None:
            pdf_elements.append({
                "type": "image",
                "title": "Ingresos en el Tiempo",
                "fig": fig_tiempo,
                
            })
        st.divider()
        st.markdown("**Ingresos facturados**")
        fig_ing_fact = _fig_ingresos_facturados(d, col_monto, nomina_mensual=nomina_mensual)
        render_grafica(fig_ing_fact, key="ingresos_facturados")
        
        if pdf_elements is not None:
            pdf_elements.append({
                "type": "image",
                "title": "Ingresos Facturados por Año",
                "fig": fig_ing_fact,
               
            })

        st.divider()
        resumen = (_resumen_metodo_cobro_global(d, complementos_periodo) if complementos_periodo is not None else _resumen_metodo_cobro(d, col_monto))
        
        st.markdown("**Método de cobro**")
        c_pie, c_tabla = st.columns([1, 1], gap="medium")
        fig_pie = _fig_pie_metodo_cobro(resumen)
        with c_pie:
            render_grafica(fig_pie, key="ing_metodo_cobro")
        with c_tabla:
            st.markdown(_html_resumen_metodo_cobro(resumen, col_monto, rotular_base=False), unsafe_allow_html=True)
        
        
        if pdf_elements is not None:
            # 1. Agregamos la gráfica de dona al PDF
            pdf_elements.append({
                "type": "image",
                "section_title": "3. Método de Cobro",
                "title": "Distribución por Método de Cobro",
                "fig": fig_pie,
                "preserve_textfont_size": True,
                "custom_width": 195,
                "custom_height": 190,
              
            })
            
            # 2. Extraemos los valores de forma segura directamente de 'resumen' (diccionario o serie)
            try:
                # Convertimos 'resumen' a diccionario estándar si es de tipo dict o Series de Pandas
                if hasattr(resumen, "to_dict"):
                    dic_resumen = resumen.to_dict()
                elif isinstance(resumen, dict):
                    dic_resumen = resumen
                else:
                    dic_resumen = dict(resumen)

                # Buscamos de manera flexible las llaves o valores contenidos
                # Dependiendo de cómo devuelva la estructura _resumen_metodo_cobro
                valores_lista = list(dic_resumen.values()) if len(dic_resumen) > 0 else [0, 0, 0, 0]
                
                # Intentamos extraer por clave exacta o por posición si el diccionario usa nombres estándar
                total_monto = float(dic_resumen.get("Total", dic_resumen.get("Total Facturado", valores_lista[0] if len(valores_lista) > 0 else 0)))
                pue_monto = float(dic_resumen.get("PUE", dic_resumen.get("Facturado PUE", valores_lista[1] if len(valores_lista) > 1 else 0)))
                ppd_monto = float(dic_resumen.get("PPD", dic_resumen.get("Facturado PPD", valores_lista[2] if len(valores_lista) > 2 else 0)))
                
                # Para PPD pendiente y cobrado
                ppd_cobrado = float(dic_resumen.get("PPD cobrado", dic_resumen.get("Cobrado_PPD", valores_lista[3] if len(valores_lista) > 3 else 0)))
                ppd_pendiente = float(dic_resumen.get("PPD pendiente", dic_resumen.get("PPD Pendiente", max(0.0, ppd_monto - ppd_cobrado))))

                # Si el total viene en cero pero tenemos componentes, recalculamos
                if total_monto == 0:
                    total_monto = pue_monto + ppd_monto

                # Porcentajes calculados
                pct_pue = (pue_monto / total_monto * 100) if total_monto > 0 else 0
                pct_ppd = (ppd_monto / total_monto * 100) if total_monto > 0 else 0
                pct_cobrado = (ppd_cobrado / total_monto * 100) if total_monto > 0 else 0
                pct_pendiente = (ppd_pendiente / total_monto * 100) if total_monto > 0 else 0

                # Creamos el DataFrame formateado con la estructura jerárquica idéntica a la vista web
                filas_resumen = [
                    {"Concepto": f"<font size=8 color='#6B7280'>Monto total</font><br/><b><font size=13 color='#1F2937'>MXN {total_monto:,.2f}</font></b>"},
                    {"Concepto": f"<font color='#2563EB'>●</font> <b><font color='#1F2937'>Facturado PUE</font></b><br/><font color='#4B5563'>MXN {pue_monto:,.2f} · {pct_pue:.1f}%</font>"},
                    {"Concepto": f"<font color='#60A5FA'>●</font> <b><font color='#1F2937'>Facturado PPD</font></b><br/><font color='#4B5563'>MXN {ppd_monto:,.2f} · {pct_ppd:.1f}%</font>"},
                    {"Concepto": f"&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<font color='#2563EB'>●</font> <b><font color='#1F2937'>PPD pendiente</font></b><br/>&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<font color='#4B5563'>MXN {ppd_pendiente:,.2f} · {pct_pendiente:.1f}%</font>"},
                    {"Concepto": f"&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<font color='#60A5FA'>●</font> <b><font color='#1F2937'>PPD cobrado</font></b><br/>&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;&nbsp;<font color='#4B5563'>MXN {ppd_cobrado:,.2f} · {pct_cobrado:.1f}%</font>"}
                ]
                
                df_metodo_pdf = pd.DataFrame(filas_resumen)[["Concepto"]]
                
                pdf_elements.append({
                    "type": "table",
                    "title": "Resumen del Método de Cobro",
                    "df": df_metodo_pdf,
                    "white_background": True,
                })
            except Exception as e:
                pass

        st.divider()
    else:
        d = df.copy()
        es_pue, es_ppd = d["Metodo_Pago"].eq("PUE"), d["Metodo_Pago"].eq("PPD")
        d["Monto_PUE"] = d[col_monto].where(es_pue, 0.0)
        d["Monto_PPD_Cobrado"] = 0.0
        d["Monto_PPD_Pendiente"] = d[col_monto].where(es_ppd, 0.0)

        if complementos_periodo is None:
            st.info(
                '''Sin la base PAGO solo se muestran importes facturados por método de pago.
                No se determina cuánto PPD se cobró ni cuánto sigue pendiente.''')
        else:
            st.info(
                '''La base PAGO no permite relacionar los complementos con cada factura. Se muestra la facturación
                por método y mes; el cobro PPD y su saldo se presentan solo de forma global.''')

        st.divider()
        st.markdown("**Facturación**")
        fig_tiempo = _fig_facturacion_tiempo(d, col_monto, nomina_mensual=nomina_mensual)
        render_grafica(fig_tiempo, key="ing_facturacion_tiempo")
        if pdf_elements is not None:
            pdf_elements.append({
                "type": "image",
                "title": ("Facturación Recibida "
                          if nomina_mensual is not None
                          else "Facturación Emitida"),
                "fig": fig_tiempo,
                "custom_height": 250,
            })

        st.divider()
        st.markdown("**Ingresos facturados**")
        fig_ing_fact = _fig_ingresos_facturados(d, col_monto, nomina_mensual=nomina_mensual)
        render_grafica(fig_ing_fact, key="ingresos_facturados")
        if pdf_elements is not None:
            pdf_elements.append({
                "type": "image",
                "title": "Ingresos Facturados por Año",
                "fig": fig_ing_fact,
            })

        st.divider()
        st.markdown("**Método de pago**")
        monto_pue = float(d.loc[es_pue, col_monto].sum())
        monto_ppd = float(d.loc[es_ppd, col_monto].sum())
        resumen = {
            "total": monto_pue + monto_ppd,
            "pue": monto_pue,
            "ppd": monto_ppd,
            "pendiente": 0.0,
            "cobrado": monto_ppd,
        }
        fig_pie = _fig_pie_metodo_cobro(resumen, realizado="facturado")
        c_pie, c_tabla = st.columns([1, 1], gap="medium")
        with c_pie:
            render_grafica(fig_pie, key="ing_metodo_cobro")
        with c_tabla:
            st.markdown(
                _html_resumen_metodo_cobro(
                    resumen, col_monto, rotular_base=False, incluir_detalle_ppd=False),
                unsafe_allow_html=True,
            )
            if complementos_periodo is not None:
                st.caption("El cobro PPD global no está distribuido entre facturas.")
        if pdf_elements is not None:
            pdf_elements.append({
                "type": "image",
                "section_title": "3. Estructura de la Facturación",
                "title": "Método de pago",
                "fig": fig_pie,
                "preserve_textfont_size": True,
            })
            pdf_elements.append({
                "type": "table",
                "title": "Resumen — Método de pago",
                "df": pd.DataFrame({
                    "Concepto": [
                        _html_resumen_metodo_cobro(
                            resumen,
                            col_monto,
                            rotular_base=False,
                            incluir_detalle_ppd=False,
                            formato_pdf=True,)],}),
                "white_background": True,
            })

        st.divider()

    st.subheader("Concentración y Riesgo de Dependencia")
    st.markdown("**Top 10 clientes de cada año**", help=AYUDA_TOP10_ANUAL)
    if df["Año"].nunique() < 2:
        st.info("El Bump Chart compara posiciones entre años: selecciona al menos dos ejercicios.")
    else:
        fig_bump = _fig_bump_anual(df, col_monto)
        render_grafica(fig_bump, key="ing_bump_anual", width="stretch")
        
        if pdf_elements is not None:
            pdf_elements.append({
                "type": "image",
                "section_title": "4. Concentración y Riesgo de Dependencia",
                "title": "Top 10 Clientes de Cada Año",
                "fig": fig_bump,
                "custom_height": 240,
            })
