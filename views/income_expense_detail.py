from html import escape

import pandas as pd
import streamlit as st
from components.pdf_generator import generate_modular_pdf
from utils import _ArchivoMem
import re
from components.charts import (
    _html_tabla_clase_sat,
    _render_tabla_clase_sat,
    fig_barra_distribucion_100,

    fig_donut_declarado,
    fig_donut_facturado,
    html_barra_distribucion_100,
)

from config import CODIGO_VERSION, TOP_FILAS_CLASE_SAT
from debug_log import log_df, log_paso
from core.loader import (
    _actividades_constancia_sat,
    _clasificar_base_clase_sat,
    _datos_archivo_cache,
    _egresos_productos_cache,
    _emitidos_productos_cache,
    anios_5_archivos,
    archivos_subidos_persistidos,
    cargar_catalogo_sat,
    descripciones_clase_sat,
    materializar_archivos_subidos,
)

_TIPOS_ARCHIVO_CLASE_SAT = {
    "csv", "xlsx", "xls", "xlsb", "parquet", "pqt",
}


def _archivo_en_memoria(archivo) -> _ArchivoMem | None:
    if archivo is None:
        return None
    nombre, contenido = _datos_archivo_cache(archivo)
    return _ArchivoMem(nombre, contenido)


def _cargar_archivos_clase_sat() -> tuple[
    _ArchivoMem | None, _ArchivoMem | None, _ArchivoMem | None, _ArchivoMem | None]:
    version_key = "clase_sat_archivos_uploader_version"
    version = int(st.session_state.get(version_key, 0))
    archivos_nuevos = st.file_uploader(
        "Sube aquí las bases que falten. Los archivos cargados en este módulo tienen "
        "prioridad; si falta una base, se reutiliza la correspondiente de la barra "
        "lateral. También puedes cargar la Constancia de Situación Fiscal (PDF).",
        type=sorted(_TIPOS_ARCHIVO_CLASE_SAT | {"pdf"}),
        accept_multiple_files=True,
        key=f"clase_sat_archivos_uploader_{version}",)
    scope = "income_expense_detail"
    archivos_guardados = st.session_state.get(
        "clase_sat_archivos_persistidos",
        archivos_subidos_persistidos(scope),
    )
    if archivos_nuevos:
        archivos_nuevos_persistidos = materializar_archivos_subidos(
            archivos_nuevos,
            scope=scope,
            contenidos_conservados=[
                archivo.getvalue() for archivo in archivos_guardados
            ],
        )
        por_id = {archivo.file_id: archivo for archivo in archivos_guardados}
        por_id.update(
            {archivo.file_id: archivo for archivo in archivos_nuevos_persistidos}
        )
        st.session_state["clase_sat_archivos_persistidos"] = list(por_id.values())
        st.session_state[version_key] = version + 1
        log_paso(
            "Archivos del módulo persistidos en /tmp; se rota la key "
            "para liberar el buffer del uploader"
        )
        st.rerun()

    archivos_guardados = [
        archivo for archivo in archivos_guardados if archivo.contenido.path.is_file()
    ]
    st.session_state["clase_sat_archivos_persistidos"] = archivos_guardados

    bases = {"emitidos": [], "egresos": [], "encabezados": []}
    constancias = []
    no_reconocidos = []
    for archivo in archivos_guardados:
        extension = archivo.name.rsplit(".", 1)[-1].casefold()
        if extension == "pdf":
            constancias.append(archivo)
        elif extension in _TIPOS_ARCHIVO_CLASE_SAT:
            tipo_base = _clasificar_base_clase_sat(
                archivo.name, archivo.getvalue(), CODIGO_VERSION
            )
            if tipo_base in bases:
                bases[tipo_base].append(archivo)
            else:
                no_reconocidos.append(archivo.name)
        else:
            no_reconocidos.append(archivo.name)

    if no_reconocidos:
        st.error(
            "No se pudo identificar por sus columnas el tipo de base de: "
            + ", ".join(no_reconocidos)
        )
    elif any(len(archivos) > 1 for archivos in bases.values()) or len(constancias) > 1:
        st.warning(
            "Carga como máximo una base de CFDIs emitidos, una de recibidos por "
            "producto, una de encabezados SAT y una Constancia. Los archivos "
            "guardados anteriormente se conservaron."
        )
    else:
        if bases["emitidos"]:
            st.session_state["clase_sat_emitidos_productos_archivo_guardado"] = (
                bases["emitidos"][0].name, bases["emitidos"][0].getvalue()
            )
        if bases["egresos"]:
            st.session_state["clase_sat_egresos_productos_archivo_guardado"] = (
                bases["egresos"][0].name, bases["egresos"][0].getvalue()
            )
        if bases["encabezados"]:
            st.session_state["clase_sat_egresos_encabezados_archivo_guardado"] = (
                bases["encabezados"][0].name, bases["encabezados"][0].getvalue()
            )
        if constancias:
            st.session_state["csf_pdf_archivo_guardado"] = (
                constancias[0].name, constancias[0].getvalue()
            )

    for archivo in archivos_guardados:
        columna_archivo, columna_quitar = st.columns([5, 1])
        columna_archivo.caption(
            f"{archivo.name} · {archivo.contenido.path.stat().st_size:,} bytes"
        )
        if columna_quitar.button(
            "Quitar",
            key=f"clase_sat_quitar_{archivo.file_id}",
        ):
            restantes = [
                otro for otro in archivos_guardados
                if otro.file_id != archivo.file_id
            ]
            materializar_archivos_subidos(
                [],
                scope=scope,
                contenidos_conservados=[
                    otro.getvalue() for otro in restantes
                ],
            )
            st.session_state["clase_sat_archivos_persistidos"] = restantes
            for state_key in (
                "clase_sat_emitidos_productos_archivo_guardado",
                "clase_sat_egresos_productos_archivo_guardado",
                "clase_sat_egresos_encabezados_archivo_guardado",
                "csf_pdf_archivo_guardado",
            ):
                guardado = st.session_state.get(state_key)
                if (
                    guardado is not None
                    and getattr(guardado[1], "path", None) == archivo.contenido.path
                ):
                    st.session_state.pop(state_key, None)
            st.rerun()

    emitidos_guardados = st.session_state.get(
        "clase_sat_emitidos_productos_archivo_guardado"
    )
    egresos_guardados = st.session_state.get(
        "clase_sat_egresos_productos_archivo_guardado"
    )
    encabezados_guardados = st.session_state.get(
        "clase_sat_egresos_encabezados_archivo_guardado"
    )
    constancia_guardada = st.session_state.get("csf_pdf_archivo_guardado")
    for state_key, archivo_guardado, nombre in (
        (
            "clase_sat_emitidos_productos_archivo_guardado",
            emitidos_guardados,
            "Base CFDIs Emitidos Productos",
        ),
        (
            "clase_sat_egresos_productos_archivo_guardado",
            egresos_guardados,
            "Base CFDIs Recibidos Productos",
        ),
        (
            "clase_sat_egresos_encabezados_archivo_guardado",
            encabezados_guardados,
            "Base SAT CFDIs Recibidos (encabezados)",
        ),
        ("csf_pdf_archivo_guardado", constancia_guardada, "Constancia de Situación Fiscal"),
    ):
        if archivo_guardado is None:
            continue
        st.caption(f"{nombre} guardada: {archivo_guardado[0]}")

    emitidos = (
        _ArchivoMem(*emitidos_guardados) if emitidos_guardados is not None else None
    )
    egresos = (
        _ArchivoMem(*egresos_guardados) if egresos_guardados is not None else None
    )
    encabezados = (
        _ArchivoMem(*encabezados_guardados)
        if encabezados_guardados is not None
        else None
    )
    constancia = (
        _ArchivoMem(*constancia_guardada)
        if constancia_guardada is not None
        else None
    )
    return emitidos, egresos, encabezados, constancia


