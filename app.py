# Punto de entrada principal (UI, Sidebar, Enrutador)
'''
El archivo raíz que inicializa Streamlit, configura la barra lateral para 
sincronizar archivos desde Google Drive o localmente (Lazy Loading),
aplica los estilos globales, enruta los módulos y maneja las funciones de control.
'''

import os

os.environ.setdefault("ARROW_DEFAULT_MEMORY_POOL", "system")

import hashlib
import sys

from debug_log import log_paso, logger
log_paso("Inicio de importaciones de la aplicación")

import streamlit as st
from views.executive_view import (modulo_riesgo)
from views.income_view import (modulo_ingresos)
from views.expense_view import (modulo_egresos)
from views.income_expense_detail import (modulo_ingresos_sat)
from components.styles import  CSS_FUENTE_GLOBAL, CSS_PANTALLA_SELECCION
from config import CSS_TARJETAS_KPI

# 2. Inyectar estilos globales (Asegúrate de tener unsafe_allow_html=True en TODOS)
st.markdown(CSS_FUENTE_GLOBAL, unsafe_allow_html=True)

class ArchivoDrive:
    def __init__(self, name, id):
        self.name = name
        self.id = id
        
    def getvalue(self):
        return self
        
    def descargar(self):
        from drive_service import descargar_archivo_drive 
        return descargar_archivo_drive(self.id)

class ArchivoGrupoSeguro:
    def __init__(self, archivos):
        self.archivos = archivos
        self.name = archivos[-1].name if archivos else "grupo_archivos"

    def getvalue(self):
        return self.archivos


def _agregar_huella_contenido(huella, contenido) -> None:
    if hasattr(contenido, "file_hash"):
        huella.update(b"path")
        huella.update(contenido.file_hash.encode("ascii"))
    elif isinstance(contenido, (bytes, bytearray, memoryview)):
        huella.update(b"bytes")
        huella.update(hashlib.sha256(contenido).digest())
    elif isinstance(contenido, os.PathLike):
        huella.update(b"path")
        with open(os.fspath(contenido), "rb") as archivo:
            for bloque in iter(lambda: archivo.read(1024 * 1024), b""):
                huella.update(bloque)
    elif hasattr(contenido, "contenido"):
        _agregar_huella_contenido(huella, contenido.contenido)
    elif hasattr(contenido, "getvalue"):
        _agregar_huella_contenido(huella, contenido.getvalue())
    elif isinstance(contenido, (tuple, list)):
        huella.update(b"group")
        for parte in contenido:
            if isinstance(parte, tuple) and len(parte) == 2:
                nombre, contenido_parte = parte
                huella.update(str(nombre).encode("utf-8"))
                _agregar_huella_contenido(huella, contenido_parte)
            else:
                _agregar_huella_contenido(huella, parte)


def _huella_archivos_validacion(tipos_archivo: dict) -> str:
    huella = hashlib.sha256()
    for tipo, archivos in sorted(tipos_archivo.items()):
        for archivo in archivos:
            huella.update(tipo.encode("utf-8"))
            huella.update(archivo.name.encode("utf-8"))
            if hasattr(archivo, "id"):
                huella.update(str(archivo.id).encode("utf-8"))
                continue
            _agregar_huella_contenido(huella, archivo)
    return huella.hexdigest()


def _clasificar_nombre_archivo(nombre: str) -> str | None:
    nombre = nombre.lower()
    if any(texto in nombre for texto in (
        "financial-ratios", "financial_ratios", "razones financieras"
    )):
        return "razones_financieras"
    if (
        nombre.startswith("fix") or "_fix" in nombre or "fix_" in nombre
        or "banxico" in nombre or "tipo de cambio" in nombre
    ):
        return "fix"
    if "emitid" in nombre and "producto" in nombre:
        return "ingresos_productos"
    if "emitid" in nombre:
        return "ingresos_facturas"
    if "cliente" in nombre and "pago" in nombre:
        return "ingresos_pago"
    if "producto" in nombre:
        return "egresos_productos"
    if "recibid" in nombre and "pago" in nombre:
        return "egresos_pago"
    if "recibid" in nombre:
        return "egresos_facturas"
    if "nomina" in nombre or "nómina" in nombre:
        return "nomina"
    return None