def modulo_ingresos_sat(
    file_ingresos,
    file_egresos,
    file_egresos_productos=None,
    file_emitidos_productos=None,
) -> None:
    anios_5 = anios_5_archivos(file_ingresos, file_egresos)
    pdf_elements = []

    st.title("Barrido y Visoría")

    f_emitidos_local, f_egresos_local, f_encabezados_local, f_constancia = (
        _cargar_archivos_clase_sat()
    )
    f_emitidos = (
        f_emitidos_local or _archivo_en_memoria(file_emitidos_productos)
    )
    f_egresos = (
        f_egresos_local or _archivo_en_memoria(file_egresos_productos)
    )
    f_encabezados = f_encabezados_local or _archivo_en_memoria(file_egresos)
    if f_egresos_local is None and file_egresos_productos is not None:
        st.caption(
            f"CFDIs Recibidos Productos reutilizados desde la barra lateral: "
            f"{f_egresos.name}."
        )
    if f_emitidos_local is None and file_emitidos_productos is not None:
        st.caption(
            f"CFDIs Emitidos Productos reutilizados desde la barra lateral: "
            f"{f_emitidos.name}."
        )

    actividades = _actividades_constancia_sat(f_constancia)
    anios_ingresos = _seccion_clave_sat(
        anios_5=anios_5,
        pdf_elements=pdf_elements,
        f_emitidos_productos=f_emitidos,
        f_encabezados_emitidos=_archivo_en_memoria(file_ingresos),
        actividades=actividades,)
    st.divider()
    _seccion_egresos_sat(
        f_egresos_productos=f_egresos,
        f_encabezados=f_encabezados,
        pdf_elements=pdf_elements,
        anios_ingresos=anios_ingresos,)

    st.divider()
    st.subheader("Exportación de Reporte - Barrido y visoría")
    st.write("Genera un PDF con las gráficas, la tabla y las notas de esta sección.")
    if st.button("Generar Reporte PDF", key="btn_generar_pdf_clase_sat", type="primary"):
        with st.spinner("Construyendo y maquetando el PDF..."):
            pdf_data = generate_modular_pdf(
                title="",
                subtitle="",
                elements=pdf_elements,)
        st.download_button(
            label="Descargar reporte PDF",
            data=pdf_data,
            file_name="Reporte_Barrido_Visoria.pdf",
            mime="application/pdf",
            key="btn_download_pdf_clase_sat",
            type="secondary",)


def tabla_clase_sat(
    d: pd.DataFrame,
    descripciones: dict | None = None,
    top: int = TOP_FILAS_CLASE_SAT) -> pd.DataFrame:
    """Construye la matriz acumulada por ClaVe SAT de las partidas del periodo."""
    descripciones = descripciones or {}
    tiene_subtotal = "SubTotal_Neto_MXN" in d.columns
    cols = ["Clase", "Descripcion"]
    if tiene_subtotal:
        cols.append("Subtotal")
    cols.extend(["Total", "Pct", "Tipo"])
    if d.empty:
        return pd.DataFrame(columns=cols)

    columna_monto = "Monto_MXN" if "Monto_MXN" in d.columns else "Monto"
    columnas_suma = [columna_monto]
    if tiene_subtotal:
        columnas_suma.append("SubTotal_Neto_MXN")
    g = d.groupby("Clase")[columnas_suma].sum().reset_index()
    g = g.rename(columns={columna_monto: "Monto"})
    g = g.sort_values(["Monto", "Clase"], ascending=[False, True]).reset_index(drop=True)
    total = float(g["Monto"].sum())
    pct = lambda value: value / total * 100 if total else float("nan")
    filas = []
    for _, row in g.head(top).iterrows():
        fila = {
            "Clase": row["Clase"],
            "Descripcion": descripciones.get(row["Clase"], "Sin catálogo"),
            "Total": float(row["Monto"]),
            "Pct": pct(float(row["Monto"])),
            "Tipo": "fila",
        }
        if tiene_subtotal:
            fila["Subtotal"] = float(row["SubTotal_Neto_MXN"])
        filas.append(fila)
    resto_df = pd.DataFrame(columns=cols)
    if len(g) > top:
        g_resto = g.iloc[top:]
        filas_resto = []
        for _, row in g_resto.iterrows():
            subfila = {
                "Clase": row["Clase"],
                "Descripcion": descripciones.get(row["Clase"], "Sin catálogo"),
                "Total": float(row["Monto"]),
                "Pct": pct(float(row["Monto"])),
                "Tipo": "subfila",
            }
            if tiene_subtotal:
                subfila["Subtotal"] = float(row["SubTotal_Neto_MXN"])
            filas_resto.append(subfila)
        resto_df = pd.DataFrame(filas_resto, columns=cols)

        resto = float(g_resto["Monto"].sum())
        fila_resto = {
            "Clase": "Resto de Clases",
            "Descripcion": f"{len(g) - top:,} clases más",
            "Total": resto,
            "Pct": pct(resto),
            "Tipo": "resto",
        }
        if tiene_subtotal:
            fila_resto["Subtotal"] = float(g_resto["SubTotal_Neto_MXN"].sum())
        filas.append(fila_resto)
    fila_total = {
        "Clase": "Total",
        "Descripcion": "",
        "Total": total,
        "Pct": pct(total),
        "Tipo": "total",
    }
    if tiene_subtotal:
        fila_total["Subtotal"] = float(g["SubTotal_Neto_MXN"].sum())
    filas.append(fila_total)
    resultado = pd.DataFrame(filas, columns=cols)
    resultado.attrs["resto_df"] = resto_df
    return resultado