def _reiniciar_diagnostico() -> None:
    from core.loader import materializar_archivos_subidos

    scopes = {
        key[len("uploaded_meta_") :]
        for key in st.session_state
        if key.startswith("uploaded_meta_")
    }
    scopes.add("main")
    for scope in scopes:
        materializar_archivos_subidos([], scope=scope)
    st.cache_data.clear()
    versiones_uploader = {
        key: int(st.session_state.get(key, 0)) + 1
        for key in st.session_state
        if key.endswith("_uploader_version")
    }
    versiones_uploader["main_uploader_version"] = (
        int(st.session_state.get("main_uploader_version", 0)) + 1
    )
    for k in list(st.session_state.keys()):
        del st.session_state[k]
    st.session_state.update(versiones_uploader)
    st.rerun()
    
def main() -> None:
    st.set_page_config(page_title="Facturación Emitida e Ingresos Corporativos", page_icon=":material/leaderboard:", layout="wide")
    st.markdown(CSS_TARJETAS_KPI, unsafe_allow_html=True)

    # INICIALIZACIÓN DE ESTADOS
    if 'regimen' not in st.session_state:
        st.session_state['regimen'] = None
    if 'paso_completado' not in st.session_state:
        st.session_state['paso_completado'] = False

    # ==================================================
    # PANTALLA 1: SELECCIÓN DE RÉGIMEN (Pantalla Completa)
    # ==================================================
    if st.session_state['regimen'] is None:
        
        # Inyectamos el CSS modular de la pantalla inicial
        st.markdown(CSS_PANTALLA_SELECCION, unsafe_allow_html=True)
        
        st.markdown("""
            <div class='container-bienvenida'>
                <h1 style='color: #0F172A; font-weight: 800; font-size: 2.5rem;'>Selecciona el tipo de contribuyente </h1>
                <p class='sub-bienvenida'>Para comenzar, necesitamos personalizar tus preferencias.</p>
            </div>
        """, unsafe_allow_html=True)
        
        col1, col2 = st.columns(2)
        
        with col1:
            with st.container(border=True):
                st.markdown("""
                <div style='text-align: center;'>
                    <div style='margin-bottom: 5px;'>
                        <img src='https://i.postimg.cc/rmKvZkg6/undraw-business-pitch-h9yw.png' alt='Persona Física' style='width: 180px; height: auto;'>
                    </div>
                    <h2 style='color: #1E3A8A; font-weight: 700; margin: 0;'>Persona Física</h2>
                    <p style='color: #64748B; font-size: 0.9rem; margin-bottom: 20px;'>Análisis simplificado</p>
                    <hr style='border: 0; border-top: 1px solid #E2E8F0; margin: 20px 0;'>
                    <div class='bullet'>1. Facturas Emitidas<br>2. Facturas Recibidas<br>3. Nómina de ingreso</div>
                </div>
                <br>
                """, unsafe_allow_html=True)
                if st.button("Elegir Persona Física", width='stretch' , key="btn_pf"):
                    st.session_state['regimen'] = "Persona Física"
                    st.rerun()

        with col2:
            with st.container(border=True):
                st.markdown("""
                <div style='text-align: center;'>
                    <div style='margin-bottom: 5px;'>
                        <img src='https://i.postimg.cc/xT5qSGnN/undraw-charts-31si.png' alt='Persona Moral' style='width: 189px; height: auto;'>
                    </div>
                    <h2 style='color: #1E3A8A; font-weight: 700; margin: 0;'>Persona Moral</h2>
                    <p style='color: #64748B; font-size: 0.9rem; margin-bottom: 20px;'>Análisis integral</p>
                    <hr style='border: 0; border-top: 1px solid #E2E8F0; margin: 20px 0;'>
                    <div class='bullet'>1. Emitidos y Recibidos <br>2. Complementos de Pago <br>3. Nómina <br>4. Pagos Clientes (Operaciones con divisas, etc.) <br></div>
                </div>
                <br>
                """, unsafe_allow_html=True)
                if st.button("Elegir Persona Moral", width='stretch' , key="btn_pm"):
                    st.session_state['regimen'] = "Persona Moral"
                    st.rerun()
            
        st.stop()


    # ==================================================
    # PANTALLA 2: BARRA LATERAL Y CARGA DE ARCHIVOS
    # ==================================================
    with st.sidebar:
        
        st.header(f"Carga de Datos para {st.session_state['regimen']}")

            
        if st.button("Cambiar Tipo de Contribuyente", key="btn_regresar"):
            _reiniciar_diagnostico()

        st.markdown("---")
        
        metodo_carga = st.toggle("Empresa con múltiples archivos (Usar Google Drive)", value=False)
        
        tipos_archivo = {
            "ingresos_facturas": [], "ingresos_pago": [], "egresos_facturas": [],
            "ingresos_productos": [], "egresos_productos": [], "egresos_pago": [],
            "nomina": [], "fix": [], "razones_financieras": []
        }
        timbrado_omitido = False
        no_clasificados = []
        archivos_listos = False

        if metodo_carga:
            st.write("Conecta tu carpeta para tus reportes.")
            folder_id = st.text_input("ID de la carpeta de Drive:", placeholder="Ej. 1A2B3C4D5E...", key="drive_f_id")
            
            if st.button("Sincronizar Carpeta ", type="primary", disabled=not folder_id):
                with st.spinner("Buscando y clasificando en Drive..."):
                    from drive_service import listar_archivos_carpeta
                    log_paso("Inicio de sincronización de archivos de Drive")
                    archivos_en_drive = listar_archivos_carpeta(folder_id)
                    log_paso("Fin de sincronización de archivos de Drive")
                    
                    for f_info in archivos_en_drive:
                        nombre = f_info["name"].lower()
                        if "timbrad" in nombre and "emitid" not in nombre:
                            timbrado_omitido = True
                            continue
                        
                        tipo = _clasificar_nombre_archivo(nombre)
                        if tipo is None:
                            no_clasificados.append(f_info["name"])
                            continue
                            
                        tipos_archivo[tipo].append(ArchivoDrive(f_info["name"], f_info["id"]))
                    
                    st.session_state['cache_archivos_drive'] = tipos_archivo
                    st.session_state['paso_completado'] = True
                    st.success(f"Se clasificaron {sum(len(v) for v in tipos_archivo.values())} archivos.")

            if 'cache_archivos_drive' in st.session_state:
                tipos_archivo = st.session_state['cache_archivos_drive']
                archivos_listos = True

        else:
            from core.loader import (
                archivos_subidos_persistidos,
                materializar_archivos_subidos,
            )

            version_key = "main_uploader_version"
            version = int(st.session_state.get(version_key, 0))
            archivos_subidos = st.file_uploader(
                "Sube tus reportes aquí (Excel/CSV/XLSB/Parquet)",
                type=["csv", "xlsx", "xls", "xlsb", "parquet", "pqt"],
                accept_multiple_files=True,
                key=f"main_uploader_{version}",
            )
            scopes_por_tipo = {
                tipo: f"main_{tipo}" for tipo in tipos_archivo
            }
            referencias_existentes = [
                archivo.getvalue()
                for scope in scopes_por_tipo.values()
                for archivo in archivos_subidos_persistidos(scope)
            ]

            if archivos_subidos:
                archivos_por_tipo = {tipo: [] for tipo in tipos_archivo}
                for f in archivos_subidos:
                    nombre = f.name.lower()
                    if "timbrad" in nombre and "emitid" not in nombre:
                        timbrado_omitido = True
                        continue
                    
                    tipo = _clasificar_nombre_archivo(nombre)
                    if tipo is None:
                        no_clasificados.append(f.name)
                        continue
                    archivos_por_tipo[tipo].append(f)

                for tipo, scope in scopes_por_tipo.items():
                    if archivos_por_tipo[tipo]:
                        materializar_archivos_subidos(
                            archivos_por_tipo[tipo],
                            scope=scope,
                            contenidos_conservados=referencias_existentes,
                        )
                st.session_state["archivos_timbrado_omitidos"] = timbrado_omitido
                st.session_state["archivos_no_clasificados"] = no_clasificados
                st.session_state['paso_completado'] = True
                st.session_state[version_key] = version + 1
                log_paso(
                    "Uploads persistidos en /tmp; se rota la key para liberar "
                    "el buffer del uploader"
                )
                st.rerun()

            for tipo, scope in scopes_por_tipo.items():
                tipos_archivo[tipo] = archivos_subidos_persistidos(scope)

            referencias_cargadas = [
                (scope, archivo)
                for tipo, scope in scopes_por_tipo.items()
                for archivo in tipos_archivo[tipo]
            ]
            if referencias_cargadas:
                st.caption("Archivos guardados en esta sesión:")
                for scope, archivo in referencias_cargadas:
                    col_archivo, col_quitar = st.columns([5, 1])
                    try:
                        tamano = archivo.contenido.path.stat().st_size
                    except FileNotFoundError:
                        tamano = 0
                    col_archivo.caption(f"{archivo.name} · {tamano:,} bytes")
                    if col_quitar.button(
                        "",
                        icon=":material/delete:",  # o ":material/close:"
                        key=f"quitar_{scope}_{archivo.file_id}",
                        help="Quitar archivo",
                        ):
                        conservar = [
                            otro.getvalue()
                            for otro_scope, otro in referencias_cargadas
                            if otro_scope == scope
                            and otro.file_id != archivo.file_id
                        ]
                        materializar_archivos_subidos(
                            [], scope=scope, contenidos_conservados=conservar
                        )
                        st.rerun()
                archivos_listos = True

            timbrado_omitido = st.session_state.get(
                "archivos_timbrado_omitidos", timbrado_omitido
            )
            no_clasificados = st.session_state.get(
                "archivos_no_clasificados", no_clasificados
            )

        if st.button("Limpiar Diagnóstico y Reiniciar"):
            _reiniciar_diagnostico()

        if timbrado_omitido:
            st.warning("Archivos de Timbrado omitidos.")
        if no_clasificados:
            st.warning("Archivos ignorados: " + ", ".join(no_clasificados))

        huella_archivos = _huella_archivos_validacion(tipos_archivo)
        if st.session_state.get("huella_archivos_validacion") != huella_archivos:
            st.session_state["huella_archivos_validacion"] = huella_archivos
            st.session_state["estado_validacion"] = "pendiente"
            st.session_state["alertas_fiscales"] = []
            st.session_state["regimen_no_verificado"] = False

        if archivos_listos:

            if 'estado_validacion' not in st.session_state:
                st.session_state['estado_validacion'] = 'pendiente'
                st.session_state['alertas_fiscales'] = []

            if st.session_state['estado_validacion'] == 'pendiente':
                archivos_fiscales = any(tipos_archivo.get(clave) for clave in (
                    "ingresos_facturas", "egresos_facturas", "nomina"
                ))
                if not archivos_fiscales:
                    st.session_state['estado_validacion'] = 'ok'
                    st.session_state["regimen_no_verificado"] = False
                else:
                    with st.spinner("Analizando datos..."):
                        from core.loader import validar_congruencia_fiscal
                        log_paso("Inicio de validación de congruencia fiscal")
                        alertas = validar_congruencia_fiscal(tipos_archivo, st.session_state['regimen'])
                        log_paso("Fin de validación de congruencia fiscal")

                        alertas_no_verificacion = [
                            alerta for alerta in alertas
                            if alerta.startswith("Los datos no bastan para verificar")
                        ]
                        alertas_reales = [
                            alerta for alerta in alertas
                            if not alerta.startswith("Los datos no bastan para verificar")
                        ]
                        if alertas_reales:
                            st.session_state['estado_validacion'] = 'error'
                            st.session_state['alertas_fiscales'] = alertas_reales
                            st.session_state["regimen_no_verificado"] = False
                        elif alertas_no_verificacion:
                            st.session_state['estado_validacion'] = 'ok'
                            st.session_state['alertas_fiscales'] = []
                            st.session_state["regimen_no_verificado"] = True
                        else:
                            st.session_state['estado_validacion'] = 'ok'
                            st.session_state["regimen_no_verificado"] = False
                st.rerun()

            elif st.session_state['estado_validacion'] == 'ok':

                if st.session_state.get("regimen_no_verificado", False):
                    st.warning(
                        "No se pudo verificar automáticamente el régimen con los RFC "
                        "de estos archivos. Puedes continuar; confirma que elegiste "
                        "el tipo de contribuyente correcto."
                    )
                if not st.session_state.get('toast_mostrado', False):
                    st.toast("Archivos validados y listos", icon="✅")
                    # Apagamos el interruptor para que no vuelva a salir
                    st.session_state['toast_mostrado'] = True
   
            def archivo_tipo(clave):
                arch_tipo = tipos_archivo.get(clave, [])
                if not arch_tipo: return None
                if len(arch_tipo) > 1: return ArchivoGrupoSeguro(arch_tipo)
                return arch_tipo[-1]

            file_ingresos_facturas = archivo_tipo("ingresos_facturas")
            file_ingresos_productos = archivo_tipo("ingresos_productos")
            file_ingresos_pago = archivo_tipo("ingresos_pago")
            file_egresos_facturas = archivo_tipo("egresos_facturas")
            file_egresos_productos = archivo_tipo("egresos_productos")
            file_egresos_pago = archivo_tipo("egresos_pago")
            file_nomina = archivo_tipo("nomina")
            file_fix = archivo_tipo("fix")
            file_razones = archivo_tipo("razones_financieras")
            
            hay_archivos_ruteados = any(f is not None for f in (
                file_ingresos_facturas, file_ingresos_pago,
                file_ingresos_productos, file_egresos_facturas, file_egresos_productos,
                file_egresos_pago, file_nomina, file_razones))
        else:
            hay_archivos_ruteados = False
            file_ingresos_facturas = file_ingresos_productos = file_ingresos_pago = file_egresos_facturas = file_egresos_productos = file_egresos_pago = file_nomina = file_fix = file_razones = None

        if hay_archivos_ruteados:
            modulo = st.radio("Módulo a Analizar:",
                              ["Dashboard Ejecutivo (Riesgo y Viabilidad)", "Ingresos (Auditoría Operativa)",
                               "Egresos (Auditoría Operativa)", "Barrido y Visoría"])
        else:
            modulo = "Dashboard Ejecutivo (Riesgo y Viabilidad)"

    # ==================================================
    # ZONA CENTRAL (Esperando carga o mostrando gráficos)
    # ==================================================

    # ---------------------------------------------------------
    # BARRERA CENTRAL DE ERROR
    # ---------------------------------------------------------
    if hay_archivos_ruteados and st.session_state.get('estado_validacion') == 'error':
        st.error("Ve a la barra lateral y haz clic en **'Cambiar Tipo de Contribuyente'** o **'Limpiar Diagnóstico'** para corregir la carga.")
        
        for alerta in st.session_state.get('alertas_fiscales', []):
            st.warning(alerta)
        # Detenemos la aplicación aquí. El enrutamiento y las gráficas jamás se ejecutarán.
        st.stop()

    if not hay_archivos_ruteados:
        st.success("Bienvenido al Analizador Financiero. Por favor, carga tus reportes en la barra lateral para comenzar.")
        st.stop()
    

    # ENRUTAMIENTO FINAL
    if modulo == "Dashboard Ejecutivo (Riesgo y Viabilidad)":
        log_paso("Inicio del módulo Dashboard Ejecutivo")
        modulo_riesgo(file_ingresos_facturas, file_ingresos_pago, file_egresos_facturas,
                      file_egresos_pago, file_nomina, file_egresos_productos=file_egresos_productos,
                      file_fix=file_fix, file_razones=file_razones,
                      file_ingresos_productos=file_ingresos_productos)
        log_paso("Fin del módulo Dashboard Ejecutivo")
    elif modulo == "Barrido y Visoría":
        log_paso("Inicio del módulo Barrido y Visoría")
        modulo_ingresos_sat(
            file_ingresos_facturas,
            file_egresos_facturas,
            file_egresos_productos=file_egresos_productos,
            file_emitidos_productos=file_ingresos_productos,
        )
        log_paso("Fin del módulo Barrido y Visoría")

    elif modulo == "Ingresos (Auditoría Operativa)":
        log_paso("Inicio del módulo Ingresos")
        modulo_ingresos(file_ingresos_facturas, file_ingresos_pago, None,
                        file_egresos_facturas, file_egresos_pago, file_nomina,
                        file_ingresos_productos=file_ingresos_productos,
                        file_egresos_productos=file_egresos_productos)
        log_paso("Fin del módulo Ingresos")
    else:
        log_paso("Inicio del módulo Egresos")
        modulo_egresos(file_egresos_facturas, file_egresos_pago, file_nomina, None,
                       file_ingresos_facturas, file_egresos_productos=file_egresos_productos)
        log_paso("Fin del módulo Egresos")

if __name__ == "__main__":
    try:
        log_paso("Inicio de ejecución de la aplicación")
        main()
    except Exception:
        logger.exception("Error no controlado en la ejecución de la aplicación")
        sys.stderr.flush()
        raise