def _filtrar_actividades_csf_por_anio(
    actividades: pd.DataFrame,
    anios_seleccionados: list[int],
    anios_disponibles: list[int],) -> pd.DataFrame:
    """Conserva el histórico anterior al primer año seleccionado y los años elegidos."""
    if set(anios_seleccionados) == set(anios_disponibles):
        return actividades
    anios_inicio = pd.to_datetime(
        actividades["Fecha de inicio"], format="%d/%m/%Y", errors="coerce").dt.year
    historicas = anios_inicio < min(anios_seleccionados)
    seleccionadas = anios_inicio.isin(anios_seleccionados)
    return actividades.loc[historicas | seleccionadas].copy()


def _sufijo_periodo_clase_sat(
    anios_seleccionados: list[int], anios_disponibles: list[int]) -> str:
    if set(anios_seleccionados) == set(anios_disponibles):
        return " - Acumulado"
    return " - " + ", ".join(str(anio) for anio in sorted(anios_seleccionados))


def _algun_anio_actividad_fuera_periodo(
    actividades: pd.DataFrame, anios_periodo: list[int] | tuple) -> bool:
    """Indica si alguna actividad inició fuera de la ventana de análisis."""
    if actividades is None or actividades.empty or not anios_periodo:
        return False
    fechas = pd.to_datetime(
        actividades["Fecha de inicio"], format="%d/%m/%Y", errors="coerce")
    periodo = {int(anio) for anio in anios_periodo}
    anios_actividad = fechas.dt.year
    fuera_periodo = anios_actividad.notna() & ~anios_actividad.isin(periodo)
    return bool(periodo) and fuera_periodo.any()


def _datos_desde_donut(fig) -> tuple[list[str], list[float]]:
    """Extrae etiquetas limpias y valores directamente de la traza de la dona."""
    if not fig.data:
        return [], []
    traza = fig.data[0]
    raw_labels = getattr(traza, "labels", None)
    raw_values = getattr(traza, "values", None)
    labels = (
        [re.sub(r"\s*\(\d+(?:\.\d+)?%\)\s*$", "", str(x).strip()) for x in raw_labels]
        if raw_labels is not None
        else []
    )
    values = (
        [float(x) if pd.notna(x) else 0.0 for x in raw_values]
        if raw_values is not None
        else []
    )
    return labels, values


def _calcular_n_clases_corte(
    d: pd.DataFrame,
    modo: str,
    top_default: int = TOP_FILAS_CLASE_SAT,
) -> int:
    """Devuelve el número N de clases principales según el corte ('Top', '50%', '80%')."""
    if d.empty or modo not in ("80%"):
        return top_default

    columna_monto = "Monto_MXN" if "Monto_MXN" in d.columns else "Monto"
    g = (
        d.groupby("Clase", as_index=False)[columna_monto]
        .sum()
        .rename(columns={columna_monto: "Monto"})
        .sort_values(["Monto", "Clase"], ascending=[False, True])
        .reset_index(drop=True)
    )
    total = float(g["Monto"].sum())
    if total <= 0:
        return top_default

    umbral = 80.0 if modo == "80%" else 80.0
    pct = (g["Monto"] / total) * 100.0
    # Regla inclusiva: incluye las clases necesarias hasta alcanzar o cruzar el umbral
    n = int((pct.cumsum().shift(fill_value=0.0) < umbral).sum())
    return max(1, n)


def _seleccionar_corte_clases(d: pd.DataFrame, key: str) -> tuple[int, str]:
    """Calcula el corte fijo al 80% de cobertura y devuelve (N clases, modo)."""
    return _calcular_n_clases_corte(d, "80%", TOP_FILAS_CLASE_SAT), "80%"


def _seccion_clave_sat(
    anios_5: list[int] | tuple,
    pdf_elements: list | None,
    f_emitidos_productos: _ArchivoMem | None,
    f_encabezados_emitidos: _ArchivoMem | None,
    actividades: pd.DataFrame,) -> list[int]:
    """Muestra el perfil fiscal y agrega sus visualizaciones y notas al PDF."""
    subtitulo_seccion = "Estructura de Ingresos Facturados"
    st.subheader(
        subtitulo_seccion,
        help=(
            "Pone lo declarado en la Constancia de Situación Fis"
            "cal (CSF) frente a lo "
            "facturado, agrupado por la clave SAT completa de 8 dígitos de cada "
            "producto o servicio, según el catálogo oficial del SAT. La clave genérica "
            "01010101 no identifica qué se vendió. El anillo "
            "de actividades conserva el histórico anterior al primer año seleccionado y "
            "las actividades de los años elegidos; al seleccionar todos los años, muestra "
            "todas las actividades. El filtro también recalcula el anillo facturado y la "
            "tabla. Solo partidas asociadas por UUID a facturas activas; subtotal y total "
            "por partida se convierten a MXN usando la jerarquía de tipo de cambio."
        ),
    )

    encabezado_pdf: dict[str, str] | None = None
    if pdf_elements is not None:
        encabezado_pdf = {
            "type": "heading",
            "text": "Estructura de Ingresos Facturados",
        }
        pdf_elements.append(encabezado_pdf)

    if f_emitidos_productos is None:
        mensaje = "Carga la base «CFDIs Emitidos Productos» para analizar la facturación por clave SAT."
        st.info(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "callout",
                                 "text": escape(mensaje)})
        return []
    if f_encabezados_emitidos is None:
        mensaje = (
            "Para cruzar las partidas emitidas por UUID, carga la base "
            "«SAT CFDIs Emitidos» en la barra lateral."
        )
        st.info(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "callout", "text": escape(mensaje)})
        return []

    try:
        d = _emitidos_productos_cache(
            f_emitidos_productos.name,
            f_emitidos_productos.getvalue(),
            f_encabezados_emitidos.name,
            f_encabezados_emitidos.getvalue(),
            CODIGO_VERSION,
        )
    except (KeyError, ValueError) as e:
        mensaje = (
            f"Información insuficiente: «{f_emitidos_productos.name}» no trae las "
            f"columnas esperadas de conceptos de CFDI emitidos. {e.args[0]}"
        )
        st.info(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "callout",
                                 "text": escape(mensaje)})
        return []

    log_df("Barrido y Visoría | Cache de productos emitidos", d)

    if d.empty:
        mensaje = (
            f"La base «{f_emitidos_productos.name}» no trae partidas asociadas por UUID "
            "a facturas emitidas activas de tipo Factura con importes convertibles a MXN."
        )
        st.info(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "callout",
                                 "text": escape(mensaje)})
        return []
    if d.attrs.get("filas_sin_tipo_cambio"):
        st.warning(
            f"{d.attrs['filas_sin_tipo_cambio']:,} partidas extranjeras sin tipo de "
            "cambio válido se excluyeron."
        )

    catalogo = cargar_catalogo_sat()
    if catalogo is None:
        st.warning(
            "No se encontró el catálogo oficial del SAT (catCFDI.xls, hoja "
            "c_ClaveProdServ) en la carpeta data/ del proyecto: las descripciones "
            "oficiales no están disponibles.")
    descripciones = descripciones_clase_sat(d, catalogo)
    disponibles = sorted({int(anio) for anio in anios_5}) or sorted(
        int(anio) for anio in d["Anio"].unique())
    elegidos = st.pills(
        "Años de Ingresos",
        disponibles,
        selection_mode="multi",
        default=disponibles,
        key=f"clase_sat_anios_{'_'.join(map(str, disponibles))}",)
    if not elegidos:
        mensaje = "Selecciona al menos un año para ver el resumen y la matriz."
        st.info(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "callout",
                                 "text": escape(mensaje)})
        return disponibles

    anios_seleccionados = [int(anio) for anio in elegidos]
    d_sel = d[d["Anio"].isin(anios_seleccionados)]
    log_df("Barrido y Visoría | Productos emitidos del periodo", d_sel)
    if d_sel.empty:
        mensaje = "No hay partidas emitidas para los años seleccionados."
        st.info(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "callout",
                                 "text": escape(mensaje)})
        return disponibles

    n_clases_ingresos, modo = _seleccionar_corte_clases(
        d_sel, key="clase_sat_corte_ingresos"
    )
    if encabezado_pdf is not None:
        encabezado_pdf["text"] = f"Estructura de Ingresos Facturados"

    actividades_grafica = _filtrar_actividades_csf_por_anio(
        actividades, anios_seleccionados, disponibles)
    sufijo_periodo = _sufijo_periodo_clase_sat(anios_seleccionados, disponibles)
    fig_declarado = fig_donut_declarado(actividades_grafica)
    fig_facturado = fig_donut_facturado(d_sel, descripciones, top=5)
    for figura in (fig_declarado, fig_facturado):
        figura.update_layout(title_text=f"{figura.layout.title.text}{sufijo_periodo}")

    fig_declarado_pdf = fig_declarado
    fig_facturado_pdf = fig_facturado

   
    labels_dec, values_dec = _datos_desde_donut(fig_declarado)
    fig_facturado_barras = fig_donut_facturado(d_sel, descripciones)
    labels_fac, values_fac = _datos_desde_donut(fig_facturado_barras)
    titulo_dec = fig_declarado.layout.title.text or f"Distribución de actividades económicas declaradas{sufijo_periodo}"
    titulo_fac = fig_facturado.layout.title.text or f"Distribución de Facturación Emitida{sufijo_periodo}"
    fig_declarado_pdf = fig_barra_distribucion_100(
        titulo=titulo_dec,
        labels=labels_dec,
        values=values_dec,
        bar_width=0.52,
        texto_completo=True,
    )
    fig_facturado_pdf = fig_barra_distribucion_100(
            titulo=titulo_fac,
            labels=labels_fac,
            values=values_fac,
            bar_width=0.52,
        )
    st.markdown(
            html_barra_distribucion_100(
                titulo=titulo_dec,
                labels=labels_dec,
                values=values_dec,
            ),
            unsafe_allow_html=True,
        )
    st.markdown(
            html_barra_distribucion_100(
                titulo=titulo_fac,
                labels=labels_fac,
                values=values_fac,
            ),
            unsafe_allow_html=True,
        )

    st.markdown("#### Detalle de Facturación")
    tabla = tabla_clase_sat(d_sel, descripciones, top=n_clases_ingresos)
    _render_tabla_clase_sat(tabla, key_prefix=f"ingresos_{elegidos}")
   

    if pdf_elements is not None:
  
        pdf_elements.extend([
            {
                "type": "image",
                "fig": fig_declarado_pdf,
                "preserve_textfont_size": True,                
            },
            {
                "type": "image",
                "fig": fig_facturado_pdf,
                "preserve_textfont_size": True,
            },

        ])
  

    return disponibles


def _seccion_egresos_sat(
    f_egresos_productos: _ArchivoMem | None,
    f_encabezados: _ArchivoMem | None,
    pdf_elements: list | None,
    anios_ingresos: list[int] | tuple = (),) -> None:
    titulo = "Estructura de Egresos Facturados"
    st.subheader(
        titulo,
        help=(
            "Compara las actividades declaradas en la Constancia de Situación Fiscal "
            "con los egresos recibidos, agrupados por la clave SAT completa de 8 "
            "dígitos. Los importes se "
            "convierten a MXN por partida: tipo de cambio de la partida, luego el del "
            "encabezado por UUID y finalmente el DOF. Se muestran subtotal y total; "
            "se excluyen las claves de divisas 84121600 a 84121607."
        ),
    )
    if f_egresos_productos is None:
        mensaje = "Carga la base «CFDIs Recibidos Productos» para analizar los egresos por Clave SAT."
        st.info(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "heading",
                                 "text": titulo})
            pdf_elements.append({"type": "callout",
                                 "text": escape(mensaje)})
        return
    if f_encabezados is None:
        mensaje = (
            f"«{f_egresos_productos.name}» se identificó como base de productos, "
            "pero falta la base de encabezados «SAT CFDIs Recibidos» con UUID, "
            "Estatus y Tipo Documento. Si los productos no incluyen «UUID CFDI "
            "Recibido», el cruce por Partida también necesita Fecha, RFC Emisor, "
            "Moneda, SubTotal y Total en los encabezados."
        )
        st.info(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "heading",
                                 "text": titulo})
            pdf_elements.append({"type": "callout",
                                 "text": escape(mensaje)})
        return

    try:
        d = _egresos_productos_cache(
            f_egresos_productos.name,
            f_egresos_productos.getvalue(),
            f_encabezados.name,
            f_encabezados.getvalue(),
            CODIGO_VERSION,
        )
    except (KeyError, ValueError) as e:
        mensaje = (
            f"No se pudieron preparar los egresos con «{f_egresos_productos.name}» "
            f"y «{f_encabezados.name}»: {e}"
        )
        st.error(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "heading",
                                 "text": titulo})
            pdf_elements.append({"type": "callout",
                                 "text": escape(mensaje)})
        return

    log_df("Barrido y Visoría | Cache de productos recibidos", d)

    filas_sin_cruce = d.attrs.get("filas_sin_cruce", 0)
    comprobantes_sin_cruce = d.attrs.get("comprobantes_sin_cruce", 0)
    filas_sin_tc = d.attrs.get("filas_sin_tipo_cambio", 0)
    filas_tc_dof = d.attrs.get("filas_tc_dof", 0)
    filas_descartadas = d.attrs.get("filas_descartadas", 0)

    if filas_sin_cruce:
        st.warning(
            f"Sin coincidencia con encabezados: {filas_sin_cruce:,} partidas de "
            f"{comprobantes_sin_cruce:,} comprobantes; se excluyeron."
        )
    if filas_tc_dof:
        st.caption(
            f"{filas_tc_dof:,} partidas usaron Tipo de Cambio DOF porque el Tipo de "
            "Cambio original no era válido."
        )
    if filas_sin_tc or filas_descartadas:
        st.warning(
            f"Se descartaron {filas_descartadas:,} partidas con clave, fecha, importe "
            f"o conversión inválida; {filas_sin_tc:,} no tenían un tipo de cambio "
            "válido ni en la columna original ni en la DOF."
        )

    disponibles = sorted({int(anio) for anio in anios_ingresos})
    if not disponibles:
        mensaje = (
            "No hay años disponibles en «Estructura de Ingresos Facturados» para "
            "filtrar los egresos."
        )
        st.info(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "heading", "text": titulo})
            pdf_elements.append({"type": "callout", "text": escape(mensaje)})
        return
    elegidos = st.pills(
        "Años de Egresos",
        disponibles,
        selection_mode="multi",
        default=disponibles,
        key=f"egresos_clase_sat_anios_{'_'.join(map(str, disponibles))}",
    )
    if not elegidos:
        mensaje = "Selecciona al menos un año para ver los egresos."
        st.info(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "heading",
                                 "text": titulo})
            pdf_elements.append({"type": "callout",
                                 "text": escape(mensaje)})
        return

    anios_seleccionados = [int(anio) for anio in elegidos]
    if d.empty:
        mensaje = "No hay partidas válidas de egresos; se muestran los años disponibles de ingresos."
        st.info(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "heading",
                                 "text": titulo})
            pdf_elements.append({"type": "callout",
                                 "text": escape(mensaje)})
        return

    d_sel = d[d["Anio"].isin(anios_seleccionados)]
    log_df("Barrido y Visoría | Productos recibidos del periodo", d_sel)
    if d_sel.empty:
        mensaje = "No hay partidas de egresos para los años seleccionados."
        st.info(mensaje)
        if pdf_elements is not None:
            pdf_elements.append({"type": "heading",
                                 "text": titulo})
            pdf_elements.append({"type": "callout",
                                 "text": escape(mensaje)})
        return
    catalogo = cargar_catalogo_sat()
    if catalogo is None:
        st.warning(
            "No se encontró el catálogo oficial del SAT; las descripciones oficiales "
            "no están disponibles.")
    descripciones = descripciones_clase_sat(d, catalogo)
    sufijo_periodo = _sufijo_periodo_clase_sat(anios_seleccionados, disponibles)

    n_clases_egresos, modo_egresos = _seleccionar_corte_clases(
        d_sel, key="clase_sat_corte_egresos"
    )

    fig_egresos = fig_donut_facturado(
        d_sel,
        descripciones,
        titulo="Distribución de Facturación Recibida",
        nombre_serie="Egresos recibidos",
        top=5,
    )

    fig_egresos.update_layout(title_text=f"{fig_egresos.layout.title.text}{sufijo_periodo}")

    
    fig_egresos_pdf = fig_egresos

    
    fig_egresos_barras = fig_donut_facturado(
            d_sel,
            descripciones,
            titulo="Distribución de Facturación Recibida",
            nombre_serie="Egresos recibidos",
            top=n_clases_egresos,
        )
    labels_egr, values_egr = _datos_desde_donut(fig_egresos_barras)
    titulo_egr = (
            fig_egresos.layout.title.text
            or f"Distribución de Facturación Recibida{sufijo_periodo}"
        )
    fig_egresos_pdf = fig_barra_distribucion_100(
            titulo=titulo_egr,
            labels=labels_egr,
            values=values_egr,
            bar_width=0.52,
        )
    st.markdown(
            html_barra_distribucion_100(
                titulo=titulo_egr,
                labels=labels_egr,
                values=values_egr,
            ),
            unsafe_allow_html=True,
        )

    st.markdown("#### Detalle de Facturación")
    tabla = tabla_clase_sat(d_sel, descripciones, top=n_clases_egresos)

    _render_tabla_clase_sat(tabla, key_prefix=f"egresos_{disponibles}")

    if pdf_elements is not None:
        pdf_elements.extend([
            {
                "type": "image",
                "section_title": titulo,
                "title": "",
                "fig": fig_egresos_pdf,
                "preserve_textfont_size": True,
            },

        ])
       