# Funciones de lectura, limpieza y caché (_cargar_base_cache, leer_facturas, etc.)
'''
Encargado de leer los archivos subidos (Excel/CSV), 
validar columnas, limpiar formatos de texto/fechas y gestionar la caché de Streamlit.
'''
import os
import tempfile
import threading
import time
import uuid

os.environ.setdefault("ARROW_DEFAULT_MEMORY_POOL", "system")

import pandas as pd
import pyarrow as pa
import streamlit as st
import io
import re
import gc
import hashlib
import numpy as np
from pathlib import Path
from core.duckdb_engine import (
    column_expression,
    date_expression,
    duckdb_session,
    number_expression,
    parquet_paths,
    parquet_scan_sql,
    parquet_schema,
    uuid_expression,
)
from utils import (_ArchivoMem, _ArchivoSubidoEnDisco, _ContenidoEnDisco,
                   ContenidoArchivo, _nb,
                   _norm, a_numero, a_fecha, buscar_columna,
                   tocar_archivo_temporal)
from debug_log import log_df, log_paso
from config import (CODIGO_VERSION, COLS_FACTURAS,
                    COLS_COMPLEMENTOS,COLS_COMPLEMENTOS_OPCIONALES,
                    COL_FECHA_REP,ANIOS_VENTANA, MES_ABREV, DIAS_GRACIA_PPD,
                    RUTA_ITAEE_DEFAULT, RUTA_INPP_DEFAULT, RUTA_INPC_DEFAULT,
                    DIAS_DESFASE_ALERTA, COLUMNAS_OPERACIONES_DIVISAS,COLS_EMITIDOS_PRODUCTOS,
                    COLS_EMITIDOS_PRODUCTOS_OPC,ETIQUETA_CLAVE_GENERICA,CLASE_GENERICA_SAT,
                    CLAVES_DIVISAS_EXCLUIR)

_INTERVALO_LIMPIEZA_TEMPORALES = 900
_ultima_limpieza_temporales: float | None = None
_bloqueo_limpieza_temporales = threading.Lock()


def limpiar_temporales_expirados(ttl_segundos: int = 7200) -> int:
    """Elimina cargas temporales expiradas, respetando las referencias activas."""
    global _ultima_limpieza_temporales

    ahora_monotonico = time.monotonic()
    with _bloqueo_limpieza_temporales:
        if (
            _ultima_limpieza_temporales is not None
            and ahora_monotonico - _ultima_limpieza_temporales
            < _INTERVALO_LIMPIEZA_TEMPORALES
        ):
            return 0
        _ultima_limpieza_temporales = ahora_monotonico

    carpeta_raiz = Path(tempfile.gettempdir()) / "st_uploads"
    if not carpeta_raiz.is_dir():
        return 0

    rutas_activas = set()
    for clave, metadatos in st.session_state.items():
        if not clave.startswith("uploaded_meta_") or not isinstance(metadatos, dict):
            continue
        for metadata in metadatos.values():
            ruta = metadata.get("path")
            if ruta:
                rutas_activas.add(os.path.abspath(os.fspath(ruta)))

    limite = time.time() - max(0, ttl_segundos)
    eliminados = 0
    for raiz, directorios, archivos in os.walk(carpeta_raiz, topdown=False):
        for nombre in archivos:
            ruta = os.path.abspath(os.path.join(raiz, nombre))
            if ruta in rutas_activas:
                continue
            try:
                if os.path.getmtime(ruta) < limite:
                    os.remove(ruta)
                    eliminados += 1
            except (FileNotFoundError, OSError):
                pass

        for nombre in directorios:
            ruta = os.path.abspath(os.path.join(raiz, nombre))
            if any(
                activa == ruta or activa.startswith(ruta + os.sep)
                for activa in rutas_activas
            ):
                continue
            try:
                if os.path.getmtime(ruta) < limite:
                    os.rmdir(ruta)
            except (FileNotFoundError, OSError):
                pass
    return eliminados


def archivos_subidos_persistidos(scope: str) -> list[_ArchivoSubidoEnDisco]:
    """Reconstruye archivos subidos desde sus metadatos ligeros de sesión."""
    metadatos = st.session_state.get(f"uploaded_meta_{scope}", {})
    return [
        _ArchivoSubidoEnDisco(nombre, file_id, Path(metadata["path"]), metadata["hash"])
        for file_id, metadata in metadatos.items()
        for nombre in (metadata["name"],)
        if Path(metadata["path"]).is_file()
    ]


def _liberar_memoria_arrow() -> None:
    gc.collect()
    pa.default_memory_pool().release_unused()


def materializar_archivos_subidos(
    archivos,
    scope: str = "main",
    contenidos_conservados=(),
) -> list[_ArchivoSubidoEnDisco]:
    """Persiste uploads una vez por file_id y conserva solo metadatos en session_state."""
    archivos = tuple(archivos or ())
    if archivos:
        limpiar_temporales_expirados()

    meta_key = f"uploaded_meta_{scope}"
    session_key = f"uploaded_session_{scope}"
    metadatos = st.session_state.setdefault(meta_key, {})
    session_id = st.session_state.setdefault(session_key, uuid.uuid4().hex)
    carpeta = Path(tempfile.gettempdir()) / "st_uploads" / f"{session_id}_{scope}"
    carpeta.mkdir(parents=True, exist_ok=True)

    resultado = []
    ids_actuales = set()
    for archivo in archivos:
        file_id = getattr(archivo, "file_id", None)
        if file_id is None:
            raise ValueError(
                f"El archivo subido «{getattr(archivo, 'name', 'desconocido')}» "
                "no incluye file_id."
            )
        file_id = str(file_id)
        ids_actuales.add(file_id)
        existente = metadatos.get(file_id)
        if (
            existente is not None
            and existente["name"] == archivo.name
            and Path(existente["path"]).is_file()
        ):
            resultado.append(
                _ArchivoSubidoEnDisco(
                    archivo.name,
                    file_id,
                    Path(existente["path"]),
                    existente["hash"],
                )
            )
            continue

        log_paso(
            f"Inicio de persistencia temporal del archivo {archivo.name} "
            f"({getattr(archivo, 'size', 0)} bytes)"
        )
        prefijo = re.sub(r"[^A-Za-z0-9_-]", "_", file_id)[:48] or "upload"
        descriptor, temporal = tempfile.mkstemp(
            prefix=f"{prefijo}_", suffix=Path(archivo.name).suffix, dir=carpeta
        )
        digest = hashlib.sha256()
        try:
            with os.fdopen(descriptor, "wb") as destino:
                archivo.seek(0)
                while True:
                    chunk = archivo.read(1024 * 1024)
                    if not chunk:
                        break
                    digest.update(chunk)
                    destino.write(chunk)
                archivo.seek(0)
            file_hash = digest.hexdigest()
            nombre_seguro = re.sub(r"[^A-Za-z0-9._-]", "_", Path(archivo.name).name)
            ruta_final = carpeta / f"{file_hash}_{nombre_seguro}"
            if ruta_final.exists():
                os.remove(temporal)
            else:
                os.replace(temporal, ruta_final)
        except Exception:
            if os.path.exists(temporal):
                os.remove(temporal)
            raise

        if existente is not None:
            ruta_anterior = Path(existente["path"])
            if ruta_anterior != ruta_final and ruta_anterior.is_file():
                ruta_anterior.unlink()
        metadatos[file_id] = {
            "name": archivo.name,
            "hash": file_hash,
            "path": str(ruta_final),
            "size": ruta_final.stat().st_size,
            "extension": Path(archivo.name).suffix,
        }
        resultado.append(
            _ArchivoSubidoEnDisco(archivo.name, file_id, ruta_final, file_hash)
        )
        log_paso(
            f"Fin de persistencia temporal del archivo {archivo.name} "
            f"| hash: {file_hash[:12]}"
        )

    rutas_conservadas = {
        str(contenido.path)
        for contenido in contenidos_conservados
        if isinstance(contenido, _ContenidoEnDisco)
    }
    for file_id in tuple(metadatos):
        if file_id in ids_actuales:
            continue
        ruta_metadata = metadatos[file_id]["path"]
        if ruta_metadata in rutas_conservadas:
            continue
        ruta = Path(metadatos.pop(file_id)["path"])
        if ruta.is_file():
            ruta.unlink()
    try:
        carpeta.rmdir()
    except OSError:
        pass
    return resultado


def _origen_archivo(contenido):
    if isinstance(contenido, _ContenidoEnDisco):
        tocar_archivo_temporal(contenido)
        return contenido.path
    if isinstance(contenido, (str, os.PathLike)):
        tocar_archivo_temporal(contenido)
        return os.fspath(contenido)
    return io.BytesIO(contenido)


def _reiniciar_origen_excel(origen):
    if isinstance(origen, (str, os.PathLike)):
        return origen
    if isinstance(origen, bytes):
        return io.BytesIO(origen)
    seek = getattr(origen, "seek", None)
    if callable(seek):
        try:
            seek(0)
            return origen
        except (OSError, ValueError):
            pass
    getvalue = getattr(origen, "getvalue", None)
    if callable(getvalue):
        return io.BytesIO(getvalue())
    raise ValueError("No se pudo reiniciar el origen del archivo Excel.")


def _abrir_excel_seguro(origen):
    try:
        return pd.ExcelFile(origen, engine="calamine")
    except Exception as error_calamine:
        origen = _reiniciar_origen_excel(origen)
        try:
            return pd.ExcelFile(origen)
        except Exception as error_fallback:
            raise error_fallback from error_calamine


def _leer_excel_seguro(
    origen, **kwargs
) -> pd.DataFrame | dict[str, pd.DataFrame]:
    libro = _abrir_excel_seguro(origen)
    try:
        with libro:
            return pd.read_excel(libro, **kwargs)
    except Exception as error_calamine:
        if libro.engine != "calamine":
            raise
        origen = _reiniciar_origen_excel(origen)
        try:
            with pd.ExcelFile(origen) as libro_fallback:
                return pd.read_excel(libro_fallback, **kwargs)
        except Exception as error_fallback:
            raise error_fallback from error_calamine


def _datos_archivo_cache(
    archivo,
) -> tuple[str, bytes | _ContenidoEnDisco | tuple[tuple[str, object], ...]]:
    nombre, contenido = _nb(archivo)
    if isinstance(contenido, list):
        partes = []
        for parte in contenido:
            bytes_parte = parte.descargar() if hasattr(parte, "descargar") else parte.getvalue()
            partes.append((parte.name, bytes_parte))
        return nombre, tuple(partes)
    if hasattr(contenido, "descargar"):
        contenido = contenido.descargar()
    return nombre, contenido


def _bytes_cacheables(archivo):
    if hasattr(archivo, "descargar"):
        archivo = archivo.descargar()
    elif hasattr(archivo, "getvalue") and not isinstance(archivo, bytes):
        archivo = archivo.getvalue()
    if isinstance(archivo, _ContenidoEnDisco):
        tocar_archivo_temporal(archivo)
        return archivo
    if isinstance(archivo, (str, os.PathLike)):
        ruta = Path(os.fspath(archivo))
        tocar_archivo_temporal(ruta)
        digest = hashlib.sha256()
        with ruta.open("rb") as origen:
            for chunk in iter(lambda: origen.read(1024 * 1024), b""):
                digest.update(chunk)
        return _ContenidoEnDisco(ruta, digest.hexdigest())
    if isinstance(archivo, (bytes, bytearray, memoryview)):
        return bytes(archivo)
    raise TypeError("El contenido del archivo debe ser bytes.")


def _normalizar_contenido_cache(
    nombre: str, contenido
) -> tuple[bytes | _ContenidoEnDisco | list[_ArchivoMem], str]:
    if isinstance(contenido, _ContenidoEnDisco):
        tocar_archivo_temporal(contenido)
        huella = hashlib.sha256()
        huella.update(nombre.encode("utf-8"))
        huella.update(b"file")
        huella.update(bytes.fromhex(contenido.file_hash))
        return contenido, huella.hexdigest()
    if hasattr(contenido, "descargar"):
        contenido = contenido.descargar()
    elif hasattr(contenido, "getvalue") and not isinstance(contenido, bytes):
        contenido = contenido.getvalue()
    if isinstance(contenido, _ContenidoEnDisco):
        return _normalizar_contenido_cache(nombre, contenido)

    huella = hashlib.sha256()

    def agregar_texto(texto: str) -> None:
        valor = texto.encode("utf-8")
        huella.update(len(valor).to_bytes(8, "big"))
        huella.update(valor)

    agregar_texto(nombre)
    if isinstance(contenido, (str, os.PathLike)):
        contenido = _bytes_cacheables(contenido)
        return _normalizar_contenido_cache(nombre, contenido)

    if isinstance(contenido, (bytes, bytearray, memoryview)):
        contenido_bytes = bytes(contenido)
        huella.update(b"file")
        huella.update(len(contenido_bytes).to_bytes(8, "big"))
        huella.update(contenido_bytes)
        return contenido_bytes, huella.hexdigest()

    if isinstance(contenido, (list, tuple)):
        huella.update(b"group")
        normalizados = []
        for parte in contenido:
            if (
                isinstance(parte, tuple)
                and len(parte) == 2
                and isinstance(parte[0], str)
            ):
                nombre_parte, contenido_parte = parte
            else:
                nombre_parte = getattr(parte, "name", nombre)
                contenido_parte = parte
            contenido_bytes = _bytes_cacheables(contenido_parte)
            agregar_texto(nombre_parte)
            if isinstance(contenido_bytes, _ContenidoEnDisco):
                huella.update(b"path")
                huella.update(bytes.fromhex(contenido_bytes.file_hash))
            else:
                huella.update(len(contenido_bytes).to_bytes(8, "big"))
                huella.update(contenido_bytes)
            normalizados.append(_ArchivoMem(nombre_parte, contenido_bytes))
        return normalizados, huella.hexdigest()

    raise TypeError("El contenido del archivo debe ser bytes o un grupo de archivos.")


def _preparar_archivos_cache(*archivos):
    normalizados = []
    firma = hashlib.sha256()
    for archivo in archivos:
        if archivo is None:
            firma.update(b"\x00")
            normalizados.append(None)
            continue
        if not isinstance(archivo, (tuple, list)) or len(archivo) != 2:
            raise TypeError("Cada archivo debe ser un par (nombre, contenido).")
        nombre, contenido = archivo
        contenido_normalizado, huella = _normalizar_contenido_cache(nombre, contenido)
        firma.update(b"\x01")
        firma.update(bytes.fromhex(huella))
        normalizados.append((nombre, contenido_normalizado))
    return normalizados, firma.hexdigest()


def cargar_base(
    uploaded_file, columnas_objetivo: set[str] | None = None
) -> pd.DataFrame:
    """Lector universal que delega a la función con caché."""
    nombre, contenido = _datos_archivo_cache(uploaded_file)
    return _cargar_base_cache(
        nombre, contenido, CODIGO_VERSION, columnas_objetivo
    )



def leer_archivo(
    nombre: str,
    contenido,
    columnas_objetivo: set[str] | None = None,
) -> pd.DataFrame:
    """
    Lee archivos infiriendo tipos nativos para ahorrar memoria.
    FASE 3: Filtra columnas desde la lectura (usecols).
    DESCARGA PEREZOSA EXTREMA: Destruye los bytes tras la lectura.
    """
    # 0. MANEJO DE MÚLTIPLES ARCHIVOS (Grupos)
    if isinstance(contenido, (list, tuple)):
        dfs = []
        for cont in contenido:
            if isinstance(cont, tuple) and len(cont) == 2 and isinstance(cont[0], str):
                nombre_archivo, contenido_parte = cont
            else:
                nombre_archivo = cont.name if hasattr(cont, "name") else nombre
                contenido_parte = cont

            # Extraemos los bytes de forma segura y perezosa
            if hasattr(contenido_parte, "descargar"):
                bytes_data = contenido_parte.descargar()
            elif hasattr(contenido_parte, "getvalue"):
                bytes_data = contenido_parte.getvalue()
            else:
                bytes_data = contenido_parte

            df_temp = leer_archivo(
                nombre_archivo,
                bytes_data,
                columnas_objetivo=columnas_objetivo,
            )
            dfs.append(df_temp)
            
            # Liberamos RAM de esta fracción antes de descargar la siguiente
            del bytes_data
            gc.collect()
            
        return pd.concat(dfs, ignore_index=True) if dfs else pd.DataFrame()

    # 0.5 ARCHIVO INDIVIDUAL PEREZOSO (Cuando no vienen en grupo)
    if hasattr(contenido, 'descargar'):
        contenido = contenido.descargar()
    elif hasattr(contenido, 'getvalue') and not isinstance(contenido, bytes):
        try:
            contenido = contenido.getvalue()
        except Exception:
            pass

    nombre_lower = nombre.lower()
    
    # 1. EL PORTERO DE COLUMNAS
    COLUMNAS_UTILES = {
        "uuid", "fechayhora", "fecha", "fechadeemision", "fechaemision",
        "rfcemisor", "nombreemisor", "razonsocialemisor", "nombredelemisor", "razonsocial", 
        "estatus", "tipodocumento", "tipodedocumento", "tipodecomprobante", 
        "metododepago", "total", "totalpercepciones", "importe", "clave",
        "saldoinicial", "saldofinal",
        "fechadepago", "fechapago", "documentorelacionado", "uuidrelacionado",
        "rfcreceptor", "nombrereceptor", "razonsocialreceptor", "razonsocialcliente", 
        "razonsocial1", "formadepago", "moneda", "tipodecambio", "serie", 
        "ivatrasladado", "tasaimpuestostrasladados", "importebase", "uuiddr", "subtotal", "montomxn", "descripcion",
        "totalmxntc", "subtotalmxntc", "uuidcfdiemitido", "uuidcfdiremitido",
        "cantidad", "valorunitario", "unidad", "unidaddemedida", "numeroorden", "numerodeorden",
        "numorden", "nodeorden", "orden", "ordencompra", "ordendecompra",
        "folio", "fechadeoperacion", "claveunidad", "clavesat", "codigosat", "descuento",
        "impuestostrasladados", "impuestosretenidos", "tipodecambiodof",
        "uuidcfdirecibido", "partida", "importelocaltrasladado",
        "importelocalretenido",
    }
    objetivos_columnas = (
        None
        if columnas_objetivo is None
        else {
            re.sub(r"[^a-z0-9]", "", _norm(str(columna)))
            for columna in columnas_objetivo
        }
    )
    
    def es_columna_util(col_name):
        n_original = _norm(str(col_name))
        n_limpio = re.sub(r'[^a-z0-9]', '', n_original)
        if objetivos_columnas is not None:
            return n_limpio in objetivos_columnas
        return (n_limpio in COLUMNAS_UTILES) or ("iva" in n_original and "reten" not in n_original)

    def leer_excel_filtrado(bytes_excel) -> pd.DataFrame:
        origen = _origen_archivo(bytes_excel)
        df_dummy = _leer_excel_seguro(origen, nrows=0)
        cols_a_leer = [c for c in df_dummy.columns if es_columna_util(c)]
        return _leer_excel_seguro(
            _origen_archivo(bytes_excel), usecols=cols_a_leer
        )

    def leer_csv_filtrado(bytes_csv, encoding: str) -> pd.DataFrame:
        origen = _origen_archivo(bytes_csv)
        try:
            return pd.read_csv(
                origen,
                sep=None,
                engine="python",
                encoding=encoding,
                usecols=es_columna_util,
            )
        except ValueError:
            columnas = pd.read_csv(
                _origen_archivo(bytes_csv),
                sep=None,
                engine="python",
                encoding=encoding,
                nrows=0,
            ).columns
            cols_a_leer = [col for col in columnas if es_columna_util(col)]
            return pd.read_csv(
                _origen_archivo(bytes_csv),
                sep=None,
                engine="python",
                encoding=encoding,
                usecols=cols_a_leer,
            )

    # 2. LECTURA QUIRÚRGICA
    if nombre_lower.endswith((".parquet", ".pqt")):
        import pyarrow.parquet as pq
        origen = _origen_archivo(contenido)
        esquema = pq.read_schema(origen)
        cols_a_leer = [c for c in esquema.names if es_columna_util(c)]
        df = pd.read_parquet(origen, columns=cols_a_leer)
        
    elif nombre_lower.endswith((".xlsx", ".xls", ".xlsb", ".ods")):
        df = leer_excel_filtrado(contenido)
            
    else:
        for codificacion in ("utf-8-sig", "latin-1"):
            try:
                df = leer_csv_filtrado(contenido, codificacion)
                break
            except UnicodeDecodeError:
                continue

    # 2.5 Destruimos los megabytes crudos en cuanto Pandas crea la pequeña tabla útil
    if isinstance(contenido, bytes):
        del contenido
    gc.collect()

    # 3. Formateo final
    df.columns = [" ".join(str(c).split()) for c in df.columns]
    cols_texto = df.select_dtypes(include=['object', 'string']).columns
    for col in cols_texto:
        df[col] = df[col].astype(str).str.strip()
    if nombre_lower.endswith((".parquet", ".pqt")):
        _liberar_memoria_arrow()

    return df



def resolver_columnas(df: pd.DataFrame, requeridas: dict[str, list[str]],
                      opcionales: dict[str, list[str]] | None = None) -> pd.DataFrame:
    """Renombra a nombres canónicos tolerando acentos/mayúsculas; error claro si falta alguna requerida."""
    por_norm = {_norm(c): c for c in df.columns}
    mapa, faltantes = {}, []
    for canonico, variantes in requeridas.items():
        origen = next((por_norm[_norm(v)] for v in [canonico, *variantes] if _norm(v) in por_norm), None)
        if origen is None:
            faltantes.append(canonico)
        else:
            mapa[origen] = canonico
    for canonico, variantes in (opcionales or {}).items():
        origen = next((por_norm[_norm(v)] for v in [canonico, *variantes] if _norm(v) in por_norm), None)
        if origen is not None:
            mapa[origen] = canonico
    if faltantes:
        raise KeyError(f"Faltan columnas: {faltantes}. Columnas encontradas: {list(df.columns)}")
    return df.rename(columns=mapa)


def _resolver_columnas_facturas(df: pd.DataFrame) -> pd.DataFrame:
    opcionales = {
        "Total": [],
        "Total MXN TC": [],
        "SubTotal": ["Subtotal"],
        "Subtotal MXN TC": [],
        "Moneda": [],
        "Tipo de Cambio": [],
    }
    df = resolver_columnas(df, COLS_FACTURAS, opcionales)
    if "Total" not in df.columns and "Total MXN TC" not in df.columns:
        raise KeyError("Falta la columna Total o Total MXN TC.")
    return df


def validar_columnas(columnas, requeridas: dict[str, list[str]], etiqueta: str) -> None:
    """Hard stop explícito de columnas (por concepto, tolerante a variantes/acentos/mayúsculas vía _norm()).

    Comprobación de conjuntos: si NINGUNA variante de un concepto requerido está en `columnas`, se aborta de
    inmediato con un st.error() visual y st.stop() -antes de intentar cualquier cálculo-, en vez de dejar que
    el error aparezca más abajo como una excepción de Python o como tarjetas en $0.
    """
    normalizadas = {_norm(c) for c in columnas}
    faltantes = [concepto for concepto, variantes in requeridas.items()
                if not any(_norm(v) in normalizadas for v in [concepto, *variantes])]
    if faltantes:
        st.error(f"Error en el archivo de {etiqueta}: Faltan las siguientes columnas requeridas para el "
                 f"cálculo: {faltantes}")
        st.stop()

def leer_facturas(nombre: str, contenido: ContenidoArchivo) -> tuple[pd.DataFrame, list[str]]:
    """Facturas emitidas: activas, filtradas y normalizadas a MXN desde Total MXN TC."""
    avisos: list[str] = []
    log_paso(f"Facturas emitidas | Inicio de lectura: {nombre}")
    columnas_lectura = {
        nombre
        for campo, variantes in COLS_FACTURAS.items()
        for nombre in (campo, *variantes)
    }
    columnas_lectura.update({
        "Total", "Total MXN TC", "SubTotal", "Subtotal", "Subtotal MXN TC",
        "Moneda", "Tipo de Cambio", "RFC Receptor", "Razon Social Receptor",
        "Nombre Receptor", "Razon Social Cliente", "Razon Social.1",
        "Forma de Pago",
    })
    base = leer_archivo(
        nombre, contenido, columnas_objetivo=columnas_lectura
    )
    log_df(f"Facturas emitidas | Lectura inicial: {nombre}", base)
    columnas_nombre_receptor = (
        "Razon Social Receptor", "Nombre Receptor", "Razon Social Cliente", "Razon Social.1",
        "Razon Social",
    )
    columnas_disponibles = []
    for nombre_columna in columnas_nombre_receptor:
        columna = buscar_columna(base.columns, nombre_columna)
        if columna is not None and columna not in columnas_disponibles:
            columnas_disponibles.append(columna)
    if columnas_disponibles:
        nombre_receptor = pd.Series("", index=base.index, dtype="object")
        for columna in columnas_disponibles:
            valores = base[columna].fillna("").astype(str).str.strip()
            presentes = ~valores.str.casefold().isin({"", "nan", "none", "null", "<na>"})
            nombre_receptor = nombre_receptor.mask(nombre_receptor.eq("") & presentes, valores)
            del valores, presentes
        base["_Nombre_Receptor_Archivo"] = nombre_receptor
        del nombre_receptor
    if buscar_columna(base.columns, "RFC Emisor") is None:
        columnas_razon_social = [
            columna for columna in base.columns
            if _norm(str(columna)) == _norm("Razon Social")
        ]
        if columnas_razon_social:
            base = base.drop(columns=columnas_razon_social)
        base["RFC Emisor"] = ""
        if not any(
            buscar_columna(base.columns, nombre) is not None
            for nombre in ("Nombre Emisor", "Razon Social Emisor", "Nombre del Emisor")
        ):
            base["Nombre Emisor"] = ""
    df = _resolver_columnas_facturas(base)
    del base
    if "Total MXN TC" not in df.columns:
        raise KeyError("La base de CFDIs emitidos requiere la columna Total MXN TC para sumar los importes en MXN.")
    n0 = len(df)

    tipo_crudo = df["Tipo Documento"].astype(str)
    es_ncr_crudo = tipo_crudo.str.contains("NCR", case=False, na=False)
    n_ncr_crudo = int(es_ncr_crudo.sum())
    es_factura = tipo_crudo.str.strip().str.upper() == "FACTURA"
    estatus = df["Estatus"].astype(str).str.strip().str.upper()
    df = df[estatus.isin(["ACTIVO", "VIGENTE"]) & (es_factura | es_ncr_crudo)].copy()
    del tipo_crudo, es_ncr_crudo, es_factura, estatus
    
    # Asegurar booleanos estrictos
    df["Es_NCR"] = df["Tipo Documento"].astype(str).str.contains("NCR", case=False, na=False).astype(bool)
    
    avisos.append(f"Facturas: {n0} filas leídas, {len(df)} con Estatus 'Activo' y Tipo 'Factura' o 'NCR' "
                  f"({n_ncr_crudo} NCR detectadas en el archivo, {int(df['Es_NCR'].sum())} tras el filtro).")

    # Asignación optimizada con categorías
    total_mxn = a_numero(df["Total MXN TC"])
    subtotal_mxn_tc = (
        a_numero(df["Subtotal MXN TC"])
        if "Subtotal MXN TC" in df.columns
        else None
    )
    subtotal_origen = (
        a_numero(df["SubTotal"])
        if "SubTotal" in df.columns
        else None
    )
    if subtotal_mxn_tc is None and subtotal_origen is not None:
        total_origen = a_numero(df["Total"])
        factor_total = total_mxn.div(total_origen.where(total_origen.ne(0)))
        subtotal_mxn_tc = subtotal_origen * factor_total
    if subtotal_mxn_tc is None:
        subtotal_mxn_tc = total_mxn
    factor_subtotal = subtotal_mxn_tc.div(total_mxn.where(total_mxn.ne(0))).where(
        total_mxn.ne(0), 1.0
    )
    df = df.assign(Fecha=a_fecha(df["Fecha y Hora"]),
                   Total=total_mxn,
                   SubTotal_MXN=subtotal_mxn_tc,
                   Factor_SubTotal=factor_subtotal,
                   Metodo_Pago=df["Metodo de Pago"].astype(str).str.upper().astype("category"))
    if "Subtotal MXN TC" in df.columns:
        df["SubTotal"] = a_numero(df["Subtotal MXN TC"])

    # Convertir las columnas originales a categorías para ahorrar RAM
    if "Estatus" in df.columns:
        df["Estatus"] = df["Estatus"].astype("category")
    if "Tipo Documento" in df.columns:
        df["Tipo Documento"] = df["Tipo Documento"].astype("category")

    ilegibles = (
        df["Fecha"].isna()
        | df["Total"].isna()
        | ~np.isfinite(df["Total"])
    )
    if ilegibles.any():
        n_ncr_perdidas = int((ilegibles & df["Es_NCR"]).sum())
        avisos.append(f"Facturas: {ilegibles.sum()} filas con fecha/total ilegible descartadas"
                      + (f" ({n_ncr_perdidas} de ellas eran NCR)." if n_ncr_perdidas else "."))
        df = df[~ilegibles]
    del ilegibles

    otro_metodo = ~df["Es_NCR"] & ~df["Metodo_Pago"].isin(["PUE", "PPD"])
    if otro_metodo.any():
        n_ncr_perdidas = int((otro_metodo & df["Es_NCR"]).sum())
        avisos.append(f"Facturas: {otro_metodo.sum()} filas con método distinto de PUE/PPD descartadas "
                      f"({df.loc[otro_metodo, 'Metodo_Pago'].unique().tolist()})"
                      + (f", {n_ncr_perdidas} de ellas NCR." if n_ncr_perdidas else "."))
        df = df[~otro_metodo]
    del otro_metodo

    dup = df["UUID"].duplicated()
    if dup.any():
        n_ncr_perdidas = int((dup & df["Es_NCR"]).sum())
        avisos.append(f"Facturas: {dup.sum()} UUID duplicados eliminados"
                      + (f" ({n_ncr_perdidas} de ellos NCR)." if n_ncr_perdidas else "."))
        df = df[~dup]
    del dup
    if df["Es_NCR"].any():
        avisos.append(f"Facturas: {int(df['Es_NCR'].sum())} Notas de Crédito (NCR) válidas para el análisis, "
                      f"por ${df.loc[df['Es_NCR'], 'Total'].abs().sum():,.2f} (magnitud absoluta).")

    n_nombres = df.groupby("RFC Emisor")["Nombre Emisor"].nunique()
    ambiguos = n_nombres[n_nombres > 1].index
    if len(ambiguos):
        avisos.append("Facturas: la columna de nombre trae varios valores para un mismo RFC Emisor "
                      "(parece ser el nombre del cliente, no el de la empresa); se identifica solo por RFC.")
        df = df.assign(**{"Nombre Emisor": df["Nombre Emisor"].where(~df["RFC Emisor"].isin(ambiguos), "")})

    col_rfc_receptor = buscar_columna(df.columns, "RFC Receptor")
    col_nombre_receptor = ("_Nombre_Receptor_Archivo"
                           if "_Nombre_Receptor_Archivo" in df.columns else
                           next((c for c in (buscar_columna(df.columns, n) for n in (
                               "Razon Social Receptor", "Nombre Receptor", "Razon Social Cliente",
                               "Razon Social.1")) if c), None))
    
    columnas = [
        "UUID", "Fecha", "RFC Emisor", "Nombre Emisor", "Metodo_Pago",
        "Total", "SubTotal_MXN", "Factor_SubTotal", "Es_NCR",
    ]
    if "SubTotal" in df.columns:
        columnas.append("SubTotal")
    renombres = {"RFC Emisor": "RFC_Emisor", "Nombre Emisor": "Nombre_Emisor"}
    for col, nuevo in ((col_rfc_receptor, "RFC_Receptor"), (col_nombre_receptor, "Nombre_Receptor"),
                       (buscar_columna(df.columns, "Forma de Pago"), "Forma_Pago")):
        if col is not None and col not in columnas:
            columnas.append(col)
            renombres[col] = nuevo
            
    df = (df[columnas].rename(columns=renombres)
          .sort_values("Fecha", kind="stable").reset_index(drop=True))
    return df, avisos


def leer_facturas_egresos(nombre: str, contenido: ContenidoArchivo) -> tuple[pd.DataFrame, list[str]]:
    """Facturación recibida: filtra comprobantes y normaliza Total/SubTotal a MXN."""
    avisos: list[str] = []
    columnas_lectura = {
        nombre
        for campo, variantes in COLS_FACTURAS.items()
        for nombre in (campo, *variantes)
    }
    columnas_lectura.update({
        "Total", "Total MXN TC", "SubTotal", "Subtotal", "Subtotal MXN TC",
        "Moneda", "Tipo de Cambio", "Forma de Pago", "Serie",
    })
    df = _resolver_columnas_facturas(
        leer_archivo(nombre, contenido, columnas_objetivo=columnas_lectura)
    )
    n0 = len(df)

    estatus_limpio = df["Estatus"].astype(str).str.strip().str.upper()
    vigente = estatus_limpio.isin(["VIGENTE", "ACTIVO"])
    if (~vigente).any():
        avisos.append(f"Facturación recibida: {int((~vigente).sum())} filas excluidas por Estatus distinto de "
                      f"'Vigente'/'Activo'.")
    df = df[vigente].copy()

    tipo_limpio = df["Tipo Documento"].astype(str).str.strip().str.upper()
    es_factura = tipo_limpio == "FACTURA"
    es_ncr = tipo_limpio == "NCR"
    excluidos_tipo = ~(es_factura | es_ncr)
    if excluidos_tipo.any():
        avisos.append(f"Facturación recibida: {int(excluidos_tipo.sum())} filas excluidas por Tipo Documento "
                      f"distinto de 'Factura'/'NCR'.")
    
    df["Es_NCR"] = es_ncr.astype(bool)
    df = df[~excluidos_tipo]
    
    avisos.append(f"Facturación recibida: {n0} filas leídas, {len(df)} vigentes de Tipo 'Factura'/'NCR' "
                  f"({int(df['Es_NCR'].sum())} NCR).")

    moneda = (
        df["Moneda"].fillna("").astype(str).str.strip().str.upper()
        if "Moneda" in df.columns
        else pd.Series("", index=df.index)
    )
    es_mxn = moneda.isin(
        ["", "NAN", "NONE", "NULL", "<NA>", "MXN", "PESO", "PESOS",
         "PESO MEXICANO", "PESOS MEXICANOS"]
    )
    tipo_cambio = (
        a_numero(df["Tipo de Cambio"])
        if "Tipo de Cambio" in df.columns
        else pd.Series(np.nan, index=df.index)
    )
    tc_valido = np.isfinite(tipo_cambio) & tipo_cambio.gt(0)
    factor_origen = tipo_cambio.where(~es_mxn & tc_valido, 1.0)
    factor_origen = factor_origen.where(es_mxn | tc_valido)
    if "Total MXN TC" in df.columns:
        total_mxn = a_numero(df["Total MXN TC"])
        total_valido = total_mxn.notna() & np.isfinite(total_mxn)
        factor_salida = pd.Series(1.0, index=df.index).where(total_valido)
        total_mxn = total_mxn.where(total_valido)
    else:
        total_mxn = a_numero(df["Total"]) * factor_origen
        total_valido = total_mxn.notna() & np.isfinite(total_mxn)
        factor_salida = pd.Series(1.0, index=df.index).where(total_valido)
        total_mxn = total_mxn.where(total_valido)

    subtotal_mxn = None
    if "Subtotal MXN TC" in df.columns:
        subtotal_mxn = a_numero(df["Subtotal MXN TC"])
    elif "SubTotal" in df.columns:
        subtotal_mxn = a_numero(df["SubTotal"]) * factor_origen
    if subtotal_mxn is None:
        subtotal_mxn = total_mxn
    factor_subtotal = subtotal_mxn.div(total_mxn.where(total_mxn.ne(0))).where(
        total_mxn.ne(0), 1.0
    )

    sin_tipo_cambio = ~es_mxn & ~tc_valido
    if "Total MXN TC" not in df.columns and sin_tipo_cambio.any():
        avisos.append(
            f"Facturación recibida: {int(sin_tipo_cambio.sum())} facturas extranjeras "
            "sin Tipo de Cambio válido se excluirán."
        )

    # Asignación optimizada con categorías
    df = df.assign(Fecha=a_fecha(df["Fecha y Hora"]),
                   Total=total_mxn,
                   SubTotal_MXN=subtotal_mxn,
                   Factor_SubTotal=factor_subtotal,
                   Factor_MXN=factor_salida,
                   Metodo_Pago=df["Metodo de Pago"].astype(str).str.upper().astype("category"))
    if subtotal_mxn is not None:
        df["SubTotal"] = subtotal_mxn

    if "Estatus" in df.columns:
        df["Estatus"] = df["Estatus"].astype("category")
    if "Tipo Documento" in df.columns:
        df["Tipo Documento"] = df["Tipo Documento"].astype("category")

    fecha_ilegible = df["Fecha"].isna()
    if fecha_ilegible.any():
        avisos.append(f"Facturación recibida: {int(fecha_ilegible.sum())} filas con Fecha y Hora ilegible descartadas.")
        df = df[~fecha_ilegible]

    otro_metodo = ~df["Es_NCR"] & ~df["Metodo_Pago"].isin(["PUE", "PPD"])
    if otro_metodo.any():
        avisos.append(f"Facturación recibida: {int(otro_metodo.sum())} filas con método distinto de PUE/PPD descartadas.")
        df = df[~otro_metodo]

    dup = df["UUID"].duplicated()
    if dup.any():
        avisos.append(f"Facturación recibida: {int(dup.sum())} UUID duplicados eliminados.")
        df = df[~dup]

    col_forma = buscar_columna(df.columns, "Forma de Pago")
    col_serie = buscar_columna(df.columns, "Serie")
    df["Serie"] = df[col_serie].fillna("").astype(str).str.strip() if col_serie else ""
    col_iva_total = buscar_columna(df.columns, "IVA Trasladado")
    columnas_iva = ([col_iva_total] if col_iva_total is not None else [
        col for col in df.columns
        if "iva" in _norm(col) and "reten" not in _norm(col) and "retencion" not in _norm(col)
    ])
    if columnas_iva:
        df["IVA_Trasladado"] = df[columnas_iva].apply(
            lambda columna: a_numero(columna).fillna(0.0)
        ).sum(axis=1)
        
    columnas_salida = [
        "UUID", "Fecha", "RFC Emisor", "Nombre Emisor", "Metodo_Pago", "Total",
        "SubTotal_MXN", "Factor_SubTotal", "Es_NCR", "Factor_MXN", "Serie",
    ]
    if "SubTotal" in df.columns:
        columnas_salida.append("SubTotal")
    if columnas_iva:
        columnas_salida.append("IVA_Trasladado")
    if col_forma is not None:
        columnas_salida.append(col_forma)
        
    df = (df[columnas_salida]
          .rename(columns={"RFC Emisor": "RFC_Emisor", "Nombre Emisor": "Nombre_Emisor", **({col_forma: "Forma_Pago"} if col_forma else {})})
          .sort_values("Fecha", kind="stable").reset_index(drop=True))
    return df, avisos

def leer_complementos(nombre: str, contenido: ContenidoArchivo) -> tuple[pd.DataFrame, list[str]]:
    """Complementos de pago: asigna el Monto MXN cobrado a su Fecha de Pago."""
    avisos: list[str] = []
    etiqueta = f"Complementos de pago ({nombre})"
    esquemas = {**COLS_COMPLEMENTOS, **COL_FECHA_REP}
    columnas_lectura = {
        nombre_columna
        for campo, variantes in {
            **esquemas,
            **COLS_COMPLEMENTOS_OPCIONALES,
        }.items()
        for nombre_columna in (campo, *variantes)
    }
    df = resolver_columnas(
        leer_archivo(
            nombre, contenido, columnas_objetivo=columnas_lectura
        ),
        esquemas,
        COLS_COMPLEMENTOS_OPCIONALES,
    )
    n0 = len(df)
    
    if "Estatus" in df.columns:
        estatus = df["Estatus"].astype(str).str.strip().str.upper()
        vigentes = estatus.isin(["ACTIVO", "VIGENTE"])
        df = df.loc[vigentes]
        df.drop(columns=["Estatus"], inplace=True)
        del estatus, vigentes
        avisos.append(f"{etiqueta}: {n0 - len(df)} filas descartadas por Estatus distinto de 'Activo'/'Vigente'.")
        
    col_rfc = buscar_columna(df.columns, "RFC Emisor")
    if col_rfc is None:
        avisos.append(f"{etiqueta}: la base no trae 'RFC Emisor'; los cobros no se pueden filtrar por RFC.")

    col_fecha = next(iter(COL_FECHA_REP))
    fechas = a_fecha(df[col_fecha])
    monto_mxn = a_numero(df["Monto MXN"])
    ilegibles = fechas.isna() | monto_mxn.isna() | ~np.isfinite(monto_mxn)
    if ilegibles.any():
        avisos.append(
            f"{etiqueta}: {int(ilegibles.sum())} filas con '{col_fecha}' o 'Monto MXN' ilegibles descartadas."
        )

    validas = ~ilegibles
    cobro_efectivo = monto_mxn.round(2)
    negativos = cobro_efectivo.loc[validas] < 0
    if negativos.any():
        avisos.append(f"{etiqueta}: {negativos.sum()} filas con Monto MXN negativo "
                      f"(${cobro_efectivo.loc[validas].loc[negativos].sum():,.2f}); se conservan.")

    col_uuid_dr = buscar_columna(df.columns, "UUID DR")
    col_forma = buscar_columna(df.columns, "Forma de Pago")
    indice_salida = df.index[validas]
    uuid_dr = (
        df.loc[validas, col_uuid_dr]
        if col_uuid_dr is not None
        else pd.Series("", index=indice_salida, dtype="object")
    )
    forma_pago = (
        df.loc[validas, col_forma].astype("category")
        if col_forma is not None
        else pd.Series("", index=indice_salida, dtype="object")
    )
    salida = pd.DataFrame({
        "UUID": df.loc[validas, "UUID"],
        "RFC_Emisor": (
            df.loc[validas, col_rfc]
            if col_rfc is not None
            else pd.Series("", index=indice_salida, dtype="object")
        ),
        "Fecha_Cobro": fechas.loc[validas],
        "Monto_MXN": cobro_efectivo.loc[validas],
        "Cobro_Efectivo": cobro_efectivo.loc[validas],
        "UUID_DR": uuid_dr.astype(str).str.strip().str.upper(),
        "Forma_Pago": forma_pago,
    }, index=indice_salida)
    avisos.append(
        f"{etiqueta}: {n0} filas leídas, {len(salida)} válidas, "
        f"{salida['UUID'].nunique()} complementos únicos (fecha que rige: {col_fecha})."
    )
    salida = salida.sort_values("Fecha_Cobro", kind="stable").reset_index(drop=True)
    del df, fechas, monto_mxn, cobro_efectivo, ilegibles
    del validas, negativos, uuid_dr, forma_pago
    gc.collect()
    _liberar_memoria_arrow()
    return salida, avisos

def preparar_complementos_egresos(
    df_rep: pd.DataFrame,
    col_monto: str,
    col_fecha: str,
    facturas: pd.DataFrame | None = None,
) -> pd.DataFrame:
    """Prepara complementos recibidos con monto MXN y periodo de su propia fecha de pago.

    Solo conserva registros activos/vigentes con fecha y monto legibles; los importes quedan redondeados
    a centavos y se mantienen negativos cuando corresponda.
    """
    df_rep = df_rep.copy()
    col_estatus = buscar_columna(df_rep.columns, "Estatus")
    if col_estatus is not None:
        estatus = df_rep[col_estatus].astype(str).str.strip().str.upper()
        df_rep = df_rep.loc[estatus.isin(["ACTIVO", "VIGENTE"])].copy()

    montos = a_numero(df_rep[col_monto])
    fechas = a_fecha(df_rep[col_fecha])
    validos = fechas.notna() & montos.notna() & np.isfinite(montos)
    df_rep = df_rep.loc[validos].copy()
    fechas = fechas.loc[validos]
    df_rep["Monto_Num"] = montos.loc[validos].round(2)
    col_relacion = (
        buscar_columna(df_rep.columns, "UUID_DR")
        or buscar_columna(df_rep.columns, "UUID DR")
        or buscar_columna(df_rep.columns, "Documento Relacionado")
    )
    factores = pd.Series(1.0, index=df_rep.index, dtype=float)
    if facturas is not None and col_relacion is not None and "Factor_SubTotal" in facturas.columns:
        uuid_facturas = (
            facturas["UUID"]
            .fillna("")
            .astype(str)
            .str.replace(r"\s+", "", regex=True)
            .str.upper()
        )
        factores_facturas = pd.Series(
            facturas["Factor_SubTotal"].astype(float).to_numpy(),
            index=uuid_facturas,
        )
        uuid_relacion = (
            df_rep[col_relacion]
            .fillna("")
            .astype(str)
            .str.replace(r"\s+", "", regex=True)
            .str.upper()
        )
        factores = uuid_relacion.map(factores_facturas).fillna(1.0)
    df_rep["Pago_SubTotal"] = (df_rep["Monto_Num"] * factores).round(2)
    df_rep["Año"] = fechas.dt.year
    df_rep["Mes"] = fechas.dt.to_period("M")
    return df_rep

def obtener_anios_analisis(df_emitidos=None, df_recibidos=None) -> list[int]:
    """Ventana móvil estándar de 5 años consecutivos: `list(range(anio_max - 4, anio_max + 1))`, donde `anio_max` es el
    año máximo de emisión de las facturas activas de Emitidos (Ingresos) y Recibidos (Egresos). Acepta las salidas de
    `leer_facturas` / `leer_facturas_egresos` (columna `Fecha`, ya filtradas a Activo/Vigente) o las bases crudas
    (`Fecha y Hora`, con `Estatus` si existe). Cualquiera de las dos puede ser None; sin facturas devuelve []."""
    maximos = []
    for df in (df_emitidos, df_recibidos):
        if df is None or len(df) == 0:
            continue
        if "Fecha" in df.columns:
            fechas = df["Fecha"]
        elif "Fecha y Hora" in df.columns:
            activas = df
            if "Estatus" in df.columns:
                activas = df[df["Estatus"].astype(str).str.strip().str.upper().isin(["ACTIVO", "VIGENTE"])]
            fechas = a_fecha(activas["Fecha y Hora"])
        else:
            continue
        if fechas.notna().any():
            maximos.append(int(fechas.dt.year.max()))
    if not maximos:
        return []
    anio_max = max(maximos)
    return list(range(anio_max - (ANIOS_VENTANA - 1), anio_max + 1))


def excluir_años_incompletos(df: pd.DataFrame, col_fecha: str, etiqueta: str,
                             anios: list[int] | tuple[int, ...] | None = None) -> tuple[pd.DataFrame, list[str]]:
    """Conserva SOLO los registros cuyo año en `col_fecha` pertenece a la ventana de análisis `anios` (`anios_5`) y
    descarta el resto: p. ej. un complemento pagado en dic-2020 o en ene-2026 no crea barras fuera de los 5 años.
    Sin `anios` usa los 5 años que terminan en el año máximo de `col_fecha` (uso directo); con `anios` vacío no filtra."""
    if anios is None:
        mx = df[col_fecha].dt.year.max() if len(df) else None
        anios = [] if mx is None or pd.isna(mx) else list(range(int(mx) - (ANIOS_VENTANA - 1), int(mx) + 1))
    if not len(anios):
        return df, []
    fuera = ~df[col_fecha].dt.year.isin([int(a) for a in anios])
    if not fuera.any():
        return df, []
    monto = next(c for c in ("Total", "Importe", "Cobro_Efectivo") if c in df.columns)
    return df[~fuera].reset_index(drop=True), [
        f"{etiqueta}: {int(fuera.sum())} filas (${df.loc[fuera, monto].sum():,.2f}) fuera de la ventana de análisis "
        f"{min(anios)}–{max(anios)} descartadas."]

def anios_5_archivos(
    f_emitidos,
    f_recibidos,
    facturas_emitidas: pd.DataFrame | None = None,
    facturas_emitidas_proporcionada: bool = False,
) -> tuple:
    """`anios_5` (ventana móvil de 5 años) a partir de los archivos subidos de facturas emitidas y recibidas (o None)."""
    return _anios_analisis_cache(None if f_emitidos is None else (f_emitidos.name, f_emitidos.getvalue()),
                                 None if f_recibidos is None else (f_recibidos.name, f_recibidos.getvalue()),
                                 CODIGO_VERSION, facturas_emitidas,
                                 facturas_emitidas_proporcionada)


def _preparar_nomina(df_nomina: pd.DataFrame) -> pd.DataFrame | None:
    """Nómina de egresos: comprobantes activos/vigentes; fecha de pago; monto = 'Total'.
    Devuelve Año, Mes (1-12), Periodo ('AAAA-MM') y Monto; el formato con Fecha de Certificación se reserva a Ingresos."""
    c_est = buscar_columna(df_nomina.columns, "Estatus")
    if buscar_columna(df_nomina.columns, "Fecha de Certificación") is not None:
        return None
    c_fecha = (buscar_columna(df_nomina.columns, "Fecha Pago")
               or buscar_columna(df_nomina.columns, "Fecha de Pago"))
    c_monto = buscar_columna(df_nomina.columns, "Total")
    if c_fecha is None or c_monto is None:
        return None
    d = df_nomina
    if c_est is not None:
        d = d[d[c_est].astype(str).str.strip().str.upper().isin(["ACTIVO", "VIGENTE"])]
    f = a_fecha(d[c_fecha])
    out = pd.DataFrame({"Año": f.dt.year, "Mes": f.dt.month, "Periodo": f.dt.strftime("%Y-%m"), "Monto": a_numero(d[c_monto]).fillna(0.0)}).dropna(subset=["Año"])
    return out.astype({"Año": int, "Mes": int})


def _hojas_crudas(nombre: str, contenido: ContenidoArchivo) -> list[pd.DataFrame]:
    """Tablas de un Excel, Parquet o CSV para inspeccionar bases económicas."""
    if nombre.lower().endswith((".parquet", ".pqt")):
        resultado = pd.read_parquet(_origen_archivo(contenido), engine="pyarrow")
        _liberar_memoria_arrow()
        return [resultado]
    try:
        if nombre.lower().endswith(".csv"):
            for codificacion in ("utf-8-sig", "latin-1"):
                try:
                    return [pd.read_csv(_origen_archivo(contenido), header=None, dtype=str, sep=None, engine="python",
                                        encoding=codificacion)]
                except UnicodeDecodeError:
                    continue
            return []
        try:
            hojas = _leer_excel_seguro(
                _origen_archivo(contenido), sheet_name=None, header=None
            )
            return list(hojas.values())
        except Exception:
            return pd.read_html(_origen_archivo(contenido), header=None)
    except Exception:
        return []


def _texto_col0(df: pd.DataFrame) -> pd.Series:
    return df.iloc[:, 0].fillna("").astype(str).str.strip()


def _leer_itaee(df: pd.DataFrame) -> dict | None:
    """ITAEE (tabulado del INEGI): ubica la fila de periodos con 'Anual' y, en el bloque «Índice de volumen físico», toma por cada fila (sector)
    las columnas anuales con el año de la fila de encabezado (sin sufijos R / P). Devuelve {sector: {año: índice}} | None si no es un ITAEE."""
    etiquetas = _texto_col0(df)
    ini = next((i for i in range(len(df)) if "ndice de volumen f" in etiquetas.iloc[i]), None)
    fila_per = next((i for i in range(len(df)) if (df.iloc[i].fillna("").astype(str).str.strip() == "Anual").any()), None)
    if ini is None or fila_per is None or fila_per < 1:
        return None
    anios = df.iloc[fila_per - 1].ffill()
    cols = {}
    for c in range(1, df.shape[1]):
        if str(df.iloc[fila_per, c]).strip() == "Anual":
            m = re.search(r"(\d{4})", str(anios.iloc[c]))
            if m:
                cols[c] = int(m.group(1))
    fin = next((i for i in range(ini + 1, len(df)) if etiquetas.iloc[i].lower().startswith("variaci")), len(df))
    salida = {}
    for r in range(ini + 1, fin):
        valores = {a: float(v) for c, a in cols.items() if pd.notna(v := pd.to_numeric(df.iloc[r, c], errors="coerce"))}
        if valores and etiquetas.iloc[r]:
            salida[etiquetas.iloc[r]] = valores
    return salida or None


def _leer_inpp(df: pd.DataFrame) -> dict | None:
    """INPP (consulta del INEGI): fila 'Fecha' con el código de cada serie, fila 'Título' con su nombre y filas 'Mes Año'. Si la información es
    'Inflación mensual' (variaciones %), cada serie se convierte en un índice compuesto (`cumprod` de 1 + var/100); si ya son índices se
    usan tal cual. Se promedia por año. Devuelve {nombre de la serie: {año: índice}} | None si no es un INPP."""
    primera = _texto_col0(df)
    fila_cod = next((i for i in range(len(df)) if primera.iloc[i] == "Fecha"), None)
    if fila_cod is None:
        return None
    cuerpo = df.iloc[fila_cod + 1:]
    fechas = cuerpo.iloc[:, 0].fillna("").astype(str).str.strip().str.extract(r"^([A-Za-zñÑ]{3})\w*\.?\s+(\d{4})$")
    valido = fechas[0].notna() & fechas[0].str.lower().isin(MES_ABREV)
    if int(valido.sum()) < 3:
        return None
    mes = fechas.loc[valido, 0].str.lower().map(MES_ABREV)
    anio = fechas.loc[valido, 1].astype(int)
    orden = (anio * 100 + mes).sort_values().index
    fila_tit = next((i for i in range(len(df)) if primera.iloc[i].lower().startswith("t") and "tulo" in primera.iloc[i].lower()), None)
    fila_tipo = next((i for i in range(len(df)) if primera.iloc[i].lower().startswith("tipo de informaci")), None)
    mensual = fila_tipo is not None and "mensual" in str(df.iloc[fila_tipo, 1]).lower()
    marca = "según actividad económica,"
    salida = {}
    for c in range(1, df.shape[1]):
        codigo = str(df.iloc[fila_cod, c]).strip()
        titulo = str(df.iloc[fila_tit, c]).strip() if fila_tit is not None else ""
        nombre = titulo.split(marca, 1)[1].strip() if marca in titulo else (titulo or codigo)
        nombre = nombre if nombre not in salida else f"{nombre} ({codigo})"
        valores = pd.to_numeric(cuerpo.loc[orden, c], errors="coerce")
        indice = (1 + valores / 100).cumprod() if mensual else valores
        promedio = indice.groupby(anio.loc[orden].to_numpy()).mean()
        serie = {int(a): float(v) for a, v in promedio.items() if pd.notna(v)}
        if serie:
            salida[nombre] = serie
    return salida or None


def _leer_inpc(df: pd.DataFrame) -> dict | None:
    """Lee el índice nacional del INPC desde una tabla mensual del INEGI y devuelve promedios por año."""
    if df.empty or df.shape[1] < 2:
        return None
    primera = _texto_col0(df)
    fila_fecha = next((i for i, valor in enumerate(primera) if valor.casefold() == "fecha"), None)
    if fila_fecha is None:
        return None

    filas = []
    for i in range(fila_fecha + 1, len(df)):
        periodo = str(df.iloc[i, 0]).strip().lower()
        coincidencia = re.match(r"^([a-zñ]{3,})[-\s/](\d{2}|\d{4})$", periodo)
        if coincidencia is None:
            continue
        mes_txt, anio_txt = coincidencia.groups()
        mes = MES_ABREV.get(mes_txt[:3])
        if mes is None:
            continue
        anio = int(anio_txt)
        if len(anio_txt) == 2:
            anio += 2000
        valor = pd.to_numeric(df.iloc[i, 1], errors="coerce")
        if pd.notna(valor):
            filas.append((anio, float(valor)))

    if not filas:
        return None
    promedios = pd.DataFrame(filas, columns=["Año", "INPC"]).groupby("Año")["INPC"].mean()
    return {"INPC Nacional": {int(anio): float(valor) for anio, valor in promedios.items()}}


def _anio_de_celda(v) -> int | None:
    """Año de una celda con fecha: número 1990–2100, 'aaaa', 'aaaa-mm-dd', 'dd/mm/aaaa', 'Mes aaaa' o fecha de Excel; None si no lo es."""
    if v is None or (isinstance(v, float) and pd.isna(v)):
        return None
    if isinstance(v, (pd.Timestamp,)) or hasattr(v, "year"):
        return int(v.year)
    if isinstance(v, (int, float)):
        return int(v) if float(v).is_integer() and 1990 <= int(v) <= 2100 else None
    s = str(v).strip()
    for patron in (r"^(\d{4})(?:\.0)?$", r"^(\d{4})[-/]\d{1,2}(?:[-/]\d{1,2})?", r"^\d{1,2}[/-]\d{1,2}[/-](\d{4})",
                   r"^[A-Za-zñÑ]{3}\w*\.?\s+(\d{4})$"):
        m = re.match(patron, s)
        if m and 1990 <= int(m.group(1)) <= 2100:
            return int(m.group(1))
    return None


def _leer_tabla_fecha_valor(df: pd.DataFrame) -> dict | None:
    """Serie económica genérica (p. ej. TIIE de Banxico): busca la columna de fechas y, en las demás columnas numéricas, promedia por año. Devuelve
    {nombre de la columna: {año: promedio}} | None si no hay una columna de fechas con valores numéricos. Es deliberadamente estricta para no
    confundir un reporte contable con una serie económica: tabla angosta (≤ 8 columnas) y valores tipo tasa (entre 0 y 100)."""
    if df.shape[1] > 8:
        return None
    for c_fecha in range(min(3, df.shape[1])):
        anios = df.iloc[:, c_fecha].map(_anio_de_celda)
        filas = anios.dropna().index
        if len(filas) < 2:
            continue
        r0 = filas[0]
        salida = {}
        for c in range(df.shape[1]):
            if c == c_fecha:
                continue
            vals = pd.to_numeric(df.iloc[filas, c].astype(str).str.replace("%", "", regex=False).str.replace(",", "", regex=False),
                                 errors="coerce")
            if vals.notna().mean() < 0.7 or not vals.dropna().between(0, 100).all():
                continue
            nombre = str(df.iloc[r0 - 1, c]).strip() if r0 >= 1 and pd.notna(df.iloc[r0 - 1, c]) else f"Serie {c + 1}"
            prom = vals.groupby(anios.loc[filas].astype(int).to_numpy()).mean()
            salida[nombre if nombre not in salida else f"{nombre} ({c + 1})"] = {int(a): float(v) for a, v in prom.items() if pd.notna(v)}
        if salida:
            return salida
    return None




def _cargar_bases_economicas(lado: str) -> dict:
    """Carga bases económicas subidas; en Ingresos consulta ITAEE e INPC vía API del INEGI con respaldo en `data/`."""
    if lado not in ("ingresos", "egresos"):
        raise ValueError(f"El lado debe ser 'ingresos' o 'egresos', no {lado!r}.")

    pertinentes = ("itaee", "inpc", "tiie") if lado == "ingresos" else ("inpp",)
    texto = "ITAEE, INPC y/o TIIE" if lado == "ingresos" else "INPP"
    

    series: dict = {}
    base_proyecto = Path(__file__).resolve().parent.parent

    def _procesar_entradas(entradas: list[tuple[str, bytes]]) -> None:
        for nombre, contenido in entradas:
            try:
                r = _procesar_archivo_economico(nombre, contenido, CODIGO_VERSION)
            except (pa.ArrowException, OSError, ValueError) as exc:
                st.error(f"No se pudo leer la base económica «{nombre}»: {exc}")
                continue
            if r["tipo"] is None:
                st.warning(
                    f"No se reconoció el formato de «{nombre}» (se esperan una base de ITAEE, INPP, INPC "
                    "o una serie fecha-valor como la TIIE)."
                )
            elif r["tipo"] not in pertinentes:
                st.info(
                    f"«{nombre}» es una base de {r['tipo'].upper()}: cárgala en el módulo "
                    f"{'de Egresos' if lado == 'ingresos' else 'de Ingresos'}.")
            else:
                series.setdefault(r["tipo"], {}).update(r["series"])


    if lado == "ingresos":
        from core.api_inegi import obtener_inpc_nacional, obtener_itaee_por_estado

        fuentes_api = []

        if "itaee" not in series:
            itaee_estados, aviso_itaee = obtener_itaee_por_estado()
            if itaee_estados:
                series["itaee_estados"] = itaee_estados
                fuentes_api.append("ITAEE")
            else:
                st.warning(f"{aviso_itaee} Se utilizará el archivo local predeterminado de ITAEE.")
                archivo_itaee = base_proyecto / RUTA_ITAEE_DEFAULT
                try:
                    _procesar_entradas([(archivo_itaee.name, archivo_itaee.read_bytes())])
                except OSError as exc:
                    st.error(f"No se pudo leer la base económica predeterminada {archivo_itaee}: {exc}")

        if "inpc" not in series:
            inpc_api, aviso_inpc = obtener_inpc_nacional()
            if inpc_api:
                series["inpc"] = inpc_api
                fuentes_api.append("INPC Nacional")
            else:
                st.info(
                    f"No se pudo consultar el INPC en línea ({aviso_inpc}). "
                    f"Los datos del INPC se toman del archivo CSV previamente cargado ({RUTA_INPC_DEFAULT}).")
                archivo_inpc = base_proyecto / RUTA_INPC_DEFAULT
                try:
                    _procesar_entradas([(archivo_inpc.name, archivo_inpc.read_bytes())])
                except OSError as exc:
                    st.error(f"No se pudo leer la base económica predeterminada {archivo_inpc}: {exc}")

        if fuentes_api:
            st.caption(
                f"{' e '.join(fuentes_api)} obtenidos desde la API del INEGI (BIE-BISE). ")
    else:
        if "inpp" not in series:
            from core.api_inegi import obtener_inpp_nacional

            inpp_api, aviso_inpp = obtener_inpp_nacional()
            if inpp_api:
                series["inpp"] = inpp_api
                st.caption(
                    "A considerar: INPP (cobertura nacional) obtenido en línea desde la API del INEGI (BIE-BISE). "
                    "Si cargas un archivo manual de INPP, sustituirá estos datos.")
            else:
                st.info(
                    f"No se pudo consultar el INPP en línea ({aviso_inpp}). "
                    f"Los datos del INPP se toman del archivo previamente cargado ({RUTA_INPP_DEFAULT}).")
                archivo_inpp = base_proyecto / RUTA_INPP_DEFAULT
                try:
                    _procesar_entradas([(archivo_inpp.name, archivo_inpp.read_bytes())])
                except OSError as exc:
                    st.error(f"No se pudo leer la base económica predeterminada {archivo_inpp}: {exc}")
        archivo_inpp = base_proyecto / RUTA_INPP_DEFAULT
        try:
            _procesar_entradas([(archivo_inpp.name, archivo_inpp.read_bytes())])
        except OSError as exc:
            st.error(f"No se pudo leer la base económica predeterminada {archivo_inpp}: {exc}")

    return series


# ============================================
# FUNCIONES CON @st.cache_data
# ============================================

@st.cache_data(show_spinner="Leyendo base...", max_entries=2, ttl=600)
def _procesar_archivo_economico(nombre: str, contenido: ContenidoArchivo, version: str) -> dict:
    """Clasifica por contenido un archivo económico como ITAEE, INPP, INPC o TIIE.
    Devuelve {'tipo': str | None, 'series': {nombre de la serie: {año: valor}}}."""
    for df in _hojas_crudas(nombre, contenido):
        for tipo, lector in (("itaee", _leer_itaee), ("inpp", _leer_inpp), ("inpc", _leer_inpc),
                             ("tiie", _leer_tabla_fecha_valor)):
            try:
                series = lector(df)
            except Exception:
                series = None
            if series:
                return {"tipo": tipo, "series": series}
    return {"tipo": None, "series": {}}

@st.cache_data(show_spinner="Procesando facturas…", max_entries=1, ttl=600)
def _facturas_cache_procesar(nombre: str, _contenido, version: str, huella_contenido: str):
    log_paso(f"Inicio de procesamiento de facturas emitidas: {nombre}")
    resultado = leer_facturas(nombre, _contenido)
    log_df(
        f"Cache de facturas | Archivo: {nombre} | ID: {huella_contenido[:12]}",
        resultado[0],
    )
    return resultado


def _facturas_cache(nombre: str, contenido, version: str):
    contenido_normalizado, huella = _normalizar_contenido_cache(nombre, contenido)
    return _facturas_cache_procesar(
        nombre, contenido_normalizado, version, huella
    )

@st.cache_data(show_spinner="Procesando facturación recibida…", max_entries=1, ttl=600)
def _facturas_egresos_cache_data(
    nombre: str, _contenido, version: str, huella_contenido: str
):
    log_paso(f"Inicio de procesamiento de facturación recibida: {nombre}")
    resultado = leer_facturas_egresos(nombre, _contenido)
    log_df(
        f"Cache de facturación recibida | Archivo: {nombre} "
        f"| ID: {huella_contenido[:12]}",
        resultado[0],
    )
    return resultado


def _facturas_egresos_cache(nombre: str, contenido, version: str):
    contenido_normalizado, huella = _normalizar_contenido_cache(nombre, contenido)
    return _facturas_egresos_cache_data(
        nombre, contenido_normalizado, version, huella
    )


@st.cache_data(show_spinner="Procesando complementos de pago…", max_entries=1, ttl=600)
def _complementos_cache_data(
    nombre: str, _contenido, version: str, huella_contenido: str
):
    return leer_complementos(nombre, _contenido)


def _complementos_cache(nombre: str, contenido, version: str):
    contenido_normalizado, huella = _normalizar_contenido_cache(nombre, contenido)
    resultado = _complementos_cache_data(
        nombre, contenido_normalizado, version, huella
    )
    log_df(f"Cache de complementos | ID: {huella[:12]}", resultado[0])
    return resultado


@st.cache_data(show_spinner=False, max_entries=5, ttl=600)
def _columnas_archivo_cache(
    nombre: str, _contenido, version: str, huella_contenido: str
) -> list[str]:
    if isinstance(_contenido, (list, tuple)):
        columnas = []
        for parte in _contenido:
            contenido_parte = (
                parte.getvalue() if hasattr(parte, "getvalue") else parte
            )
            nombre_parte = getattr(parte, "name", nombre)
            for columna in _leer_columnas_archivo(nombre_parte, contenido_parte):
                if columna not in columnas:
                    columnas.append(columna)
        return columnas
    return _leer_columnas_archivo(nombre, _contenido)


def _leer_columnas_archivo(nombre: str, contenido) -> list[str]:
    extension = Path(nombre).suffix.casefold()
    if extension in {".parquet", ".pqt"}:
        import pyarrow.parquet as pq

        return list(pq.read_schema(_origen_archivo(contenido)).names)
    if extension in {".xlsx", ".xls", ".xlsb", ".ods"}:
        return list(
            _leer_excel_seguro(_origen_archivo(contenido), nrows=0).columns
        )
    for codificacion in ("utf-8-sig", "latin-1"):
        try:
            return list(
                pd.read_csv(
                    _origen_archivo(contenido),
                    sep=None,
                    engine="python",
                    encoding=codificacion,
                    nrows=0,
                ).columns
            )
        except UnicodeDecodeError:
            continue
    raise ValueError(f"No se pudieron leer los encabezados de «{nombre}».")


def _columnas_archivo(nombre: str, contenido, version: str) -> list[str]:
    contenido_normalizado, huella = _normalizar_contenido_cache(nombre, contenido)
    return _columnas_archivo_cache(
        nombre, contenido_normalizado, version, huella
    )


@st.cache_data(show_spinner="Procesando bases CFDI...", max_entries=2, ttl=600)
def _cargar_base_cache_data(
    nombre: str,
    _contenido,
    version: str,
    huella_contenido: str,
    columnas_objetivo: tuple[str, ...] | None,
) -> pd.DataFrame:
    log_paso(
        f"Inicio de lectura y procesamiento de archivo: {nombre} "
        f"| ID: {huella_contenido[:12]}"
        + (
            f" | Columnas: {', '.join(columnas_objetivo)}"
            if columnas_objetivo is not None
            else ""
        )
    )
    resultado = leer_archivo(
        nombre,
        _contenido,
        columnas_objetivo=(
            set(columnas_objetivo) if columnas_objetivo is not None else None
        ),
    )
    log_df(
        f"Fin de lectura y procesamiento de archivo: {nombre} "
        f"| ID: {huella_contenido[:12]}",
        resultado,
    )
    return resultado


def _cargar_base_cache(
    nombre: str,
    contenido,
    version: str,
    columnas_objetivo: set[str] | None = None,
) -> pd.DataFrame:
    contenido_normalizado, huella = _normalizar_contenido_cache(nombre, contenido)
    columnas_cache = (
        tuple(sorted(columnas_objetivo))
        if columnas_objetivo is not None
        else None
    )
    return _cargar_base_cache_data(
        nombre, contenido_normalizado, version, huella, columnas_cache
    )


@st.cache_data(show_spinner=False, max_entries=2, ttl=600)
def _anios_analisis_cache_data(
    _fac_ing,
    _fac_egr,
    huella_archivos: str,
    version: str,
    _facturas_ing: pd.DataFrame | None,
    facturas_ing_proporcionada: bool,
) -> tuple:
    """`obtener_anios_analisis` sobre las facturas de Emitidos (Ingresos) y Recibidos (Egresos), en caché."""
    def leer(lector, archivo):
        if archivo is None:
            return None
        try:
            return lector(archivo[0], archivo[1], version)[0]
        except KeyError:
            return None
    facturas_emitidas = (
        _facturas_ing
        if facturas_ing_proporcionada
        else leer(_facturas_cache, _fac_ing)
    )
    return tuple(
        obtener_anios_analisis(
            facturas_emitidas,
            leer(_facturas_egresos_cache, _fac_egr),
        )
    )


def _anios_analisis_cache(
    fac_ing,
    fac_egr,
    version: str,
    facturas_ing: pd.DataFrame | None = None,
    facturas_ing_proporcionada: bool = False,
) -> tuple:
    archivos, huella_archivos = _preparar_archivos_cache(fac_ing, fac_egr)
    return _anios_analisis_cache_data(
        archivos[0],
        archivos[1],
        huella_archivos,
        version,
        facturas_ing,
        facturas_ing_proporcionada,
    )


setattr(_anios_analisis_cache, "clear", _anios_analisis_cache_data.clear)


@st.cache_data(show_spinner="Procesando bases CFDI...", max_entries=2, ttl=600)
def _anual_ppd_cache_data(
    lado: str,
    _fac: tuple,
    _rep: tuple,
    huella_archivos: str,
    anios: tuple,
    version: str,
    _facturas: pd.DataFrame | None,
    uuids_excluir_divisas: tuple[str, ...],
):
    """Sección 1: `anual_ppd_clientes` / `anual_ppd_proveedores` en caché -> (DataFrame | None, motivo | None)."""
    from core.finance_logic import anual_ppd_clientes, anual_ppd_proveedores

    try:
        if lado == "clientes":
            return anual_ppd_clientes(
                _ArchivoMem(*_fac),
                _ArchivoMem(*_rep),
                anios,
                facturas=_facturas,
                uuids_excluir_divisas=set(uuids_excluir_divisas),
            ), None
        return anual_ppd_proveedores(
            _ArchivoMem(*_fac),
            _ArchivoMem(*_rep),
            anios,
            facturas=_facturas,
            uuids_excluir_divisas=set(uuids_excluir_divisas),
        ), None
    except KeyError as e:
        return None, e.args[0]


def _anual_ppd_cache(
    lado: str,
    fac: tuple,
    rep: tuple,
    anios: tuple,
    version: str,
    facturas: pd.DataFrame | None = None,
    uuids_excluir_divisas: tuple[str, ...] = (),
):
    archivos, huella_archivos = _preparar_archivos_cache(fac, rep)
    return _anual_ppd_cache_data(
        lado,
        archivos[0],
        archivos[1],
        huella_archivos,
        anios,
        version,
        facturas,
        tuple(sorted(uuids_excluir_divisas)),
    )


setattr(_anual_ppd_cache, "clear", _anual_ppd_cache_data.clear)


@st.cache_data(show_spinner="Procesando bases CFDI...", max_entries=1, ttl=600)
def _balance_cache_data(
    _fac_ing: tuple,
    _pago_ing: tuple,
    _fac_egr: tuple,
    _pago_egr: tuple,
    _nomina: tuple,
    _productos: tuple | None,
    huella_archivos: str,
    anios: tuple,
    version: str,
    _facturas_ing: pd.DataFrame | None,
    uuids_ing_excluir_divisas: tuple[str, ...],
) -> dict:
    """Sección 2: carga de las 5 bases, complementos mensuales (`rep_mensual_*`) y `_balance_documental_mensual`, todo
    en caché (el cambio de radio/selector no recalcula nada)."""
    from core.finance_logic import (
        _balance_documental_mensual,
        _valor_mxn_facturas,
        excluir_cfdis_divisas,
        rep_mensual_clientes,
        rep_mensual_proveedores,
    )

    f_fi, f_pi, f_fe, f_pe = (_ArchivoMem(*a) for a in (_fac_ing, _pago_ing, _fac_egr, _pago_egr))
    log_paso("Dashboard Ejecutivo | Balance mensual | Inicio de lecturas reducidas")
    facturas_ing = _facturas_ing
    if facturas_ing is None:
        facturas_ing, _ = _facturas_cache(
            f_fi.name, f_fi.getvalue(), version
        )
    facturas_egr, _ = _facturas_egresos_cache(
        f_fe.name, f_fe.getvalue(), version
    )

    uuids_divisas: set[str] = set()
    estadisticas_divisas = None
    pagos_divisas_excluidos = 0
    relacion_pago_disponible = True
    if _productos is not None:
        nombre_productos, contenido_productos = _productos
        productos = leer_archivo(
            nombre_productos,
            contenido_productos,
            columnas_objetivo={
                "Clave", "Codigo SAT", "UUID CFDI Recibido",
                "RFC Emisor", "Fecha", "Importe",
            },
        )
        log_df(
            f"Dashboard Ejecutivo | Balance mensual | Productos de egresos: {nombre_productos}",
            productos,
        )
        _, uuids_divisas, estadisticas_divisas = excluir_cfdis_divisas(
            facturas_egr, productos
        )
        del productos
        _liberar_memoria_arrow()

    columnas_balance_facturas = {
        "Fecha y Hora", "Fecha", "Total MXN TC", "Total", "Subtotal MXN TC",
        "SubTotal", "Subtotal", "Estatus", "Tipo Documento", "Tipo de documento",
        "Tipo de Comprobante", "Metodo de Pago", "Método de Pago", "Moneda",
        "Tipo de Cambio",
        "UUID",
    }
    log_paso("Dashboard Ejecutivo | Balance mensual | Lectura mínima de facturas emitidas")
    df_fac_ing = leer_archivo(
        f_fi.name, f_fi.getvalue(),
        columnas_objetivo=columnas_balance_facturas,
    )
    log_df("Dashboard Ejecutivo | Balance mensual | Facturas emitidas mínimas", df_fac_ing)
    if uuids_ing_excluir_divisas:
        columna_uuid = buscar_columna(df_fac_ing.columns, "UUID")
        if columna_uuid is None:
            raise KeyError("La Facturación Emitida no incluye la columna 'UUID'.")
        uuid_facturas = (
            df_fac_ing[columna_uuid].fillna("").astype(str).str.strip().str.upper()
        )
        df_fac_ing = df_fac_ing.loc[~uuid_facturas.isin(uuids_ing_excluir_divisas)]
    pue_ing = _valor_mxn_facturas(df_fac_ing, "PUE")
    log_df(
        "Dashboard Ejecutivo | Balance mensual | PUE ingresos agregado",
        pue_ing[0].to_frame("Total") if pue_ing[0] is not None else pd.DataFrame(),
    )
    del df_fac_ing
    _liberar_memoria_arrow()

    log_paso("Dashboard Ejecutivo | Balance mensual | Lectura mínima de facturas recibidas")
    df_fac_egr = leer_archivo(
        f_fe.name, f_fe.getvalue(),
        columnas_objetivo=columnas_balance_facturas | {"UUID"},
    )
    if uuids_divisas:
        columna_uuid = buscar_columna(df_fac_egr.columns, "UUID")
        if columna_uuid is None:
            raise KeyError("La Facturación Recibida no incluye la columna 'UUID'.")
        uuid_facturas = (
            df_fac_egr[columna_uuid].fillna("").astype(str).str.strip().str.upper()
        )
        df_fac_egr = df_fac_egr.loc[~uuid_facturas.isin(uuids_divisas)]
    log_df("Dashboard Ejecutivo | Balance mensual | Facturas recibidas mínimas", df_fac_egr)
    pue_egr = _valor_mxn_facturas(df_fac_egr, "PUE")
    log_df(
        "Dashboard Ejecutivo | Balance mensual | PUE egresos agregado",
        pue_egr[0].to_frame("Total") if pue_egr[0] is not None else pd.DataFrame(),
    )
    del df_fac_egr
    _liberar_memoria_arrow()

    log_paso("Dashboard Ejecutivo | Balance mensual | Inicio de complementos de clientes")
    rep_ing = rep_mensual_clientes(
        f_fi,
        f_pi,
        anios,
        facturas=facturas_ing,
        uuids_excluir_divisas=set(uuids_ing_excluir_divisas),
    )
    log_paso("Dashboard Ejecutivo | Balance mensual | Fin de complementos de clientes")

    columnas_pago_egr = {
        "Monto MXN", "Fecha Pago", "Fecha de Pago", "Estatus",
        "Documento Relacionado", "UUID DR", "UUID_DR", "Saldo Inicial", "Saldo Final",
    }
    log_paso("Dashboard Ejecutivo | Balance mensual | Lectura mínima de pagos de proveedores")
    df_pago_egr = leer_archivo(
        f_pe.name, f_pe.getvalue(), columnas_objetivo=columnas_pago_egr
    )
    if uuids_divisas:
        columna_relacion = (
            buscar_columna(df_pago_egr.columns, "UUID_DR")
            or buscar_columna(df_pago_egr.columns, "UUID DR")
            or buscar_columna(df_pago_egr.columns, "Documento Relacionado")
        )
        if columna_relacion is None:
            relacion_pago_disponible = False
            raise KeyError(
                "La Base de PAGO de egresos no incluye UUID DR ni Documento Relacionado "
                "para excluir complementos vinculados con CFDI de divisas."
            )
        else:
            uuid_relacionados = (
                df_pago_egr[columna_relacion]
                .fillna("")
                .astype(str)
                .str.strip()
                .str.upper()
            )
            excluir_pagos = uuid_relacionados.isin(uuids_divisas)
            pagos_divisas_excluidos = int(excluir_pagos.sum())
            df_pago_egr = df_pago_egr.loc[~excluir_pagos]
    log_df("Dashboard Ejecutivo | Balance mensual | Pagos de proveedores mínimos", df_pago_egr)
    log_paso("Dashboard Ejecutivo | Balance mensual | Inicio de complementos de proveedores")
    rep_egr = rep_mensual_proveedores(
        f_fe,
        f_pe,
        anios,
        uuids_excluir_divisas=uuids_divisas,
        facturas=facturas_egr,
        pagos=df_pago_egr,
    )
    log_paso("Dashboard Ejecutivo | Balance mensual | Fin de complementos de proveedores")

    df_pago_ing = None
    if rep_ing[0] is None:
        df_pago_ing = leer_archivo(
            f_pi.name,
            f_pi.getvalue(),
            columnas_objetivo={
                "Fecha de Pago", "Fecha Pago", "Estatus", "Monto MXN",
                "Saldo Inicial", "Saldo Final",
                "UUID DR", "UUID_DR", "Documento Relacionado",
            },
        )
        if uuids_ing_excluir_divisas:
            columna_relacion = (
                buscar_columna(df_pago_ing.columns, "UUID_DR")
                or buscar_columna(df_pago_ing.columns, "UUID DR")
                or buscar_columna(df_pago_ing.columns, "Documento Relacionado")
            )
            if columna_relacion is None:
                raise KeyError(
                    "La Base de PAGO de ingresos no incluye UUID DR ni Documento "
                    "Relacionado para excluir complementos vinculados con CFDI de divisas."
                )
            relacionados = (
                df_pago_ing[columna_relacion].fillna("").astype(str)
                .str.strip().str.upper()
            )
            df_pago_ing = df_pago_ing.loc[
                ~relacionados.isin(uuids_ing_excluir_divisas)
            ]
        log_df(
            "Dashboard Ejecutivo | Balance mensual | Pagos de clientes mínimos para respaldo",
            df_pago_ing,
        )

    df_nomina = leer_archivo(
        _nomina[0],
        _nomina[1],
        columnas_objetivo={"Fecha de Pago", "Fecha Pago", "Total", "Estatus"},
    )
    log_df("Dashboard Ejecutivo | Balance mensual | Nómina mínima", df_nomina)
    balance = _balance_documental_mensual(
        None,
        df_pago_ing,
        None,
        df_pago_egr,
        df_nomina,
        rep_ing=rep_ing,
        rep_egr=rep_egr,
        anios=anios,
        pue_precalculados=(pue_ing, pue_egr),
    )
    if estadisticas_divisas is not None:
        balance["divisas"] = {
            **estadisticas_divisas,
            "uuids_divisas": uuids_divisas,
            "complementos_excluidos": pagos_divisas_excluidos,
            "relacion_pago_disponible": relacion_pago_disponible,
        }
    if balance["mensual"] is not None:
        log_df("Dashboard Ejecutivo | Balance mensual | Resultado", balance["mensual"])
    del df_pago_egr, df_nomina, facturas_egr
    if df_pago_ing is not None:
        del df_pago_ing
    gc.collect()
    _liberar_memoria_arrow()
    return balance


def _balance_cache(
    fac_ing: tuple,
    pago_ing: tuple,
    fac_egr: tuple,
    pago_egr: tuple,
    nomina: tuple,
    productos: tuple | None,
    productos_cache_key: tuple | None,
    anios: tuple,
    version: str,
    facturas_ing: pd.DataFrame | None = None,
    uuids_ing_excluir_divisas: tuple[str, ...] = (),
) -> dict:
    archivos, huella_archivos = _preparar_archivos_cache(
        fac_ing, pago_ing, fac_egr, pago_egr, nomina, productos
    )
    if productos_cache_key is not None and productos_cache_key is not productos:
        _, huella_key = _preparar_archivos_cache(productos_cache_key)
        huella_archivos = hashlib.sha256(
            (huella_archivos + huella_key).encode("ascii")
        ).hexdigest()
    return _balance_cache_data(
        *archivos,
        huella_archivos,
        anios,
        version,
        facturas_ing,
        tuple(sorted(uuids_ing_excluir_divisas)),
    )


@st.cache_data(show_spinner="Procesando bases CFDI...", max_entries=4, ttl=600)
def _tiempos_cache_data(
    lado: str,
    _fac: tuple,
    _pagos: tuple,
    huella_archivos: str,
    anios: tuple,
    freq: str,
    version: str,
) -> pd.DataFrame:
    """Sección 4: `_tiempos_por_periodo` en caché (Egresos con los nombres canónicos de columna, como antes), por Año (`freq='Y'`) o
    por Año-Mes (`freq='M'`), limitado a los años de la ventana `anios` y con la línea de tiempo CONTINUA (del primer al último
    periodo con datos; los intermedios sin aplicaciones quedan con NaN, nunca con 0)."""
    from core.finance_logic import (
        _tiempos_por_periodo,
        _tiempos_por_periodo_parquet,
    )

    rutas_facturas = parquet_paths(
        _partes_archivo_clase_sat(_fac[0], _fac[1])
    )
    rutas_pagos = parquet_paths(
        _partes_archivo_clase_sat(_pagos[0], _pagos[1])
    )
    res = (
        _tiempos_por_periodo_parquet(rutas_facturas, rutas_pagos, freq)
        if rutas_facturas is not None and rutas_pagos is not None
        else None
    )
    if res is None:
        log_paso("Dashboard Ejecutivo | Tiempos de pago | Motor Pandas")
        df_fac, df_pagos = cargar_base(_ArchivoMem(*_fac)), cargar_base(_ArchivoMem(*_pagos))
        if lado == "proveedores":
            df_fac = df_fac.rename(columns={"Fecha": "Fecha y Hora"})
            df_pagos = df_pagos.rename(columns={"Documento Relacionado": "UUID DR"})
        res = _tiempos_por_periodo(df_fac, df_pagos, freq)
    else:
        log_paso("Dashboard Ejecutivo | Tiempos de pago | Motor DuckDB")
    filtrado = res.loc[np.array([int(m[:4]) in {int(a) for a in anios} for m in res.index], dtype=bool)]   # solo los 5 años de la ventana
    if not filtrado.empty:
        continuo = pd.period_range(filtrado.index.min(), filtrado.index.max(), freq=freq).astype(str)
        filtrado = filtrado.reindex(pd.Index(continuo, name="Periodo"))
    filtrado.attrs.update(res.attrs)
    return filtrado


def _tiempos_cache(
    lado: str, fac: tuple, pagos: tuple, anios: tuple, freq: str, version: str
) -> pd.DataFrame:
    archivos, huella_archivos = _preparar_archivos_cache(fac, pagos)
    return _tiempos_cache_data(
        lado, archivos[0], archivos[1], huella_archivos, anios, freq, version
    )


@st.cache_data(show_spinner="Procesando bases CFDI...", max_entries=1, ttl=600)
def _concentracion_cache_data(
    _fac: tuple,
    huella_archivo: str,
    anios: tuple,
    version: str,
    _facturas: pd.DataFrame | None,
) -> dict:
    """Sección 5: importes por cliente (RFC Receptor) de la Facturación Emitida Total, en caché. Devuelve un dict con
    `motivo` (str | None), `sin_cliente` (bool) y, si hay datos, `agrupa_por_rfc`, `por_cliente` (Serie descendente),
    `total_general`, `fact_emitida_total` y `nombre_por_id`."""
    try:
        if _facturas is None:
            facturas, _ = _facturas_cache(_fac[0], _fac[1], version)
        else:
            facturas = _facturas
        facturas, _ = excluir_años_incompletos(facturas, "Fecha", "Facturas", anios)
    except KeyError as e:
        return {"motivo": e.args[0], "sin_cliente": False}
    base_conc = facturas[~facturas["Es_NCR"]]
    agrupa_por_rfc = "RFC_Receptor" in base_conc.columns
    if not agrupa_por_rfc and "Nombre_Receptor" not in base_conc.columns:
        return {"motivo": None, "sin_cliente": True}
    # Normaliza el identificador (strip + mayúsculas en el RFC) ANTES de agrupar: un mismo cliente capturado con
    # variantes de espacios/mayúsculas no debe fragmentarse (se diluiría en "Otros"). Un receptor sin RFC se agrupa
    # como "Sin RFC" para que la suma por cliente coincida SIEMPRE con la Facturación Emitida Total.
    crudo = base_conc["RFC_Receptor" if agrupa_por_rfc else "Nombre_Receptor"].fillna("").astype(str).str.strip()
    id_cliente = crudo.str.upper() if agrupa_por_rfc else crudo
    id_cliente = id_cliente.where(~id_cliente.isin(["", "NAN"]), "Sin RFC" if agrupa_por_rfc else "Sin nombre")
    por_cliente = base_conc.groupby(id_cliente)["Total"].sum().sort_values(ascending=False).rename_axis("Cliente")
    # Razón Social de cada RFC (solo para mostrarla; el agrupamiento siempre usa el RFC).
    if agrupa_por_rfc and "Nombre_Receptor" in base_conc.columns:
        nombre_por_id = (pd.DataFrame({"id": id_cliente, "nombre": base_conc["Nombre_Receptor"]})
                         .dropna().query("nombre != ''").groupby("id")["nombre"].first().to_dict())
    else:
        nombre_por_id = {}
    return {"motivo": None, "sin_cliente": False, "agrupa_por_rfc": agrupa_por_rfc, "por_cliente": por_cliente,
            "total_general": float(por_cliente.sum()),
            # = tarjeta "Facturación Emitida Total" de Ingresos
            "fact_emitida_total": float(base_conc["Total"].sum()),
            "nombre_por_id": nombre_por_id}


def _concentracion_cache(
    fac: tuple,
    anios: tuple,
    version: str,
    facturas: pd.DataFrame | None = None,
) -> dict:
    archivos, huella_archivo = _preparar_archivos_cache(fac)
    return _concentracion_cache_data(
        archivos[0], huella_archivo, anios, version, facturas
    )


setattr(_concentracion_cache, "clear", _concentracion_cache_data.clear)


@st.cache_data(show_spinner="Procesando bases CFDI...", max_entries=2, ttl=600)
def _resumen_sf_cache_data(
    _fac: tuple,
    huella_archivo: str,
    anios: tuple,
    version: str,
    _facturas: pd.DataFrame | None,
) -> dict:
    """Sección 6: base de facturación emitida y años analizables, en caché. `motivo` (str | None; no se pudo leer la
    base), `vacia`, `anios` (descendente) y `defecto` (último año con periodo anterior comparable)."""
    from core.finance_logic import _base_facturacion_emitida, _clientes_sin_facturacion

    base, motivo = _base_facturacion_emitida(
        _ArchivoMem(*_fac), anios, facturas=_facturas
    )
    if base is None:
        return {"motivo": motivo, "vacia": False, "anios": [], "defecto": None}
    if base.empty:
        return {"motivo": None, "vacia": True, "anios": [], "defecto": None}
    anios = sorted({int(a) for a in base["Fecha"].dt.year}, reverse=True)
    defecto = next((a for a in anios if _clientes_sin_facturacion(base, a)["disponible"]), anios[0])
    return {"motivo": None, "vacia": False, "anios": anios, "defecto": defecto}


def _resumen_sf_cache(
    fac: tuple,
    anios: tuple,
    version: str,
    facturas: pd.DataFrame | None = None,
) -> dict:
    archivos, huella_archivo = _preparar_archivos_cache(fac)
    return _resumen_sf_cache_data(
        archivos[0], huella_archivo, anios, version, facturas
    )


setattr(_resumen_sf_cache, "clear", _resumen_sf_cache_data.clear)


@st.cache_data(show_spinner="Procesando bases CFDI...", max_entries=2, ttl=600)
def _res_sf_cache_data(
    _fac: tuple,
    huella_archivo: str,
    anio: int,
    anios: tuple,
    version: str,
    _facturas: pd.DataFrame | None,
) -> dict:
    """Sección 6: `_clientes_sin_facturacion` del año elegido, en caché."""
    from core.finance_logic import _base_facturacion_emitida, _clientes_sin_facturacion

    base, _ = _base_facturacion_emitida(
        _ArchivoMem(*_fac), anios, facturas=_facturas
    )
    return _clientes_sin_facturacion(base, anio)


def _res_sf_cache(
    fac: tuple,
    anio: int,
    anios: tuple,
    version: str,
    facturas: pd.DataFrame | None = None,
) -> dict:
    archivos, huella_archivo = _preparar_archivos_cache(fac)
    return _res_sf_cache_data(
        archivos[0], huella_archivo, anio, anios, version, facturas
    )


setattr(_res_sf_cache, "clear", _res_sf_cache_data.clear)


@st.cache_data(show_spinner="Procesando bases CFDI...", max_entries=1, ttl=600)
def _trazabilidad_cache_data(
    _fac_ing: tuple,
    _pago_ing: tuple,
    huella_archivos: str,
    anios: tuple,
    version: str,
) -> dict:
    """Insumos de facturación a crédito, complementos y notas de crédito de CLIENTES para el Índice (ventana `anios`): facturación anual (PUE + PPD, sin NCR);
    PPD con su importe aplicado por REP hasta la fecha de corte (= último REP de la ventana; pagos parciales sumados y con tope en el total de cada factura) solo para facturas
    emitidas con más de `DIAS_GRACIA_PPD` días de antigüedad; PPD sin ningún REP; REP cuyo UUID relacionado no está en la base de facturas; facturas PUE con REP asociado;
    y notas de crédito (total y emitidas con método PPD)."""
    try:
        fi_all, _ = _facturas_cache(_fac_ing[0], _fac_ing[1], version)
        rep_all, _ = _complementos_cache(_pago_ing[0], _pago_ing[1], version)
    except KeyError as e:
        return {"motivo": e.args[0]}
    norm = lambda s: s.fillna("").astype(str).str.strip().str.upper()
    anios = [int(a) for a in anios]
    uuids_fac = set(norm(fi_all["UUID"]))
    fi, _ = excluir_años_incompletos(fi_all, "Fecha", "Facturas", anios)
    rep, _ = excluir_años_incompletos(rep_all, "Fecha_Cobro", "Complementos de pago", anios)
    fi = fi.assign(U=norm(fi["UUID"]))
    rep = rep.assign(U=norm(rep["UUID_DR"]))
    ventas = fi[~fi["Es_NCR"] & fi["Metodo_Pago"].isin(["PUE", "PPD"])]
    fact_anual = ventas.groupby(ventas["Fecha"].dt.year)["Total"].sum().reindex(anios, fill_value=0.0)
    ppd = ventas[ventas["Metodo_Pago"] == "PPD"]
    corte = rep["Fecha_Cobro"].max() if len(rep) else pd.NaT
    elegibles = ppd.iloc[0:0] if pd.isna(corte) else ppd[ppd["Fecha"] <= corte - pd.Timedelta(days=DIAS_GRACIA_PPD)]
    aplicado_uuid = rep.groupby("U")["Cobro_Efectivo"].sum()
    aplicado = np.minimum(np.maximum(elegibles["U"].map(aplicado_uuid).fillna(0.0), 0.0), elegibles["Total"]) if len(elegibles) else pd.Series(dtype=float)
    sin_rep = elegibles[~elegibles["U"].isin(set(rep["U"]))]
    rep_sin_fac = rep[(rep["U"] == "") | ~rep["U"].isin(uuids_fac)]
    pue = ventas[ventas["Metodo_Pago"] == "PUE"]
    ncr = fi[fi["Es_NCR"]]
    ncr_m = ncr["Total"].abs()
    return {"motivo": None, "corte": None if pd.isna(corte) else corte, "facturacion_anual": {int(a): float(v) for a, v in fact_anual.items()},
            "ppd_total": int(len(ppd)), "ppd_n_elegibles": int(len(elegibles)), "ppd_monto_elegible": float(elegibles["Total"].sum()),
            "ppd_aplicado": float(aplicado.sum()), "ppd_n_sin_rep": int(len(sin_rep)), "ppd_monto_sin_rep": float(sin_rep["Total"].sum()),
            "rep_n": int(len(rep)), "rep_n_sin_factura": int(len(rep_sin_fac)), "rep_monto_sin_factura": float(rep_sin_fac["Cobro_Efectivo"].sum()),
            "pue_con_rep": int(pue["U"].isin(set(rep["U"])).sum()),
            "ncr_n": int(len(ncr)), "ncr_n_ppd": int((ncr["Metodo_Pago"] == "PPD").sum()), "ncr_monto": float(ncr_m.sum()),
            "ncr_monto_ppd": float(ncr_m[ncr["Metodo_Pago"] == "PPD"].sum()), "ventas_total": float(ventas["Total"].sum())}


def _trazabilidad_cache(
    fac_ing: tuple, pago_ing: tuple, anios: tuple, version: str
) -> dict:
    archivos, huella_archivos = _preparar_archivos_cache(fac_ing, pago_ing)
    return _trazabilidad_cache_data(
        archivos[0], archivos[1], huella_archivos, anios, version
    )


@st.cache_data(show_spinner=False, max_entries=2, ttl=600)
def _facturacion_anual_cache_data(
    _fac: tuple, lado: str, huella_archivo: str, anios: tuple, version: str
) -> dict:
    """Facturación Total (Tipo Factura, PUE + PPD, columna Total, sin NCR) por año de emisión sobre `anios`: {año: MXN} | {'motivo': str}."""
    lector, etiqueta = (_facturas_cache, "Facturas") if lado == "ingresos" else (_facturas_egresos_cache, "Facturación recibida")
    try:
        f, _ = lector(_fac[0], _fac[1], version)
        f, _ = excluir_años_incompletos(f, "Fecha", etiqueta, anios)
    except KeyError as e:
        return {"motivo": e.args[0]}
    f = f[~f["Es_NCR"]]
    por_anio = f.groupby(f["Fecha"].dt.year)["Total"].sum().reindex([int(a) for a in anios], fill_value=0.0)
    return {int(a): float(v) for a, v in por_anio.items()}


def _facturacion_anual_cache(
    fac: tuple, lado: str, anios: tuple, version: str
) -> dict:
    archivos, huella_archivo = _preparar_archivos_cache(fac)
    return _facturacion_anual_cache_data(
        archivos[0], lado, huella_archivo, anios, version
    )


@st.cache_data(show_spinner="Procesando base de productos...", max_entries=1, ttl=600)
def _operaciones_divisas_cache_data(
    nombre: str, _contenido, version: str, huella_contenido: str
) -> pd.DataFrame:
    """Devuelve conceptos con claves SAT configuradas y USD/EUR normalizados; marca duplicados solo con orden explícita y filas idénticas."""
    df = leer_archivo(nombre, _contenido)
    if isinstance(df, pd.DataFrame) and df.empty and not len(df.columns):
        return pd.DataFrame(columns=COLUMNAS_OPERACIONES_DIVISAS)

    requeridas = {
        "Clave": [],
        "Descripcion": ["Descripción"],
        "Fecha": ["Fecha y Hora", "Fecha de emisión", "Fecha de Emision"],
        "RFC Emisor": [],
        "Razon Social Emisor": ["Razón Social Emisor", "Nombre Emisor", "Nombre del Emisor"],
        "Cantidad": [],
        "Valor Unitario": ["Precio Unitario"],
        "Importe": ["Monto", "Importe MXN"],
    }
    opcionales = {
        "Orden": ["Número de orden", "No. de orden", "No Orden", "Num Orden", "Orden de compra"],
        "Unidad": ["Unidad de medida"],
        "Clave Unidad": [],
        "Moneda": ["Divisa"],
    }
    df = resolver_columnas(df, requeridas, opcionales)
    clave = df["Clave"].fillna("").astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    df = df.loc[clave.isin(CLAVES_DIVISAS_EXCLUIR)].copy()
    if df.empty:
        return pd.DataFrame(columns=COLUMNAS_OPERACIONES_DIVISAS)

    descripcion = df["Descripcion"].fillna("").astype(str)
    texto_divisa = descripcion.copy()
    for columna in ("Unidad", "Clave Unidad", "Moneda"):
        if columna in df.columns:
            texto_divisa = texto_divisa.str.cat(df[columna].fillna("").astype(str), sep=" ")
    desc_norm = texto_divisa.map(_norm)
    divisa = pd.Series(pd.NA, index=df.index, dtype="string")
    es_usd = desc_norm.str.contains(
        r"\b(?:usd|dls?|dlls?|dollars?|(?:us\s*)?dolares?|(?:us\s*)?dolar(?:es)?|us\s*dollar)\b",
        regex=True, na=False,
    )
    es_eur = desc_norm.str.contains(r"\b(?:eur|euros?)\b", regex=True, na=False)
    divisa.loc[es_usd & ~es_eur] = "USD"
    divisa.loc[es_eur & ~es_usd] = "EUR"

    patron_fecha = r"(?:operaci[oó]n|liquidaci[oó]n|fecha)\D{0,30}(\d{4}[-/]\d{1,2}[-/]\d{1,2}|\d{1,2}[-/]\d{1,2}[-/]\d{4})"
    fecha_texto = descripcion.str.extract(patron_fecha, flags=re.IGNORECASE)[0]
    fecha_operacion = a_fecha(fecha_texto)
    fecha_cfdi = a_fecha(df["Fecha"])
    fecha_operacion = fecha_operacion.fillna(fecha_cfdi)

    cantidad = a_numero(df["Cantidad"])
    tc_facturado = a_numero(df["Valor Unitario"])
    importe_mxn = a_numero(df["Importe"])
    orden = df.get("Orden", pd.Series("", index=df.index)).fillna("").astype(str).str.strip()
    rfc = df["RFC Emisor"].fillna("").astype(str).str.strip().str.upper()
    institucion = df["Razon Social Emisor"].fillna("").astype(str).str.strip()
    institucion = institucion.mask(institucion.eq(""), rfc)

    salida = pd.DataFrame({
        "Clave": clave.loc[df.index],
        "Descripcion": descripcion,
        "Divisa": divisa,
        "Fecha_Operacion": fecha_operacion,
        "Fecha_CFDI": fecha_cfdi,
        "Cantidad": cantidad,
        "Monto_Divisa": cantidad,
        "TC_Facturado": tc_facturado,
        "Importe_MXN": importe_mxn,
        "RFC_Emisor": rfc,
        "Institucion": institucion,
        "Num_Orden": orden,
        "Orden_Duplicada": False,
        "Desfase_Alerta": False,
    }, index=df.index)
    valida = (
        salida["Divisa"].notna()
        & salida["Fecha_Operacion"].notna()
        & salida["Cantidad"].gt(0)
        & salida["TC_Facturado"].gt(0)
        & salida["Importe_MXN"].gt(0)
        & salida["RFC_Emisor"].ne("")
    )
    salida = salida.loc[valida].copy()

    # Marcar únicamente filas idénticas que comparten un identificador explícito de orden.
    tiene_orden = salida["Num_Orden"].ne("")
    clave_orden = ["RFC_Emisor", "Divisa", "Num_Orden", "Fecha_Operacion", "Cantidad", "TC_Facturado", "Importe_MXN"]
    repetida = salida.loc[tiene_orden].duplicated(clave_orden, keep=False)
    salida.loc[repetida.index[repetida], "Orden_Duplicada"] = True
    desfase = (salida["Fecha_CFDI"] - salida["Fecha_Operacion"]).dt.days
    salida["Desfase_Alerta"] = desfase.gt(DIAS_DESFASE_ALERTA).fillna(False)
    return salida.reset_index(drop=True)


def _operaciones_divisas_cache(nombre: str, contenido, version: str) -> pd.DataFrame:
    contenido_normalizado, huella = _normalizar_contenido_cache(nombre, contenido)
    return _operaciones_divisas_cache_data(
        nombre, contenido_normalizado, version, huella
    )


def validar_congruencia_fiscal(tipos_archivo: dict, regimen_seleccionado: str) -> list[str]:
    """
    QUÉ HACE: Analiza una muestra utilizable de cada categoría cargada, extrae el RFC de la empresa
    y compara su longitud con el régimen seleccionado. También busca señales de mala clasificación (ej. Nómina en Egresos).
    
    POR QUÉ SE IMPLEMENTA: Para evitar que el usuario procese por error archivos de una Persona Moral 
    en el módulo de Persona Física (o viceversa), lo cual corrompería las métricas financieras sin lanzar un error técnico.
    Es una advertencia "no destructiva": avisa, pero no bloquea.
    """
    import re
    import gc
    
    advertencias = []
    archivos_verificados = 0
    errores_lectura = []
    
    # MAPEO ESTRATÉGICO: 
    # En facturas emitidas, la empresa es el "Emisor". En recibidas, la empresa es el "Receptor".
    reglas_busqueda = {
        "ingresos_facturas": "rfcemisor",
        "egresos_facturas": "rfcreceptor",
        "nomina": "rfcemisor"
    }
    
    for tipo, archivos in tipos_archivo.items():
        if not archivos or tipo not in reglas_busqueda:
            continue
        col_objetivo = reglas_busqueda[tipo]
        for archivo in archivos:
            nombre_archivo = archivo.name if hasattr(archivo, "name") else "muestra"
            try:
                contenido = (
                    archivo.descargar()
                    if hasattr(archivo, "descargar")
                    else archivo.getvalue()
                    if hasattr(archivo, "getvalue")
                    else archivo
                )
                columnas_lectura = {
                    "RFC Emisor" if col_objetivo == "rfcemisor" else "RFC Receptor"
                }
                if tipo == "egresos_facturas":
                    columnas_lectura.add("Fecha de Certificación")
                log_paso(
                    f"Validación fiscal | Inicio de lectura selectiva: {nombre_archivo}"
                )
                df = leer_archivo(
                    nombre_archivo,
                    contenido,
                    columnas_objetivo=columnas_lectura,
                )
                log_df(f"Validación fiscal | Columnas de identidad: {nombre_archivo}", df)
                log_paso(
                    f"Validación fiscal | Fin de lectura selectiva: {nombre_archivo}"
                )
            except (ImportError, OSError, ValueError, TypeError, KeyError, pd.errors.ParserError) as error:
                errores_lectura.append(
                    f"**{nombre_archivo}**: No se pudo leer para verificar el régimen ({error})."
                )
                continue

            cols_norm = {
                re.sub(r"[^a-z0-9]", "", _norm(str(col))): col
                for col in df.columns
            }
            if tipo == "egresos_facturas" and "fechadecertificacion" in cols_norm:
                advertencias.append(
                    f"**{nombre_archivo}**: Se clasificó en Egresos, pero contiene formato de Nómina."
                )

            col_real = cols_norm.get(col_objetivo)
            if col_real is None:
                del df
                gc.collect()
                continue

            rfcs = df[col_real].dropna().astype(str).str.strip()
            rfc_empresa = next((rfc for rfc in rfcs.unique() if len(rfc) in (12, 13)), None)
            del df
            gc.collect()
            if rfc_empresa is None:
                continue

            archivos_verificados += 1
            regimen_detectado = "Persona Moral" if len(rfc_empresa) == 12 else "Persona Física"
            if regimen_detectado != regimen_seleccionado:
                advertencias.append(
                    f"**{nombre_archivo}**: El RFC ({rfc_empresa}) indica que es de **{regimen_detectado}**, "
                    f"pero elegiste **{regimen_seleccionado}**."
                )
            break

    # Si no fue posible leer archivos ni localizar un RFC en las columnas esperadas, se explica por qué.
    if archivos_verificados == 0:
        advertencias.extend(errores_lectura)
        advertencias.append("Los datos no bastan para verificar automáticamente el régimen.")
        
    return advertencias


def parsear_actividades_csf(texto: str) -> list[dict]:
    """Tabla «Actividades Económicas» (Orden · Actividad Económica · Porcentaje · Fecha Inicio · Fecha Fin) del texto de una Constancia de Situación Fiscal -> lista de
    {'Actividad Económica', 'Porcentaje (%)', 'Fecha de inicio'}. Une los renglones partidos de un nombre largo y omite el encabezado y los «Página [n] de [m]». [] si no hay tabla."""
    m = re.search(r"Actividades\s+Econ[oó]micas\s*:?", texto, flags=re.I)
    if not m:
        return []
    cuerpo = texto[m.end():]
    fin = re.search(r"\n\s*(?:Reg[ií]menes|Obligaciones)\s*:?", cuerpo, flags=re.I)
    cuerpo = cuerpo[:fin.start()] if fin else cuerpo
    lineas = [
        t for linea in cuerpo.splitlines()
        if (t := linea.strip())
        and not re.match(r"P[aá]gina\s*\[?\d+\]?\s*de\s*\[?\d+\]?", t, flags=re.I)
        and not re.match(r"Orden\s+Actividad", t, flags=re.I)
    ]
    inicios = [i for i, t in enumerate(lineas) if re.match(r"^\d{1,2}\s+[^\d\s]", t)]
    filas = []
    for j, inicio in enumerate(inicios):
        fin_fila = inicios[j + 1] if j + 1 < len(inicios) else len(lineas)
        bloque = " ".join(lineas[inicio:fin_fila])
        contenido = re.sub(r"^\d{1,2}\s+", "", bloque, count=1)
        fecha = re.search(r"\d{2}/\d{2}/\d{4}", contenido)
        contenido_actividad = contenido[:fecha.start()] if fecha else ""
        porcentajes = list(re.finditer(r"(?<!\S)(\d{1,3}(?:[.,]\d+)?)\s*%?(?!\S)", contenido_actividad))
        if fecha and porcentajes:
            porcentaje = porcentajes[-1]
            nombre = re.sub(
                r"\s+",
                " ",
                contenido_actividad[:porcentaje.start()] + contenido_actividad[porcentaje.end():],
            ).strip()
            filas.append({
                "Actividad Económica": nombre,
                "Porcentaje (%)": float(porcentaje.group(1).replace(",", ".")),
                "Fecha de inicio": fecha.group(0),
            })
    return filas


VERSION_PARSEADOR_ACTIVIDADES_CSF = "2"


@st.cache_data(show_spinner="Leyendo la Constancia de Situación Fiscal…", max_entries=1, ttl=600)
def _constancia_cache(contenido: ContenidoArchivo, version: str) -> list[dict]:
    """PDF de la Constancia de Situación Fiscal -> actividades económicas (`parsear_actividades_csf`). ImportError si falta `pypdf`."""
    from pypdf import PdfReader
    return parsear_actividades_csf(
        "\n".join(
            (pagina.extract_text() or "")
            for pagina in PdfReader(_origen_archivo(contenido)).pages
        )
    )


def _file_uploader_persistente(etiqueta: str, tipos: list[str], clave: str) -> _ArchivoMem | None:
    version_key = f"{clave}_uploader_version"
    archivo_key = f"{clave}_archivo_guardado"
    version = int(st.session_state.get(version_key, 0))
    archivo_subido = st.file_uploader(etiqueta, type=tipos, key=f"{clave}_uploader_{version}")
    guardado_anterior = st.session_state.get(archivo_key)
    conservados = (
        (guardado_anterior[1],)
        if guardado_anterior is not None
        and isinstance(guardado_anterior[1], _ContenidoEnDisco)
        else ()
    )
    if archivo_subido is not None:
        archivo_temporal = materializar_archivos_subidos(
            [archivo_subido],
            scope=clave,
            contenidos_conservados=conservados,
        )[0]
        st.session_state[archivo_key] = (
            archivo_temporal.name,
            archivo_temporal.getvalue(),
        )
        st.session_state[version_key] = version + 1
        log_paso(
            "Constancia persistida en /tmp; se rota la key para liberar "
            "el buffer del uploader"
        )
        st.rerun()
    else:
        materializar_archivos_subidos(
            [], scope=clave, contenidos_conservados=conservados
        )

    guardado = st.session_state.get(archivo_key)
    if guardado is None:
        return None

    columna_archivo, columna_quitar = st.columns([5, 1])
    try:
        tamano = guardado[1].path.stat().st_size
    except (AttributeError, FileNotFoundError):
        tamano = len(guardado[1]) if isinstance(guardado[1], bytes) else 0
    columna_archivo.caption(
        f"Archivo guardado en esta sesión: {guardado[0]} · {tamano:,} bytes"
    )
    if columna_quitar.button("Quitar", key=f"{clave}_quitar"):
        st.session_state.pop(archivo_key, None)
        st.session_state[version_key] = version + 1
        materializar_archivos_subidos([], scope=clave)
        st.rerun()

    return _ArchivoMem(*guardado)


def _actividades_constancia_sat(pdf: _ArchivoMem | None) -> pd.DataFrame:
    """Lee las actividades económicas de un PDF de Constancia, si se proporcionó."""
    filas = []
    if pdf is not None:
        try:
            filas = _constancia_cache(pdf.getvalue(), f"{CODIGO_VERSION}:{VERSION_PARSEADOR_ACTIVIDADES_CSF}")
        except ImportError:
            st.warning("Falta la biblioteca `pypdf` para leer el PDF (pip install pypdf).")
        except Exception as e:                                       # PDF dañado, cifrado o escaneado
            st.warning(f"No se pudo leer «{pdf.name}»: {e}.")
        else:
            if not filas:
                st.warning(f"No se encontró la tabla «Actividades Económicas» en «{pdf.name}».")
    return pd.DataFrame({"Actividad Económica": pd.Series([f["Actividad Económica"] for f in filas], dtype="object"),
                         "Porcentaje (%)": pd.Series([f["Porcentaje (%)"] for f in filas], dtype="float"),
                         "Fecha de inicio": pd.Series([f["Fecha de inicio"] for f in filas], dtype="object")})


def _bloque_constancia_sat() -> pd.DataFrame:
    """Carga la Constancia con su uploader persistente y devuelve sus actividades."""
    pdf = _file_uploader_persistente(
        "Sube la Constancia de Situación Fiscal (PDF)", ["pdf"], "csf_pdf"
    )
    return _actividades_constancia_sat(pdf)


def _normalizar_clave_sat(serie: pd.Series) -> pd.Series:
    """Clave de producto/servicio como texto de 8 dígitos: sin decimales «.0» de Excel y con ceros a la izquierda (1010101 -> 01010101)."""
    return serie.astype(str).str.strip().str.replace(r"\.0$", "", regex=True).str.zfill(8)



def _factor_mxn_productos(
    moneda: pd.Series,
    tipo_cambio_producto: pd.Series,
    tipo_cambio_encabezado: pd.Series,
    tipo_cambio_dof: pd.Series,
) -> tuple[pd.Series, pd.Series]:
    moneda = moneda.fillna("").astype(str).str.strip().str.upper()
    es_mxn = moneda.isin(
        ["", "NAN", "NONE", "NULL", "<NA>", "MXN", "PESO", "PESOS",
         "PESO MEXICANO", "PESOS MEXICANOS"]
    )
    tc_producto_valido = (
        np.isfinite(tipo_cambio_producto) & tipo_cambio_producto.gt(0)
    )
    tc_encabezado_valido = (
        np.isfinite(tipo_cambio_encabezado) & tipo_cambio_encabezado.gt(0)
    )
    tc_dof_valido = np.isfinite(tipo_cambio_dof) & tipo_cambio_dof.gt(0)
    factor = tipo_cambio_producto.where(tc_producto_valido)
    factor = factor.fillna(tipo_cambio_encabezado.where(tc_encabezado_valido))
    usa_tc_dof = (
        ~es_mxn & ~tc_producto_valido & ~tc_encabezado_valido & tc_dof_valido
    )
    factor = factor.fillna(tipo_cambio_dof.where(tc_dof_valido))
    return factor.where(~es_mxn, 1.0), usa_tc_dof


def emitidos_productos_sat(
    df: pd.DataFrame,
    df_encabezados: pd.DataFrame,
    *,
    uuids_locales_procesados: set[str] | None = None,
    incluir_detalle: bool = True,
    solo_resumen: bool = False,
) -> pd.DataFrame:
    """Cruza productos emitidos con facturas activas y calcula subtotal y total por partida en MXN."""
    columna_clave_sat = buscar_columna(df.columns, "Clave SAT")
    columna_clave = buscar_columna(df.columns, "Clave")
    if columna_clave_sat is not None and columna_clave_sat != columna_clave:
        if columna_clave is not None:
            df = df.drop(columns=[columna_clave])
        df = df.rename(columns={columna_clave_sat: "Clave"})
    df = resolver_columnas(df, COLS_EMITIDOS_PRODUCTOS, COLS_EMITIDOS_PRODUCTOS_OPC)
    uuid_col = buscar_columna(df.columns, "UUID CFDI Emitido")
    if uuid_col is None:
        raise KeyError("La base CFDIs Emitidos Productos requiere la columna UUID CFDI Emitido.")
    if df_encabezados is None or df_encabezados.empty:
        raise KeyError("Falta la base SAT CFDIs Emitidos con los encabezados de comprobantes.")

    columnas_encabezado = {
        "UUID": buscar_columna(df_encabezados.columns, "UUID"),
        "Estatus": buscar_columna(df_encabezados.columns, "Estatus"),
        "Tipo Documento": (
            buscar_columna(df_encabezados.columns, "Tipo Documento")
            or buscar_columna(df_encabezados.columns, "Tipo de Documento")
            or buscar_columna(df_encabezados.columns, "Tipo de Comprobante")
        ),
    }
    faltantes = [nombre for nombre, columna in columnas_encabezado.items() if columna is None]
    if faltantes:
        raise KeyError(
            "La base SAT CFDIs Emitidos requiere las columnas: " + ", ".join(faltantes)
        )
    col_tc_encabezado = buscar_columna(df_encabezados.columns, "Tipo de Cambio")
    encabezados = pd.DataFrame({
        "UUID": _normalizar_uuid_clase_sat(
            df_encabezados[columnas_encabezado["UUID"]]
        ),
        "Estatus": df_encabezados[columnas_encabezado["Estatus"]]
        .fillna("").astype(str).str.strip(),
        "Tipo Documento": df_encabezados[columnas_encabezado["Tipo Documento"]]
        .fillna("").astype(str).str.strip(),
        "Tipo_Cambio_Encabezado": (
            a_numero(df_encabezados[col_tc_encabezado])
            if col_tc_encabezado is not None
            else np.nan
        ),
    })
    encabezados = encabezados.loc[encabezados["UUID"].ne("")].drop_duplicates(
        "UUID", keep="first"
    ).set_index("UUID")

    base = df.copy().reset_index(drop=True)
    base["UUID"] = _normalizar_uuid_clase_sat(base[uuid_col])
    base["Estatus_Encabezado"] = base["UUID"].map(encabezados["Estatus"])
    base["Tipo_Encabezado"] = base["UUID"].map(encabezados["Tipo Documento"])
    base["Tipo_Cambio_Encabezado"] = base["UUID"].map(
        encabezados["Tipo_Cambio_Encabezado"]
    )
    log_df("Barrido y Visoría | Cruce de emitidos con encabezados", base)
    estatus = base["Estatus_Encabezado"].fillna("").map(_norm)
    tipo = base["Tipo_Encabezado"].fillna("").map(_norm)
    tiene_cruce = base["UUID"].isin(encabezados.index)
    estatus_valido = estatus.isin({"activo", "vigente"})
    tipo_valido = tipo.isin({"factura", "ingreso", "i"})
    admisibles = tiene_cruce & estatus_valido & tipo_valido
    atributos_cruce = {
        "filas_sin_cruce": int((~tiene_cruce).sum()),
        "filas_ncr_excluidas": int((tiene_cruce & ~tipo_valido).sum()),
        "filas_cancelados_excluidas": int((tiene_cruce & ~estatus_valido).sum()),
        "filas_descartadas": int((~admisibles).sum()),
        "filas_divisas_excluidas": 0,
        "comprobantes_divisas_excluidos": 0,
    }
    claves_base = _normalizar_clave_sat(base["Clave"])
    claves_divisas_base = claves_base.isin(CLAVES_DIVISAS_EXCLUIR)
    uuids_divisas_base = set(base.loc[claves_divisas_base, "UUID"])
    uuids_divisas_base.discard("")
    atributos_cruce["filas_divisas_excluidas"] = int(claves_divisas_base.sum())
    atributos_cruce["comprobantes_divisas_excluidos"] = len(uuids_divisas_base)
    if incluir_detalle:
        sin_cruce = base.loc[~tiene_cruce]
        columnas_detalle = [
            columna for columna in (
                "Fecha", "Partida", "Clave", "Descripcion", "RFC Receptor",
                "Razon Social Receptor", "Cantidad", "Unidad", "Importe",
                "Descuento", "Moneda", "Tipo de Cambio", "Tipo de Cambio DOF",
            )
            if columna in sin_cruce.columns
        ]
        detalle_sin_cruce = sin_cruce[columnas_detalle].copy().reset_index(drop=True)
        detalle_sin_cruce.insert(
            0, "UUID CFDI Emitido", sin_cruce["UUID"].reset_index(drop=True)
        )
        atributos_cruce["detalle_partidas_sin_cruce"] = detalle_sin_cruce
    d = base.loc[admisibles].copy()
    if not d.empty:
        d["Clave"] = _normalizar_clave_sat(d["Clave"])
        claves_divisas = d["Clave"].isin(CLAVES_DIVISAS_EXCLUIR)
        excluidas_divisas = claves_divisas | d["UUID"].isin(uuids_divisas_base)
        d = d.loc[~excluidas_divisas].copy()
    if d.empty:
        d.attrs.update({
            **atributos_cruce,
            "filas_sin_tipo_cambio": 0,
            "filas_tc_dof": 0,
        })
        if solo_resumen:
            resumen = _resumir_productos_sat(d)
            resumen.attrs.update(d.attrs)
            return resumen
        return d

    def columna_opcional(nombre):
        return buscar_columna(d.columns, nombre)

    def numero_opcional(nombre):
        columna = columna_opcional(nombre)
        if columna is None:
            return pd.Series(0.0, index=d.index)
        numeros = a_numero(d[columna])
        return numeros.where(np.isfinite(numeros), 0.0).fillna(0.0)

    d["Fecha"] = a_fecha(d["Fecha"])
    d["Clave"] = _normalizar_clave_sat(d["Clave"])
    d["Importe"] = a_numero(d["Importe"])
    descuento = numero_opcional("Descuento")
    tc_producto_col = columna_opcional("Tipo de Cambio")
    tc_dof_col = columna_opcional("Tipo de Cambio DOF")
    moneda_col = columna_opcional("Moneda")
    tc_producto = (
        a_numero(d[tc_producto_col])
        if tc_producto_col is not None else pd.Series(np.nan, index=d.index)
    )
    tc_dof = (
        a_numero(d[tc_dof_col])
        if tc_dof_col is not None else pd.Series(np.nan, index=d.index)
    )
    moneda = (
        d[moneda_col].fillna("").astype(str)
        if moneda_col is not None else pd.Series("", index=d.index)
    )
    factor, usa_tc_dof = _factor_mxn_productos(
        moneda, tc_producto, d["Tipo_Cambio_Encabezado"], tc_dof
    )
    impuestos_tras = numero_opcional("Impuestos Trasladados")
    impuestos_ret = numero_opcional("Impuestos Retenidos")
    fila_base_valida = (
        d["Fecha"].notna()
        & d["Importe"].notna()
        & np.isfinite(d["Importe"])
        & d["Clave"].str.fullmatch(r"\d{8}")
        & factor.notna()
    )
    primeras_candidatas = d.loc[fila_base_valida].drop_duplicates(
        "UUID", keep="first"
    )
    if uuids_locales_procesados is None:
        primeras_filas = primeras_candidatas.index
    else:
        uuid_primero = primeras_candidatas["UUID"].astype(str)
        primeras_filas = primeras_candidatas.index[
            ~uuid_primero.isin(uuids_locales_procesados)
        ]
        uuids_locales_procesados.update(uuid_primero.tolist())
    filas_duplicadas = ~d.index.isin(primeras_filas)
    local_tras = numero_opcional("Importe Local Trasladado").where(
        ~filas_duplicadas, 0.0
    )
    local_ret = numero_opcional("Importe Local Retenido").where(
        ~filas_duplicadas, 0.0
    )
    clave_valida = d["Clave"].str.fullmatch(r"\d{8}")
    registros_validos = (
        d["Fecha"].notna()
        & d["Importe"].notna()
        & np.isfinite(d["Importe"])
        & clave_valida
        & factor.notna()
    )
    filas_sin_tc = int((~factor.notna()).sum())
    filas_descartadas = int((~registros_validos & factor.notna()).sum())
    d = d.loc[registros_validos].copy()
    factor = factor.loc[registros_validos]
    usa_tc_dof = usa_tc_dof.loc[registros_validos]
    descuento = descuento.loc[registros_validos]
    impuestos_tras = impuestos_tras.loc[registros_validos]
    impuestos_ret = impuestos_ret.loc[registros_validos]
    local_tras = local_tras.loc[registros_validos]
    local_ret = local_ret.loc[registros_validos]
    d["Tipo_Cambio_Aplicado"] = factor
    d["SubTotal_Neto_MXN"] = (d["Importe"] - descuento) * factor
    d["Imp_Trasladados_MXN"] = (impuestos_tras + local_tras) * factor
    d["Imp_Retenidos_MXN"] = (impuestos_ret + local_ret) * factor
    d["Monto_MXN"] = (
        d["SubTotal_Neto_MXN"]
        + d["Imp_Trasladados_MXN"]
        - d["Imp_Retenidos_MXN"]
    )
    d["Monto"] = d["Monto_MXN"]
    d["Anio"] = d["Fecha"].dt.year.astype(int)
    d["Clase"] = d["Clave"]
    salida = d.reset_index(drop=True)
    salida.attrs.update({
        **atributos_cruce,
        "filas_sin_tipo_cambio": filas_sin_tc,
        "filas_tc_dof": int(usa_tc_dof.sum()),
        "filas_descartadas": filas_descartadas,
    })
    log_df("Barrido y Visoría | Productos emitidos procesados", salida)
    if solo_resumen:
        resumen = _resumir_productos_sat(salida)
        resumen.attrs.update(salida.attrs)
        return resumen
    return salida


def _emitidos_productos_cache(
    nombre: str,
    contenido,
    nombre_encabezados: str,
    contenido_encabezados,
    version: str,
) -> pd.DataFrame:
    archivos, file_hash = _preparar_archivos_cache(
        (nombre, contenido),
        (nombre_encabezados, contenido_encabezados),
    )
    (nombre_productos, contenido_productos), (
        nombre_base, contenido_base
    ) = archivos
    return _emitidos_productos_resumen_cache(
        nombre_productos,
        contenido_productos,
        nombre_base,
        contenido_base,
        file_hash,
        version,
    )


def _normalizar_uuid_clase_sat(serie: pd.Series) -> pd.Series:
    return (
        serie.fillna("")
        .astype(str)
        .str.upper()
        .str.replace(r"\s+", "", regex=True)
        .replace({"NAN": "", "NONE": ""})
    )


def _tipo_documento_es_ncr(valor) -> bool:
    tipo = _norm(valor)
    return (
        tipo == "e"
        or "egreso" in tipo
        or "ncr" in tipo
        or "nota de credito" in tipo
        or "nota credito" in tipo
    )


def _puntaje_bloque_ncr(grupo: pd.DataFrame) -> int:
    puntaje = int(grupo["Clave"].eq("84111506").any())
    descripciones = grupo["Descripcion"].map(_norm)
    terminos = (
        ("anticipo",),
        ("nota de credito", "nota credito"),
        ("devolucion",),
        ("bonificacion",),
    )
    for variantes in terminos:
        puntaje += int(
            descripciones.map(
                lambda texto: any(termino in texto for termino in variantes)
            ).any()
        )
    return puntaje


def _emparejar_bloques_egresos(
    bloques: list[dict], encabezados: pd.DataFrame
) -> dict[int, int]:
    """Cruza bloques y encabezados por huella exacta y luego con tolerancia de dos centavos."""
    bloques_por_huella = {}
    encabezados_por_huella = {}
    for bloque in bloques:
        bloques_por_huella.setdefault(bloque["huella"], []).append(bloque)
    for indice, encabezado in encabezados.iterrows():
        huella = encabezado["huella"]
        if huella is not None:
            encabezados_por_huella.setdefault(huella, []).append(indice)

    asignaciones = {}
    bloques_usados = set()
    encabezados_usados = set()
    for huella in bloques_por_huella.keys() & encabezados_por_huella.keys():
        bloques_iguales = sorted(
            bloques_por_huella[huella],
            key=lambda bloque: (-bloque["puntaje_ncr"], bloque["id"]),
        )
        encabezados_iguales = sorted(
            encabezados_por_huella[huella],
            key=lambda indice: (
                not encabezados.at[indice, "es_ncr"],
                indice,
            ),
        )
        for bloque, indice in zip(bloques_iguales, encabezados_iguales):
            asignaciones[bloque["id"]] = indice
            bloques_usados.add(bloque["id"])
            encabezados_usados.add(indice)

    candidatos = []
    bloques_restantes = [
        bloque for bloque in bloques if bloque["id"] not in bloques_usados
    ]
    encabezados_restantes = [
        indice for indice in encabezados.index if indice not in encabezados_usados
    ]
    for indice in encabezados_restantes:
        huella_encabezado = encabezados.at[indice, "huella"]
        if huella_encabezado is None:
            continue
        fecha, rfc, moneda, subtotal, total = huella_encabezado
        for bloque in bloques_restantes:
            if bloque["huella"] is None:
                continue
            b_fecha, b_rfc, b_moneda, b_subtotal, b_total = bloque["huella"]
            if (fecha, rfc, moneda) != (b_fecha, b_rfc, b_moneda):
                continue
            diferencia_subtotal = abs(subtotal - b_subtotal)
            diferencia_total = abs(total - b_total)
            if diferencia_subtotal <= 0.02 and diferencia_total <= 0.02:
                candidatos.append((
                    not encabezados.at[indice, "es_ncr"],
                    -bloque["puntaje_ncr"],
                    diferencia_subtotal + diferencia_total,
                    diferencia_subtotal,
                    diferencia_total,
                    indice,
                    bloque["id"],
                ))

    for _, _, _, _, _, indice, bloque_id in sorted(candidatos):
        if indice in encabezados_usados or bloque_id in bloques_usados:
            continue
        asignaciones[bloque_id] = indice
        encabezados_usados.add(indice)
        bloques_usados.add(bloque_id)
    return asignaciones


def egresos_productos_sat(
    df: pd.DataFrame,
    df_encabezados: pd.DataFrame,
    *,
    uuids_locales_procesados: set[str] | None = None,
    conteos_documentos: dict[str, set[str]] | None = None,
    block_id_offset: int = 0,
    asignaciones_bloques: dict[int, int] | None = None,
    solo_bloques: bool = False,
    solo_resumen: bool = False,
) -> pd.DataFrame | tuple[list[dict], pd.DataFrame]:
    """Cruza CFDIs recibidos con encabezados, limpia comprobantes y calcula importes MXN por partida."""
    columna_clave = buscar_columna(df.columns, "Codigo SAT") or buscar_columna(
        df.columns, "Clave"
    )
    columnas = {
        "Fecha": buscar_columna(df.columns, "Fecha y Hora")
        or buscar_columna(df.columns, "Fecha de Emision")
        or buscar_columna(df.columns, "Fecha Emision")
        or buscar_columna(df.columns, "Fecha"),
        "Importe": buscar_columna(df.columns, "Importe"),
        "Descuento": buscar_columna(df.columns, "Descuento"),
        "Moneda": buscar_columna(df.columns, "Moneda"),
        "Tipo de Cambio": buscar_columna(df.columns, "Tipo de Cambio"),
        "Impuestos Trasladados": buscar_columna(df.columns, "Impuestos Trasladados"),
        "Impuestos Retenidos": buscar_columna(df.columns, "Impuestos Retenidos"),
    }
    faltantes = [
        nombre for nombre, columna in columnas.items()
        if columna is None and nombre not in {"Descuento", "Moneda", "Tipo de Cambio"}
    ]
    if columna_clave is None:
        faltantes.insert(0, "Codigo SAT o Clave")
    if faltantes:
        raise KeyError("Faltan columnas requeridas: " + ", ".join(faltantes))
    if df_encabezados is None or df_encabezados.empty:
        raise KeyError("Falta la base SAT CFDIs Recibidos con los encabezados de comprobantes.")

    columnas_encabezado = {
        "UUID": buscar_columna(df_encabezados.columns, "UUID"),
        "Estatus": buscar_columna(df_encabezados.columns, "Estatus"),
        "Tipo Documento": (
            buscar_columna(df_encabezados.columns, "Tipo Documento")
            or buscar_columna(df_encabezados.columns, "Tipo de Documento")
            or buscar_columna(df_encabezados.columns, "Tipo de Comprobante")
        ),
    }
    faltantes_encabezado = [
        nombre for nombre, columna in columnas_encabezado.items() if columna is None
    ]
    if faltantes_encabezado:
        raise KeyError(
            "La base SAT CFDIs Recibidos requiere las columnas: "
            + ", ".join(faltantes_encabezado)
        )
    columna_tc_encabezado = buscar_columna(
        df_encabezados.columns, "Tipo de Cambio"
    )

    indice = pd.RangeIndex(len(df))
    descripcion_col = buscar_columna(df.columns, "Descripcion")
    uuid_col = buscar_columna(df.columns, "UUID CFDI Recibido")
    partida_col = buscar_columna(df.columns, "Partida")
    tipo_cambio_dof_col = buscar_columna(df.columns, "Tipo de Cambio DOF")
    local_trasladado_col = buscar_columna(df.columns, "Importe Local Trasladado")
    local_retenido_col = buscar_columna(df.columns, "Importe Local Retenido")

    def numero_opcional(columna):
        if columna is None:
            return pd.Series(0.0, index=indice)
        numeros = a_numero(df[columna])
        return numeros.where(np.isfinite(numeros), 0.0).fillna(0.0).reset_index(drop=True)

    base = pd.DataFrame({
        "Clave": _normalizar_clave_sat(df[columna_clave]).reset_index(drop=True),
        "Fecha": a_fecha(df[columnas["Fecha"]]).reset_index(drop=True),
        "RFC_Emisor": (
            (
                df[buscar_columna(df.columns, "RFC Emisor")]
                .fillna("").astype(str).str.strip().str.upper()
                if buscar_columna(df.columns, "RFC Emisor") is not None
                else pd.Series("", index=indice)
            )
            .reset_index(drop=True)
        ),
        "Importe": a_numero(df[columnas["Importe"]]).reset_index(drop=True),
        "Descuento": numero_opcional(columnas["Descuento"]),
        "Moneda": (
            df[columnas["Moneda"]].fillna("").astype(str).str.strip().str.upper()
            .reset_index(drop=True)
            if columnas["Moneda"] is not None
            else pd.Series("", index=indice)
        ),
        "Tipo_Cambio": (
            a_numero(df[columnas["Tipo de Cambio"]]).reset_index(drop=True)
            if columnas["Tipo de Cambio"] is not None
            else pd.Series(np.nan, index=indice)
        ),
        "Tipo_Cambio_DOF": (
            a_numero(df[tipo_cambio_dof_col]).reset_index(drop=True)
            if tipo_cambio_dof_col is not None
            else pd.Series(np.nan, index=indice)
        ),
        "Impuestos_Trasladados": numero_opcional(
            columnas["Impuestos Trasladados"]
        ),
        "Impuestos_Retenidos": numero_opcional(
            columnas["Impuestos Retenidos"]
        ),
        "ImpLocalTras_Original": numero_opcional(local_trasladado_col),
        "ImpLocalRet_Original": numero_opcional(local_retenido_col),
        "Descripcion": (
            df[descripcion_col].fillna("").astype(str).reset_index(drop=True)
            if descripcion_col is not None
            else pd.Series("", index=indice)
        ),
        "_Orden": np.arange(len(df)),
    })
    clave_producto = _normalizar_uuid_clase_sat(
        df[uuid_col] if uuid_col is not None else pd.Series("", index=indice)
    ).reset_index(drop=True)
    claves_divisas = base["Clave"].isin(CLAVES_DIVISAS_EXCLUIR)

    encabezados = pd.DataFrame({
        "UUID": _normalizar_uuid_clase_sat(
            df_encabezados[columnas_encabezado["UUID"]]
        ).reset_index(drop=True),
        "Estatus": (
            df_encabezados[columnas_encabezado["Estatus"]]
            .fillna("").astype(str).str.strip().reset_index(drop=True)
        ),
        "Tipo Documento": (
            df_encabezados[columnas_encabezado["Tipo Documento"]]
            .fillna("").astype(str).str.strip().reset_index(drop=True)
        ),
        "Tipo_Cambio_Encabezado": (
            a_numero(df_encabezados[columna_tc_encabezado]).reset_index(drop=True)
            if columna_tc_encabezado is not None
            else pd.Series(np.nan, index=pd.RangeIndex(len(df_encabezados)))
        ),
    })
    encabezados["_Orden_Encabezado"] = np.arange(len(encabezados))
    encabezados["es_ncr"] = encabezados["Tipo Documento"].map(_tipo_documento_es_ncr)
    modo_uuid = uuid_col is not None

    if modo_uuid:
        encabezados_validos = encabezados.loc[encabezados["UUID"].ne("")].drop_duplicates(
            "UUID", keep="first"
        )
        encabezados_por_uuid = encabezados_validos.set_index("UUID")
        base["UUID"] = clave_producto
        base["_TieneCruce"] = base["UUID"].isin(encabezados_por_uuid.index)
        base["Documento_ID"] = base["UUID"].where(base["UUID"].ne(""), "")
        uuids_divisas = set(base.loc[claves_divisas, "UUID"])
        uuids_divisas.discard("")
        excluidas_divisas = claves_divisas | base["UUID"].isin(uuids_divisas)
        for nombre in ("Estatus", "Tipo Documento"):
            base[nombre] = base["UUID"].map(encabezados_por_uuid[nombre])
        base["Tipo_Cambio_Encabezado"] = base["UUID"].map(
            encabezados_por_uuid["Tipo_Cambio_Encabezado"]
        )
        modo_cruce = "UUID CFDI Recibido"
        base["ImpLocalTras_Dedup"] = 0.0
        base["ImpLocalRet_Dedup"] = 0.0
        fila_valida_local = (
            base["Clave"].str.fullmatch(r"\d{8}")
            & base["Fecha"].notna()
            & base["Importe"].notna()
            & np.isfinite(base["Importe"])
            & ~excluidas_divisas
            & base["UUID"].ne("")
        )
        filas_validas = base.loc[fila_valida_local].sort_values("_Orden")
        primeras_filas = filas_validas.drop_duplicates("UUID", keep="first")["_Orden"]
        primera_fila_documento = base["_Orden"].isin(primeras_filas)
        base.loc[primera_fila_documento, "ImpLocalTras_Dedup"] = base.loc[
            primera_fila_documento, "ImpLocalTras_Original"
        ]
        base.loc[primera_fila_documento, "ImpLocalRet_Dedup"] = base.loc[
            primera_fila_documento, "ImpLocalRet_Original"
        ]
    else:
        if partida_col is None:
            raise KeyError(
                "Sin la columna «UUID CFDI Recibido», se requiere «Partida» para reconstruir comprobantes."
            )
        if buscar_columna(df.columns, "RFC Emisor") is None:
            raise KeyError(
                "Sin la columna «UUID CFDI Recibido», se requiere «RFC Emisor» para reconstruir comprobantes."
            )
        campos_huella = {
            "Fecha": buscar_columna(df_encabezados.columns, "Fecha y Hora")
            or buscar_columna(df_encabezados.columns, "Fecha de Emision")
            or buscar_columna(df_encabezados.columns, "Fecha Emision")
            or buscar_columna(df_encabezados.columns, "Fecha"),
            "RFC Emisor": buscar_columna(df_encabezados.columns, "RFC Emisor"),
            "Moneda": buscar_columna(df_encabezados.columns, "Moneda"),
            "SubTotal": buscar_columna(df_encabezados.columns, "SubTotal"),
            "Total": buscar_columna(df_encabezados.columns, "Total"),
        }
        faltantes_huella = [
            nombre for nombre, columna in campos_huella.items() if columna is None
        ]
        if faltantes_huella:
            raise KeyError(
                "El cruce por Partida requiere en la base de encabezados: "
                + ", ".join(faltantes_huella)
            )

        partida = a_numero(df[partida_col]).reset_index(drop=True)
        if (
            partida.empty
            or partida.isna().any()
            or not np.isfinite(partida).all()
            or not np.isclose(
                partida.to_numpy(), np.round(partida.to_numpy())
            ).all()
        ):
            raise ValueError("La columna Partida contiene valores vacíos o no enteros.")
        empieza_bloque = partida.eq(1)
        if not empieza_bloque.iloc[0]:
            raise ValueError(
                "El archivo parece reordenado: la primera fila de productos no inicia con Partida 1."
            )
        block_ids = empieza_bloque.cumsum().astype(int)
        esperado = block_ids.groupby(block_ids, sort=False).cumcount() + 1
        if not partida.astype(int).eq(esperado).all():
            raise ValueError(
                "El archivo parece reordenado: Partida no conserva secuencias consecutivas 1..N."
            )
        block_ids = block_ids + block_id_offset
        base["Block_ID"] = block_ids
        base["Documento_ID"] = "BLOCK-" + block_ids.astype(str)
        documentos_divisas = set(base.loc[claves_divisas, "Documento_ID"])
        excluidas_divisas = base["Documento_ID"].isin(documentos_divisas)
        base["ImpLocalTras_Dedup"] = base["ImpLocalTras_Original"].where(
            empieza_bloque, 0.0
        )
        base["ImpLocalRet_Dedup"] = base["ImpLocalRet_Original"].where(
            empieza_bloque, 0.0
        )

        def crear_huella(fecha, rfc, moneda, subtotal, total):
            if (
                pd.isna(fecha) or not rfc
                or pd.isna(subtotal) or pd.isna(total)
                or not np.isfinite(float(subtotal))
                or not np.isfinite(float(total))
            ):
                return None
            return (fecha, rfc, moneda, round(float(subtotal), 2), round(float(total), 2))

        if solo_bloques or asignaciones_bloques is None:
            encabezados["Fecha_Huella"] = a_fecha(
                df_encabezados[campos_huella["Fecha"]]
            ).reset_index(drop=True)
            encabezados["RFC_Huella"] = (
                df_encabezados[campos_huella["RFC Emisor"]]
                .fillna("").astype(str).str.strip().str.upper().reset_index(drop=True)
            )
            encabezados["Moneda_Huella"] = (
                df_encabezados[campos_huella["Moneda"]]
                .fillna("").astype(str).str.strip().str.upper().reset_index(drop=True)
            )
            encabezados["SubTotal_Huella"] = a_numero(
                df_encabezados[campos_huella["SubTotal"]]
            ).reset_index(drop=True)
            encabezados["Total_Huella"] = a_numero(
                df_encabezados[campos_huella["Total"]]
            ).reset_index(drop=True)
            encabezados["huella"] = [
                crear_huella(fecha, rfc, moneda, subtotal, total)
                for fecha, rfc, moneda, subtotal, total in zip(
                    encabezados["Fecha_Huella"],
                    encabezados["RFC_Huella"],
                    encabezados["Moneda_Huella"],
                    encabezados["SubTotal_Huella"],
                    encabezados["Total_Huella"],
                )
            ]
            bloques = []
            for block_id, grupo in base.groupby("Block_ID", sort=True):
                fechas = grupo["Fecha"].dropna().unique()
                rfcs = grupo["RFC_Emisor"].dropna().unique()
                monedas = grupo["Moneda"].dropna().unique()
                bloque_valido = (
                    len(fechas) == 1
                    and len(rfcs) == 1
                    and len(monedas) == 1
                    and grupo["Importe"].notna().all()
                    and np.isfinite(grupo["Importe"]).all()
                    and bool(rfcs[0])
                )
                huella = None
                if bloque_valido:
                    subtotal = grupo["Importe"].sum()
                    total_original = (
                        grupo["Importe"]
                        - grupo["Descuento"]
                        + grupo["Impuestos_Trasladados"]
                        + grupo["ImpLocalTras_Dedup"]
                        - grupo["Impuestos_Retenidos"]
                        - grupo["ImpLocalRet_Dedup"]
                    ).sum()
                    huella = crear_huella(
                        fechas[0], rfcs[0], monedas[0], subtotal, total_original
                    )
                bloques.append({
                    "id": int(block_id),
                    "huella": huella,
                    "puntaje_ncr": _puntaje_bloque_ncr(grupo),
                })
            if solo_bloques:
                return bloques, encabezados
            asignaciones = _emparejar_bloques_egresos(bloques, encabezados)
        else:
            asignaciones = asignaciones_bloques
        encabezados_por_indice = encabezados.set_index("_Orden_Encabezado")
        por_bloque = {
            int(block_id): int(indice_encabezado)
            for block_id, indice_encabezado in asignaciones.items()
        }
        base["_Indice_Encabezado"] = base["Block_ID"].map(por_bloque)
        base["_TieneCruce"] = base["_Indice_Encabezado"].notna()
        for nombre in (
            "UUID", "Estatus", "Tipo Documento", "Tipo_Cambio_Encabezado"
        ):
            mapa = encabezados_por_indice[nombre]
            base[nombre] = base["_Indice_Encabezado"].map(mapa)
        modo_cruce = "reconstrucción por Partida"

    log_df("Barrido y Visoría | Cruce de recibidos con encabezados", base)

    factor_mxn, usa_tc_dof = _factor_mxn_productos(
        base["Moneda"],
        base["Tipo_Cambio"],
        base["Tipo_Cambio_Encabezado"],
        base["Tipo_Cambio_DOF"],
    )
    sin_tipo_cambio = factor_mxn.isna()
    base["Tipo_Cambio_Aplicado"] = factor_mxn
    fila_local_valida = (
        base["Clave"].str.fullmatch(r"\d{8}")
        & base["Fecha"].notna()
        & base["Importe"].notna()
        & np.isfinite(base["Importe"])
        & factor_mxn.notna()
        & ~excluidas_divisas
    )
    columna_documento = "UUID" if modo_uuid else "Block_ID"
    if modo_uuid:
        fila_local_valida &= base["UUID"].ne("")
    primeras_candidatas_locales = base.loc[fila_local_valida].drop_duplicates(
        columna_documento, keep="first"
    )
    if uuids_locales_procesados is None:
        primeras_filas_locales = primeras_candidatas_locales["_Orden"]
    else:
        documentos_primero = primeras_candidatas_locales[columna_documento].astype(str)
        primeras_filas_locales = primeras_candidatas_locales.loc[
            ~documentos_primero.isin(uuids_locales_procesados), "_Orden"
        ]
        uuids_locales_procesados.update(documentos_primero.tolist())
    primera_fila_local = base["_Orden"].isin(primeras_filas_locales)
    base["ImpLocalTras_Dedup"] = base["ImpLocalTras_Original"].where(
        primera_fila_local, 0.0
    )
    base["ImpLocalRet_Dedup"] = base["ImpLocalRet_Original"].where(
        primera_fila_local, 0.0
    )

    base["Estatus_Normalizado"] = base["Estatus"].fillna("").map(_norm)
    base["Tipo_Normalizado"] = base["Tipo Documento"].fillna("").map(_norm)
    estatus_cancelado = base["Estatus_Normalizado"].str.contains("cancel", regex=False)
    ncr = base["Tipo Documento"].map(_tipo_documento_es_ncr)
    tipo_valido = base["Tipo_Normalizado"].isin({"factura", "ingreso", "i"})
    estatus_valido = base["Estatus_Normalizado"].isin({"activo", "vigente"})
    tiene_cruce = base["_TieneCruce"]

    def contar_exclusion(mascara, nombre):
        filas = base.loc[mascara]
        documentos = set(
            filas.loc[filas["Documento_ID"].ne(""), "Documento_ID"].astype(str)
        )
        if conteos_documentos is None:
            cantidad_documentos = len(documentos)
        else:
            vistos = conteos_documentos.setdefault(nombre, set())
            cantidad_documentos = len(documentos - vistos)
            vistos.update(documentos)
        return int(mascara.sum()), int(cantidad_documentos)

    filas_divisas, comprobantes_divisas = contar_exclusion(
        excluidas_divisas, "divisas"
    )
    filas_ncr, comprobantes_ncr = contar_exclusion(tiene_cruce & ncr, "ncr")
    filas_cancelados, comprobantes_cancelados = contar_exclusion(
        tiene_cruce & estatus_cancelado, "cancelados"
    )
    filas_sin_cruce, comprobantes_sin_cruce = contar_exclusion(
        ~tiene_cruce, "sin_cruce"
    )
    documento_admisible = tiene_cruce & estatus_valido & tipo_valido
    base_valida = (
        base["Clave"].str.fullmatch(r"\d{8}")
        & base["Fecha"].notna()
        & base["Importe"].notna()
        & np.isfinite(base["Importe"])
        & ~sin_tipo_cambio
    )
    descartadas = int((documento_admisible & ~excluidas_divisas & ~base_valida).sum())
    sin_tipo_cambio_validas = int(
        (documento_admisible & ~excluidas_divisas & sin_tipo_cambio).sum()
    )
    registros_validos = (
        documento_admisible
        & ~excluidas_divisas
        & base_valida
    )
    filas_tc_dof = int((registros_validos & usa_tc_dof).sum())
    base = base.loc[registros_validos].copy()

    base["Anio"] = base["Fecha"].dt.year.astype(int)
    base["Clase"] = base["Clave"]
    base["SubTotal_Neto_MXN"] = (
        base["Importe"] - base["Descuento"]
    ) * base["Tipo_Cambio_Aplicado"]
    base["Imp_Trasladados_MXN"] = (
        base["Impuestos_Trasladados"] + base["ImpLocalTras_Dedup"]
    ) * base["Tipo_Cambio_Aplicado"]
    base["Imp_Retenidos_MXN"] = (
        base["Impuestos_Retenidos"] + base["ImpLocalRet_Dedup"]
    ) * base["Tipo_Cambio_Aplicado"]
    base["Monto_MXN"] = (
        base["SubTotal_Neto_MXN"]
        + base["Imp_Trasladados_MXN"]
        - base["Imp_Retenidos_MXN"]
    )
    base["Monto"] = base["Monto_MXN"]

    salida = base.reset_index(drop=True)
    salida.attrs.update({
        "modo_cruce": modo_cruce,
        "filas_divisas_excluidas": filas_divisas,
        "comprobantes_divisas_excluidos": comprobantes_divisas,
        "filas_ncr_excluidas": filas_ncr,
        "comprobantes_ncr_excluidos": comprobantes_ncr,
        "filas_cancelados_excluidas": filas_cancelados,
        "comprobantes_cancelados_excluidos": comprobantes_cancelados,
        "filas_sin_cruce": filas_sin_cruce,
        "comprobantes_sin_cruce": comprobantes_sin_cruce,
        "filas_sin_tipo_cambio": sin_tipo_cambio_validas,
        "filas_tc_dof": filas_tc_dof,
        "filas_descartadas": descartadas,
    })
    log_df("Barrido y Visoría | Productos recibidos procesados", salida)
    if solo_resumen:
        resumen = _resumir_productos_sat(salida)
        resumen.attrs.update(salida.attrs)
        return resumen
    return salida


_COLUMNAS_EMITIDOS_PRODUCTOS_SAT = (
    "Clave", "Clave SAT", "Fecha", "Importe", "UUID CFDI Emitido",
    "Descuento", "Moneda", "Tipo de Cambio", "Tipo de Cambio DOF",
    "Impuestos Trasladados", "Impuestos Retenidos",
    "Importe Local Trasladado", "Importe Local Retenido",
)
_COLUMNAS_EGRESOS_PRODUCTOS_UUID = (
    "Codigo SAT", "Clave", "Fecha y Hora", "Fecha de Emision",
    "Fecha Emision", "Fecha", "Importe", "Descuento", "Moneda",
    "Tipo de Cambio", "Tipo de Cambio DOF", "Impuestos Trasladados",
    "Impuestos Retenidos", "Importe Local Trasladado",
    "Importe Local Retenido", "UUID CFDI Recibido",
)
_COLUMNAS_EGRESOS_PRODUCTOS_PARTIDA = (
    *_COLUMNAS_EGRESOS_PRODUCTOS_UUID,
    "Partida", "RFC Emisor", "Descripcion",
)
_COLUMNAS_ENCABEZADOS_CLASE_SAT = (
    "UUID", "Estatus", "Tipo Documento", "Tipo de Documento",
    "Tipo de Comprobante", "Tipo de Cambio",
)
_COLUMNAS_ENCABEZADOS_PARTIDA = (
    *_COLUMNAS_ENCABEZADOS_CLASE_SAT,
    "Fecha y Hora", "Fecha de Emision", "Fecha Emision", "Fecha",
    "RFC Emisor", "Moneda", "SubTotal", "Subtotal", "Total",
)
_ATRIBUTOS_RESUMEN_EMITIDOS = (
    "filas_sin_cruce", "filas_ncr_excluidas", "filas_cancelados_excluidas",
    "filas_descartadas", "filas_sin_tipo_cambio", "filas_tc_dof",
    "filas_divisas_excluidas", "comprobantes_divisas_excluidos",
)
_ATRIBUTOS_RESUMEN_EGRESOS = (
    "filas_divisas_excluidas", "comprobantes_divisas_excluidos",
    "filas_ncr_excluidas", "comprobantes_ncr_excluidos",
    "filas_cancelados_excluidas", "comprobantes_cancelados_excluidos",
    "filas_sin_cruce", "comprobantes_sin_cruce",
    "filas_sin_tipo_cambio", "filas_tc_dof", "filas_descartadas",
)


def _partes_archivo_clase_sat(nombre: str, contenido) -> list[tuple[str, object]]:
    if isinstance(contenido, (list, tuple)):
        partes = []
        for parte in contenido:
            if isinstance(parte, tuple) and len(parte) == 2:
                nombre_parte, contenido_parte = parte
            else:
                nombre_parte = getattr(parte, "name", nombre)
                contenido_parte = parte
            partes.append((str(nombre_parte), _bytes_cacheables(contenido_parte)))
        return partes
    return [(nombre, _bytes_cacheables(contenido))]


def _columnas_archivo_clase_sat(nombre: str, contenido: ContenidoArchivo) -> list[str]:
    extension = Path(nombre).suffix.casefold()
    if extension in {".parquet", ".pqt"}:
        import pyarrow.parquet as pq

        return list(pq.read_schema(_origen_archivo(contenido)).names)
    if extension == ".csv":
        for codificacion in ("utf-8-sig", "latin-1"):
            try:
                return list(pd.read_csv(
                    _origen_archivo(contenido),
                    sep=None,
                    engine="python",
                    encoding=codificacion,
                    nrows=0,
                ).columns)
            except UnicodeDecodeError:
                continue
        raise UnicodeError(f"No se pudo leer el encabezado CSV de «{nombre}».")
    return list(
        _leer_excel_seguro(_origen_archivo(contenido), nrows=0).columns
    )


def _unir_columnas_archivos_clase_sat(
    partes: list[tuple[str, bytes]], columnas_objetivo
) -> list[str]:
    objetivos = {_norm(str(columna)) for columna in columnas_objetivo}
    columnas = []
    for nombre, contenido in partes:
        for columna in _columnas_archivo_clase_sat(nombre, contenido):
            nombre_normalizado = " ".join(str(columna).split())
            if _norm(nombre_normalizado) in objetivos and nombre_normalizado not in columnas:
                columnas.append(nombre_normalizado)
    return columnas


def _leer_archivo_clase_sat(
    nombre: str,
    contenido: bytes,
    columnas_objetivo,
    columnas_unidas: list[str] | None = None,
) -> pd.DataFrame:
    extension = Path(nombre).suffix.casefold()
    if extension in {".parquet", ".pqt"}:
        import pyarrow.parquet as pq

        origen = _origen_archivo(contenido)
        esquema = pq.read_schema(origen)
        objetivos = {_norm(str(columna)) for columna in columnas_objetivo}
        columnas_lectura = [
            columna for columna in esquema.names
            if _norm(" ".join(str(columna).split())) in objetivos
        ]
        df = (
            pd.read_parquet(
                origen,
                columns=columnas_lectura,
                engine="pyarrow",
            )
            if columnas_lectura
            else pd.DataFrame()
        )
        df.columns = [" ".join(str(columna).split()) for columna in df.columns]
        for columna in df.select_dtypes(include=["object", "string"]).columns:
            df[columna] = df[columna].astype(str).str.strip()
    else:
        df = leer_archivo(nombre, contenido)
        objetivos = {_norm(str(columna)) for columna in columnas_objetivo}
        columnas_lectura = [
            columna for columna in df.columns if _norm(columna) in objetivos
        ]
        df = df.loc[:, columnas_lectura].copy()

    if columnas_unidas is not None:
        for columna in columnas_unidas:
            if columna not in df.columns:
                df[columna] = np.nan
        df = df.reindex(columns=columnas_unidas)
    return df


def _primera_partida_archivo_clase_sat(
    nombre: str, contenido: bytes
) -> float | None:
    extension = Path(nombre).suffix.casefold()
    if extension in {".parquet", ".pqt"}:
        import pyarrow.parquet as pq

        origen = _origen_archivo(contenido)
        esquema = pq.read_schema(origen)
        columna = next(
            (
                nombre_columna for nombre_columna in esquema.names
                if _norm(" ".join(str(nombre_columna).split())) == _norm("Partida")
            ),
            None,
        )
        if columna is None:
            return None
        lector = pq.ParquetFile(origen)
        primer_lote = next(
            lector.iter_batches(columns=[columna], batch_size=1), None
        )
        if primer_lote is None or primer_lote.num_rows == 0:
            return None
        valor = primer_lote.column(0)[0].as_py()
        return a_numero(pd.Series([valor])).iloc[0]

    df = _leer_archivo_clase_sat(nombre, contenido, ("Partida",), ["Partida"])
    if df.empty:
        return None
    columna_partida = buscar_columna(df.columns, "Partida")
    return a_numero(df[columna_partida].iloc[:1]).iloc[0]


def _leer_grupo_columnas_clase_sat(
    partes: list[tuple[str, bytes]], columnas_objetivo
) -> pd.DataFrame:
    columnas_unidas = _unir_columnas_archivos_clase_sat(partes, columnas_objetivo)
    dfs = []
    for nombre, contenido in partes:
        df = _leer_archivo_clase_sat(
            nombre, contenido, columnas_objetivo, columnas_unidas
        )
        log_df(f"Barrido y Visoría | Archivo leído: {nombre}", df)
        dfs.append(df)
        del df
        gc.collect()
    resultado = (
        pd.concat(dfs, ignore_index=True)
        if dfs
        else pd.DataFrame(columns=columnas_unidas)
    )
    del dfs
    _liberar_memoria_arrow()
    log_df("Barrido y Visoría | Encabezados SAT recortados", resultado)
    return resultado


def _resumir_productos_sat(df: pd.DataFrame) -> pd.DataFrame:
    columnas = ["Anio", "Clase", "Monto_MXN", "SubTotal_Neto_MXN", "Monto"]
    if df.empty:
        return pd.DataFrame(columns=columnas)
    resumen = (
        df.groupby(
            ["Anio", "Clase"], as_index=False, sort=True, observed=True
        )[["Monto_MXN", "SubTotal_Neto_MXN"]]
        .sum()
    )
    resumen["Monto"] = resumen["Monto_MXN"]
    resumen["Anio"] = resumen["Anio"].astype("int16")
    resumen["Clase"] = resumen["Clase"].astype("category")
    return resumen.loc[:, columnas]


def _consolidar_resumenes_productos_sat(
    resumenes: list[pd.DataFrame],
) -> pd.DataFrame:
    if not resumenes:
        return _resumir_productos_sat(pd.DataFrame())
    parciales = pd.concat(resumenes, ignore_index=True)
    log_df("Barrido y Visoría | Concatenación de resúmenes por archivo", parciales)
    consolidado = _resumir_productos_sat(parciales)
    log_df("Barrido y Visoría | Resumen consolidado por Clase y año", consolidado)
    return consolidado


def _agregar_atributos(
    destino: dict[str, int], origen: dict, nombres: tuple[str, ...]
) -> None:
    for nombre in nombres:
        destino[nombre] = destino.get(nombre, 0) + int(origen.get(nombre, 0))


def _orden_archivo_sql(rutas: list[str]) -> str:
    casos = " ".join(
        f"WHEN '{ruta.replace(chr(39), chr(39) * 2)}' THEN {indice}"
        for indice, ruta in enumerate(rutas)
    )
    return f"CASE filename {casos} ELSE {len(rutas)} END"


def _sql_clave_sat(expresion: str) -> str:
    sin_decimal = f"regexp_replace(trim(coalesce({expresion}, '')), '\\\\.0$', '')"
    return f"lpad({sin_decimal}, 8, '0')"


def _sql_texto_normalizado(expresion: str) -> str:
    return (
        f"lower(translate(trim(coalesce({expresion}, '')), "
        "'áéíóúüñÁÉÍÓÚÜÑ', 'aeiouunAEIOUUN'))"
    )


def _sql_numero_opcional(expresion: str) -> str:
    numero = number_expression(expresion)
    return f"CASE WHEN isfinite({numero}) THEN {numero} ELSE 0.0 END"


def _emitidos_productos_parquet(
    rutas_productos: list[str], rutas_encabezados: list[str]
) -> pd.DataFrame:
    """Cruza y resume productos emitidos dentro de DuckDB."""
    with duckdb_session() as conexion:
        columnas_productos = parquet_schema(conexion, rutas_productos)
        columnas_encabezados = parquet_schema(conexion, rutas_encabezados)

        p_clave = column_expression(columnas_productos, ("Clave SAT", "Clave"))
        p_fecha = column_expression(columnas_productos, ("Fecha",))
        p_importe = column_expression(columnas_productos, ("Importe",))
        p_uuid = column_expression(columnas_productos, ("UUID CFDI Emitido",))
        h_uuid = column_expression(columnas_encabezados, ("UUID",))
        h_estatus = column_expression(columnas_encabezados, ("Estatus",))
        h_tipo = column_expression(
            columnas_encabezados,
            ("Tipo Documento", "Tipo de Documento", "Tipo de Comprobante"),
        )
        requeridas = (
            (p_clave, "Clave"),
            (p_fecha, "Fecha"),
            (p_importe, "Importe"),
            (p_uuid, "UUID CFDI Emitido"),
            (h_uuid, "UUID"),
            (h_estatus, "Estatus"),
            (h_tipo, "Tipo Documento"),
        )
        faltantes = [nombre for expresion, nombre in requeridas if expresion == "NULL"]
        if faltantes:
            raise KeyError(
                "Faltan columnas requeridas para el resumen de productos emitidos: "
                + ", ".join(faltantes)
            )

        p_descuento = column_expression(columnas_productos, ("Descuento",))
        p_moneda = column_expression(columnas_productos, ("Moneda",), "''")
        p_tc = number_expression(
            column_expression(columnas_productos, ("Tipo de Cambio",))
        )
        p_tc_dof = number_expression(
            column_expression(columnas_productos, ("Tipo de Cambio DOF",))
        )
        p_tras = _sql_numero_opcional(
            column_expression(columnas_productos, ("Impuestos Trasladados",))
        )
        p_ret = _sql_numero_opcional(
            column_expression(columnas_productos, ("Impuestos Retenidos",))
        )
        p_local_tras = _sql_numero_opcional(
            column_expression(columnas_productos, ("Importe Local Trasladado",))
        )
        p_local_ret = _sql_numero_opcional(
            column_expression(columnas_productos, ("Importe Local Retenido",))
        )
        h_tc = number_expression(
            column_expression(columnas_encabezados, ("Tipo de Cambio",))
        )
        p_fecha_sql = date_expression(p_fecha)
        p_clave_sql = _sql_clave_sat(p_clave)
        p_uuid_sql = uuid_expression(p_uuid)
        h_uuid_sql = uuid_expression(h_uuid)
        estatus_sql = _sql_texto_normalizado("h.estatus")
        tipo_sql = _sql_texto_normalizado("h.tipo")
        moneda_sql = f"upper(trim(coalesce({p_moneda}, '')))"
        factor_sql = (
            f"CASE WHEN {moneda_sql} IN "
            "('', 'NAN', 'NONE', 'NULL', '<NA>', 'MXN', 'PESO', 'PESOS', "
            "'PESO MEXICANO', 'PESOS MEXICANOS') THEN 1.0 "
            "WHEN isfinite(p.tc_producto) AND p.tc_producto > 0 "
            "THEN p.tc_producto "
            f"WHEN isfinite(h.tc_header) AND h.tc_header > 0 THEN h.tc_header "
            "WHEN isfinite(p.tc_dof) AND p.tc_dof > 0 THEN p.tc_dof "
            "ELSE NULL END"
        )
        usa_tc_dof_sql = (
            f"{moneda_sql} NOT IN "
            "('', 'NAN', 'NONE', 'NULL', '<NA>', 'MXN', 'PESO', 'PESOS', "
            "'PESO MEXICANO', 'PESOS MEXICANOS') "
            "AND NOT (isfinite(p.tc_producto) AND p.tc_producto > 0) "
            "AND NOT (isfinite(h.tc_header) AND h.tc_header > 0) "
            "AND isfinite(p.tc_dof) AND p.tc_dof > 0"
        )
        filtro_claves_divisas_sql = "clase IN (" + ", ".join(
            f"'{clave}'" for clave in CLAVES_DIVISAS_EXCLUIR
        ) + ")"
        consulta_base = f"""
            WITH p_raw AS (
                SELECT
                    {p_uuid_sql} AS uuid,
                    {p_clave_sql} AS clase,
                    {p_fecha_sql} AS fecha,
                    {number_expression(p_importe)} AS importe,
                    {_sql_numero_opcional(p_descuento)} AS descuento,
                    {moneda_sql} AS moneda,
                    {p_tc} AS tc_producto,
                    {p_tc_dof} AS tc_dof,
                    {p_tras} AS impuestos_tras,
                    {p_ret} AS impuestos_ret,
                    {p_local_tras} AS local_tras,
                    {p_local_ret} AS local_ret,
                    {_orden_archivo_sql(rutas_productos)} AS archivo_orden,
                    file_row_number AS fila_orden
                FROM {parquet_scan_sql(include_file_order=True)}
            ),
            p AS (
                SELECT *,
                    ({filtro_claves_divisas_sql}) AS es_clave_divisa,
                    CASE WHEN uuid <> '' THEN
                        max(CASE WHEN ({filtro_claves_divisas_sql})
                            THEN 1 ELSE 0 END) OVER (PARTITION BY uuid) > 0
                        ELSE ({filtro_claves_divisas_sql})
                    END AS documento_divisa
                FROM p_raw
            ),
            h_raw AS (
                SELECT
                    {h_uuid_sql} AS uuid,
                    trim(coalesce({h_estatus}, '')) AS estatus,
                    trim(coalesce({h_tipo}, '')) AS tipo,
                    {h_tc} AS tc_header,
                    {_orden_archivo_sql(rutas_encabezados)} AS archivo_orden,
                    file_row_number AS fila_orden
                FROM {parquet_scan_sql(include_file_order=True)}
            ),
            h_ranked AS (
                SELECT *, row_number() OVER (
                    PARTITION BY uuid ORDER BY archivo_orden, fila_orden
                ) AS orden_uuid
                FROM h_raw
                WHERE uuid <> ''
            ),
            h AS (
                SELECT * EXCLUDE (orden_uuid) FROM h_ranked WHERE orden_uuid = 1
            ),
            cruzado AS (
                SELECT
                    p.*,
                    h.uuid IS NOT NULL AS tiene_cruce,
                    h.estatus,
                    h.tipo,
                    h.tc_header,
                    {estatus_sql} IN ('activo', 'vigente') AS estatus_valido,
                    {tipo_sql} IN ('factura', 'ingreso', 'i') AS tipo_valido,
                    {factor_sql} AS factor,
                    ({usa_tc_dof_sql}) AS usa_tc_dof
                FROM p
                LEFT JOIN h ON p.uuid = h.uuid
            ),
            admisibles AS (
                SELECT * FROM cruzado
                WHERE tiene_cruce AND estatus_valido AND tipo_valido
            ),
            candidatos AS (
                SELECT *,
                    row_number() OVER (
                        PARTITION BY uuid ORDER BY archivo_orden, fila_orden
                    ) = 1 AS primera_partida
                FROM admisibles
                WHERE fecha IS NOT NULL
                    AND importe IS NOT NULL AND isfinite(importe)
                    AND regexp_matches(clase, '^[0-9]{{8}}$')
                    AND factor IS NOT NULL AND isfinite(factor)
                    AND NOT documento_divisa
            ),
            validos AS (
                SELECT
                    year(fecha)::INTEGER AS anio,
                    clase,
                    (importe - descuento) * factor AS subtotal_mxn,
                    (impuestos_tras + CASE WHEN primera_partida THEN local_tras ELSE 0.0 END)
                        * factor AS impuestos_tras_mxn,
                    (impuestos_ret + CASE WHEN primera_partida THEN local_ret ELSE 0.0 END)
                        * factor AS impuestos_ret_mxn,
                    usa_tc_dof
                FROM candidatos
            )
        """
        parametros = [rutas_productos, rutas_encabezados]
        filas = conexion.execute(
            consulta_base
            + """
            SELECT
                anio AS Anio,
                clase AS Clase,
                sum(subtotal_mxn) AS SubTotal_Neto_MXN,
                sum(subtotal_mxn + impuestos_tras_mxn - impuestos_ret_mxn)
                    AS Monto_MXN,
                sum(subtotal_mxn + impuestos_tras_mxn - impuestos_ret_mxn)
                    AS Monto
            FROM validos
            GROUP BY anio, clase
            ORDER BY anio, clase
            """,
            parametros,
        ).fetchdf()
        metricas = conexion.execute(
            consulta_base
            + """
            SELECT
                count(*) FILTER (WHERE es_clave_divisa) AS filas_divisas,
                count(DISTINCT CASE WHEN documento_divisa AND uuid <> ''
                    THEN uuid END) AS comprobantes_divisas,
                count(*) FILTER (WHERE NOT tiene_cruce) AS filas_sin_cruce,
                count(*) FILTER (WHERE tiene_cruce AND NOT tipo_valido)
                    AS filas_ncr_excluidas,
                count(*) FILTER (WHERE tiene_cruce AND NOT estatus_valido)
                    AS filas_cancelados_excluidas,
                count(*) FILTER (
                    WHERE tiene_cruce AND estatus_valido AND tipo_valido
                        AND factor IS NULL
                ) AS filas_sin_tipo_cambio,
                count(*) FILTER (
                    WHERE tiene_cruce AND estatus_valido AND tipo_valido
                        AND factor IS NOT NULL AND isfinite(factor)
                        AND (
                            fecha IS NULL OR importe IS NULL OR NOT isfinite(importe)
                            OR NOT regexp_matches(clase, '^[0-9]{8}$')
                        )
                ) AS filas_descartadas
            FROM cruzado
            """,
            parametros,
        ).fetchone()
        filas_tc_dof = conexion.execute(
            consulta_base
            + "SELECT count(*) FROM validos WHERE usa_tc_dof",
            parametros,
        ).fetchone()[0]

    columnas = ["Anio", "Clase", "Monto_MXN", "SubTotal_Neto_MXN", "Monto"]
    if filas.empty:
        filas = pd.DataFrame(columns=columnas)
    else:
        filas["Anio"] = filas["Anio"].astype("int16")
        filas["Clase"] = filas["Clase"].astype("category")
        filas = filas.loc[:, columnas]
    filas.attrs.update({
        "filas_divisas_excluidas": int(metricas[0]),
        "comprobantes_divisas_excluidos": int(metricas[1]),
        "filas_sin_cruce": int(metricas[2]),
        "filas_ncr_excluidas": int(metricas[3]),
        "filas_cancelados_excluidas": int(metricas[4]),
        "filas_descartadas": int(metricas[6]),
        "filas_sin_tipo_cambio": int(metricas[5]),
        "filas_tc_dof": int(filas_tc_dof),
    })
    log_paso("Barrido y Visoría | Productos emitidos procesados | Motor DuckDB")
    log_df("Barrido y Visoría | Resumen emitidos DuckDB", filas)
    return filas


@st.cache_data(show_spinner="Leyendo los productos emitidos…", max_entries=4, ttl=600)
def _emitidos_productos_resumen_cache(
    _nombre: str,
    _contenido,
    _nombre_encabezados: str,
    _contenido_encabezados,
    file_hash: str,
    version: str,
) -> pd.DataFrame:
    rutas_productos = parquet_paths(_partes_archivo_clase_sat(_nombre, _contenido))
    rutas_encabezados = parquet_paths(
        _partes_archivo_clase_sat(_nombre_encabezados, _contenido_encabezados)
    )
    if rutas_productos is not None and rutas_encabezados is not None:
        return _emitidos_productos_parquet(rutas_productos, rutas_encabezados)

    log_paso("Barrido y Visoría | Productos emitidos | Motor Pandas")
    productos = _partes_archivo_clase_sat(_nombre, _contenido)
    encabezados_partes = _partes_archivo_clase_sat(
        _nombre_encabezados, _contenido_encabezados
    )
    columnas_productos = _unir_columnas_archivos_clase_sat(
        productos, _COLUMNAS_EMITIDOS_PRODUCTOS_SAT
    )
    encabezados = _leer_grupo_columnas_clase_sat(
        encabezados_partes, _COLUMNAS_ENCABEZADOS_CLASE_SAT
    )
    resumenes = []
    uuids_locales_procesados: set[str] = set()
    atributos: dict[str, int] = {}
    for nombre, contenido in productos:
        df = _leer_archivo_clase_sat(
            nombre,
            contenido,
            _COLUMNAS_EMITIDOS_PRODUCTOS_SAT,
            columnas_productos,
        )
        log_df(f"Barrido y Visoría | Productos emitidos cargados: {nombre}", df)
        if df.empty:
            del df
            _liberar_memoria_arrow()
            continue
        procesado = emitidos_productos_sat(
            df,
            encabezados,
            uuids_locales_procesados=uuids_locales_procesados,
            incluir_detalle=False,
            solo_resumen=True,
        )
        resumenes.append(procesado)
        _agregar_atributos(atributos, procesado.attrs, _ATRIBUTOS_RESUMEN_EMITIDOS)
        del procesado, df
        _liberar_memoria_arrow()
    resultado = _consolidar_resumenes_productos_sat(resumenes)
    resultado.attrs.update(atributos)
    return resultado


def _egresos_productos_parquet(
    rutas_productos: list[str], rutas_encabezados: list[str]
) -> pd.DataFrame | None:
    """Cruza por UUID y agrega productos recibidos sin materializar el lote en Pandas."""
    with duckdb_session() as conexion:
        columnas_productos = parquet_schema(conexion, rutas_productos)
        columnas_encabezados = parquet_schema(conexion, rutas_encabezados)
        p_uuid = column_expression(
            columnas_productos, ("UUID CFDI Recibido",)
        )
        if p_uuid == "NULL":
            return None

        p_clave = column_expression(columnas_productos, ("Codigo SAT", "Clave"))
        p_fecha = column_expression(
            columnas_productos,
            ("Fecha y Hora", "Fecha de Emision", "Fecha Emision", "Fecha"),
        )
        p_importe = column_expression(columnas_productos, ("Importe",))
        h_uuid = column_expression(columnas_encabezados, ("UUID",))
        h_estatus = column_expression(columnas_encabezados, ("Estatus",))
        h_tipo = column_expression(
            columnas_encabezados,
            ("Tipo Documento", "Tipo de Documento", "Tipo de Comprobante"),
        )
        requeridas = (
            (p_clave, "Codigo SAT o Clave"),
            (p_fecha, "Fecha"),
            (p_importe, "Importe"),
            (column_expression(columnas_productos, ("Impuestos Trasladados",)),
             "Impuestos Trasladados"),
            (column_expression(columnas_productos, ("Impuestos Retenidos",)),
             "Impuestos Retenidos"),
            (h_uuid, "UUID"),
            (h_estatus, "Estatus"),
            (h_tipo, "Tipo Documento"),
        )
        faltantes = [nombre for expresion, nombre in requeridas if expresion == "NULL"]
        if faltantes:
            raise KeyError("Faltan columnas requeridas: " + ", ".join(faltantes))

        p_moneda = column_expression(columnas_productos, ("Moneda",), "''")
        p_tc = number_expression(
            column_expression(columnas_productos, ("Tipo de Cambio",))
        )
        p_tc_dof = number_expression(
            column_expression(columnas_productos, ("Tipo de Cambio DOF",))
        )
        p_descuento = _sql_numero_opcional(
            column_expression(columnas_productos, ("Descuento",))
        )
        p_tras = _sql_numero_opcional(
            column_expression(columnas_productos, ("Impuestos Trasladados",))
        )
        p_ret = _sql_numero_opcional(
            column_expression(columnas_productos, ("Impuestos Retenidos",))
        )
        p_local_tras = _sql_numero_opcional(
            column_expression(columnas_productos, ("Importe Local Trasladado",))
        )
        p_local_ret = _sql_numero_opcional(
            column_expression(columnas_productos, ("Importe Local Retenido",))
        )
        h_tc = number_expression(
            column_expression(columnas_encabezados, ("Tipo de Cambio",))
        )
        p_uuid_sql = uuid_expression(p_uuid)
        h_uuid_sql = uuid_expression(h_uuid)
        clave_sql = _sql_clave_sat(p_clave)
        fecha_sql = date_expression(p_fecha)
        moneda_sql = f"upper(trim(coalesce({p_moneda}, '')))"
        status_sql = _sql_texto_normalizado("h.estatus")
        tipo_sql = _sql_texto_normalizado("h.tipo")
        factor_sql = (
            f"CASE WHEN {moneda_sql} IN "
            "('', 'NAN', 'NONE', 'NULL', '<NA>', 'MXN', 'PESO', 'PESOS', "
            "'PESO MEXICANO', 'PESOS MEXICANOS') THEN 1.0 "
            "WHEN isfinite(p.tc_producto) AND p.tc_producto > 0 "
            "THEN p.tc_producto "
            f"WHEN isfinite(h.tc_header) AND h.tc_header > 0 THEN h.tc_header "
            "WHEN isfinite(p.tc_dof) AND p.tc_dof > 0 THEN p.tc_dof "
            "ELSE NULL END"
        )
        usa_tc_dof_sql = (
            f"{moneda_sql} NOT IN "
            "('', 'NAN', 'NONE', 'NULL', '<NA>', 'MXN', 'PESO', 'PESOS', "
            "'PESO MEXICANO', 'PESOS MEXICANOS') "
            "AND NOT (isfinite(p.tc_producto) AND p.tc_producto > 0) "
            "AND NOT (isfinite(h.tc_header) AND h.tc_header > 0) "
            "AND isfinite(p.tc_dof) AND p.tc_dof > 0"
        )
        filtro_claves_divisas_sql = "clase IN (" + ", ".join(
            f"'{clave}'" for clave in CLAVES_DIVISAS_EXCLUIR
        ) + ")"
        consulta_base = f"""
            WITH p AS (
                SELECT
                    {p_uuid_sql} AS uuid,
                    {clave_sql} AS clase,
                    {fecha_sql} AS fecha,
                    {number_expression(p_importe)} AS importe,
                    {p_descuento} AS descuento,
                    {moneda_sql} AS moneda,
                    {p_tc} AS tc_producto,
                    {p_tc_dof} AS tc_dof,
                    {p_tras} AS impuestos_tras,
                    {p_ret} AS impuestos_ret,
                    {p_local_tras} AS local_tras,
                    {p_local_ret} AS local_ret,
                    {_orden_archivo_sql(rutas_productos)} AS archivo_orden,
                    file_row_number AS fila_orden
                FROM {parquet_scan_sql(include_file_order=True)}
            ),
            h_raw AS (
                SELECT
                    {h_uuid_sql} AS uuid,
                    trim(coalesce({h_estatus}, '')) AS estatus,
                    trim(coalesce({h_tipo}, '')) AS tipo,
                    {h_tc} AS tc_header,
                    {_orden_archivo_sql(rutas_encabezados)} AS archivo_orden,
                    file_row_number AS fila_orden
                FROM {parquet_scan_sql(include_file_order=True)}
            ),
            h_ranked AS (
                SELECT *, row_number() OVER (
                    PARTITION BY uuid ORDER BY archivo_orden, fila_orden
                ) AS orden_uuid
                FROM h_raw
                WHERE uuid <> ''
            ),
            h AS (
                SELECT * EXCLUDE (orden_uuid) FROM h_ranked WHERE orden_uuid = 1
            ),
            p_local AS (
                SELECT *,
                    ({filtro_claves_divisas_sql}) AS es_clave_divisa,
                    CASE WHEN uuid <> '' THEN
                        max(CASE WHEN ({filtro_claves_divisas_sql})
                            THEN 1 ELSE 0 END) OVER (PARTITION BY uuid) > 0
                        ELSE ({filtro_claves_divisas_sql})
                    END AS documento_divisa
                FROM p
            ),
            locales_rankeados AS (
                SELECT uuid, archivo_orden, fila_orden,
                    row_number() OVER (
                        PARTITION BY uuid ORDER BY archivo_orden, fila_orden
                    ) AS orden_local
                FROM p_local
                WHERE regexp_matches(clase, '^[0-9]{{8}}$')
                    AND fecha IS NOT NULL
                    AND importe IS NOT NULL AND isfinite(importe)
                    AND NOT documento_divisa
                    AND uuid <> ''
            ),
            cruzado AS (
                SELECT
                    p.*,
                    h.uuid IS NOT NULL AS tiene_cruce,
                    h.estatus,
                    h.tipo,
                    h.tc_header,
                    {status_sql} AS estatus_norm,
                    {tipo_sql} AS tipo_norm,
                    {factor_sql} AS factor,
                    ({usa_tc_dof_sql}) AS usa_tc_dof,
                    CASE WHEN l.orden_local = 1
                        THEN local_tras ELSE 0.0 END AS local_tras_dedup,
                    CASE WHEN l.orden_local = 1
                        THEN local_ret ELSE 0.0 END AS local_ret_dedup,
                    (p.uuid <> '') AS documento_valido
                FROM p_local p
                LEFT JOIN locales_rankeados l
                    ON p.uuid = l.uuid
                    AND p.archivo_orden = l.archivo_orden
                    AND p.fila_orden = l.fila_orden
                LEFT JOIN h ON p.uuid = h.uuid
            ),
            clasificado AS (
                SELECT *,
                    tiene_cruce
                        AND estatus_norm IN ('activo', 'vigente')
                        AND tipo_norm IN ('factura', 'ingreso', 'i')
                        AS documento_admisible,
                    tiene_cruce AND (
                        tipo_norm = 'e'
                        OR contains(tipo_norm, 'egreso')
                        OR contains(tipo_norm, 'ncr')
                        OR contains(tipo_norm, 'nota de credito')
                        OR contains(tipo_norm, 'nota credito')
                    ) AS es_ncr,
                    tiene_cruce AND contains(estatus_norm, 'cancel')
                        AS es_cancelado
                FROM cruzado
            ),
            preparados AS (
                SELECT *,
                    (
                        regexp_matches(clase, '^[0-9]{{8}}$')
                        AND fecha IS NOT NULL
                        AND importe IS NOT NULL AND isfinite(importe)
                        AND factor IS NOT NULL AND isfinite(factor)
                    ) AS base_valida
                FROM clasificado
            ),
            validos AS (
                SELECT
                    year(fecha)::INTEGER AS anio,
                    clase,
                    (importe - descuento) * factor AS subtotal_mxn,
                    (impuestos_tras + local_tras_dedup) * factor
                        AS impuestos_tras_mxn,
                    (impuestos_ret + local_ret_dedup) * factor
                        AS impuestos_ret_mxn,
                    usa_tc_dof
                FROM preparados
                WHERE documento_admisible AND NOT documento_divisa AND base_valida
            )
        """
        parametros = [rutas_productos, rutas_encabezados]
        resumen = conexion.execute(
            consulta_base
            + """
            SELECT
                anio AS Anio,
                clase AS Clase,
                sum(subtotal_mxn + impuestos_tras_mxn - impuestos_ret_mxn)
                    AS Monto_MXN,
                sum(subtotal_mxn) AS SubTotal_Neto_MXN,
                sum(subtotal_mxn + impuestos_tras_mxn - impuestos_ret_mxn)
                    AS Monto
            FROM validos
            GROUP BY anio, clase
            ORDER BY anio, clase
            """,
            parametros,
        ).fetchdf()
        metricas = conexion.execute(
            consulta_base
            + """
            SELECT
                count(*) FILTER (WHERE es_clave_divisa) AS filas_divisas,
                count(*) FILTER (WHERE tiene_cruce AND es_ncr)
                    AS filas_ncr,
                count(DISTINCT CASE WHEN tiene_cruce AND es_ncr AND documento_valido
                    THEN uuid END) AS comprobantes_ncr,
                count(*) FILTER (WHERE es_cancelado) AS filas_cancelados,
                count(DISTINCT CASE WHEN es_cancelado AND documento_valido
                    THEN uuid END) AS comprobantes_cancelados,
                count(*) FILTER (WHERE NOT tiene_cruce) AS filas_sin_cruce,
                count(DISTINCT CASE WHEN NOT tiene_cruce AND documento_valido
                    THEN uuid END) AS comprobantes_sin_cruce,
                count(*) FILTER (
                    WHERE documento_admisible AND NOT documento_divisa AND factor IS NULL
                ) AS filas_sin_tc,
                count(*) FILTER (
                    WHERE documento_admisible AND NOT documento_divisa
                        AND base_valida AND usa_tc_dof
                ) AS filas_tc_dof,
                count(*) FILTER (
                    WHERE documento_admisible AND NOT documento_divisa
                        AND factor IS NOT NULL AND isfinite(factor)
                        AND NOT base_valida
                ) AS filas_descartadas,
                count(DISTINCT CASE WHEN documento_divisa AND documento_valido
                    THEN uuid END) AS comprobantes_divisas
            FROM preparados
            """,
            parametros,
        ).fetchone()

    columnas = ["Anio", "Clase", "Monto_MXN", "SubTotal_Neto_MXN", "Monto"]
    if resumen.empty:
        resumen = pd.DataFrame(columns=columnas)
    else:
        resumen["Anio"] = resumen["Anio"].astype("int16")
        resumen["Clase"] = resumen["Clase"].astype("category")
        resumen = resumen.loc[:, columnas]
    resumen.attrs.update({
        "modo_cruce": "UUID CFDI Recibido",
        "filas_divisas_excluidas": int(metricas[0]),
        "comprobantes_divisas_excluidos": int(metricas[10]),
        "filas_ncr_excluidas": int(metricas[1]),
        "comprobantes_ncr_excluidos": int(metricas[2]),
        "filas_cancelados_excluidas": int(metricas[3]),
        "comprobantes_cancelados_excluidos": int(metricas[4]),
        "filas_sin_cruce": int(metricas[5]),
        "comprobantes_sin_cruce": int(metricas[6]),
        "filas_sin_tipo_cambio": int(metricas[7]),
        "filas_tc_dof": int(metricas[8]),
        "filas_descartadas": int(metricas[9]),
    })
    log_paso("Barrido y Visoría | Productos recibidos procesados | Motor DuckDB")
    log_df("Barrido y Visoría | Resumen recibidos DuckDB", resumen)
    return resumen


def _egresos_productos_por_lotes(
    nombre: str,
    contenido,
    nombre_encabezados: str,
    contenido_encabezados,
) -> pd.DataFrame:
    productos = _partes_archivo_clase_sat(nombre, contenido)
    encabezados_partes = _partes_archivo_clase_sat(
        nombre_encabezados, contenido_encabezados
    )
    columnas_disponibles = _unir_columnas_archivos_clase_sat(
        productos, _COLUMNAS_EGRESOS_PRODUCTOS_PARTIDA
    )
    uuid_columna = buscar_columna(columnas_disponibles, "UUID CFDI Recibido")
    modo_uuid = uuid_columna is not None
    columnas_productos_objetivo = (
        _COLUMNAS_EGRESOS_PRODUCTOS_UUID
        if modo_uuid
        else _COLUMNAS_EGRESOS_PRODUCTOS_PARTIDA
    )
    columnas_productos = _unir_columnas_archivos_clase_sat(
        productos, columnas_productos_objetivo
    )
    columnas_encabezado_objetivo = (
        _COLUMNAS_ENCABEZADOS_CLASE_SAT
        if modo_uuid
        else _COLUMNAS_ENCABEZADOS_PARTIDA
    )
    encabezados = _leer_grupo_columnas_clase_sat(
        encabezados_partes, columnas_encabezado_objetivo
    )

    if not modo_uuid:
        archivos_con_partida_inicial = True
        for nombre_parte, contenido_parte in productos:
            primer_valor = _primera_partida_archivo_clase_sat(
                nombre_parte, contenido_parte
            )
            if primer_valor is not None and primer_valor != 1:
                archivos_con_partida_inicial = False
                break
        if not archivos_con_partida_inicial:
            dfs = []
            for nombre_parte, contenido_parte in productos:
                df = _leer_archivo_clase_sat(
                    nombre_parte,
                    contenido_parte,
                    columnas_productos_objetivo,
                    columnas_productos,
                )
                log_df(
                    f"Barrido y Visoría | Productos recibidos cargados: {nombre_parte}",
                    df,
                )
                dfs.append(df)
                del df
            productos_completos = (
                pd.concat(dfs, ignore_index=True)
                if dfs
                else pd.DataFrame(columns=columnas_productos)
            )
            log_df(
                "Barrido y Visoría | Productos recibidos recortados para "
                "continuidad de Partida",
                productos_completos,
            )
            resultado = egresos_productos_sat(
                productos_completos, encabezados, solo_resumen=True
            )
            del productos_completos, dfs
            _liberar_memoria_arrow()
            return resultado

    bloques: list[dict] = []
    bloques_por_archivo: list[int] = []
    encabezados_para_cruce = None
    block_id_offset = 0
    if modo_uuid:
        bloques_por_archivo = [0] * len(productos)
    else:
        for nombre_parte, contenido_parte in productos:
            df = _leer_archivo_clase_sat(
                nombre_parte,
                contenido_parte,
                columnas_productos_objetivo,
                columnas_productos,
            )
            log_df(
                f"Barrido y Visoría | Productos recibidos cargados: {nombre_parte}",
                df,
            )
            if df.empty:
                bloques_por_archivo.append(0)
                del df
                _liberar_memoria_arrow()
                continue
            preprocesados = egresos_productos_sat(
                df,
                encabezados,
                block_id_offset=block_id_offset,
                solo_bloques=True,
            )
            bloques_archivo, encabezados_archivo = preprocesados
            bloques.extend(bloques_archivo)
            bloques_por_archivo.append(len(bloques_archivo))
            block_id_offset += len(bloques_archivo)
            encabezados_para_cruce = encabezados_archivo
            del preprocesados, bloques_archivo, encabezados_archivo, df
            _liberar_memoria_arrow()

    asignaciones_bloques = (
        _emparejar_bloques_egresos(bloques, encabezados_para_cruce)
        if not modo_uuid and encabezados_para_cruce is not None
        else None
    )
    del bloques, encabezados_para_cruce
    _liberar_memoria_arrow()
    resumenes = []
    atributos: dict[str, int] = {}
    uuids_locales_procesados: set[str] = set()
    conteos_documentos: dict[str, set[str]] = {}
    block_id_offset = 0
    for (nombre_parte, contenido_parte), cantidad_bloques in zip(
        productos, bloques_por_archivo
    ):
        df = _leer_archivo_clase_sat(
            nombre_parte,
            contenido_parte,
            columnas_productos_objetivo,
            columnas_productos,
        )
        log_df(f"Barrido y Visoría | Productos recibidos cargados: {nombre_parte}", df)
        if df.empty:
            block_id_offset += cantidad_bloques
            del df
            _liberar_memoria_arrow()
            continue
        procesado = egresos_productos_sat(
            df,
            encabezados,
            uuids_locales_procesados=uuids_locales_procesados,
            conteos_documentos=conteos_documentos,
            block_id_offset=block_id_offset,
            asignaciones_bloques=asignaciones_bloques,
            solo_resumen=True,
        )
        resumenes.append(procesado)
        _agregar_atributos(atributos, procesado.attrs, _ATRIBUTOS_RESUMEN_EGRESOS)
        atributos["modo_cruce"] = procesado.attrs.get("modo_cruce")
        block_id_offset += cantidad_bloques
        del procesado, df
        _liberar_memoria_arrow()
    resultado = _consolidar_resumenes_productos_sat(resumenes)
    resultado.attrs.update(atributos)
    return resultado


@st.cache_data(show_spinner="Procesando productos recibidos…", max_entries=4, ttl=600)
def _egresos_productos_resumen_cache(
    _nombre: str,
    _contenido,
    _nombre_encabezados: str,
    _contenido_encabezados,
    file_hash: str,
    version: str,
) -> pd.DataFrame:
    rutas_productos = parquet_paths(_partes_archivo_clase_sat(_nombre, _contenido))
    rutas_encabezados = parquet_paths(
        _partes_archivo_clase_sat(_nombre_encabezados, _contenido_encabezados)
    )
    if rutas_productos is not None and rutas_encabezados is not None:
        resultado_duckdb = _egresos_productos_parquet(
            rutas_productos, rutas_encabezados
        )
        if resultado_duckdb is not None:
            return resultado_duckdb

    log_paso("Barrido y Visoría | Productos recibidos | Motor Pandas")
    return _egresos_productos_por_lotes(
        _nombre, _contenido, _nombre_encabezados, _contenido_encabezados
    )


def _egresos_productos_cache(
    nombre: str,
    contenido,
    nombre_encabezados: str,
    contenido_encabezados,
    version: str,
) -> pd.DataFrame:
    archivos, file_hash = _preparar_archivos_cache(
        (nombre, contenido),
        (nombre_encabezados, contenido_encabezados),
    )
    (nombre_productos, contenido_productos), (
        nombre_base, contenido_base
    ) = archivos
    return _egresos_productos_resumen_cache(
        nombre_productos,
        contenido_productos,
        nombre_base,
        contenido_base,
        file_hash,
        version,
    )


def _clasificar_base_clase_sat(
    nombre: str, contenido: ContenidoArchivo, version: str
) -> str | None:
    contenido_cacheable = _bytes_cacheables(contenido)
    file_hash = (
        contenido_cacheable.file_hash
        if isinstance(contenido_cacheable, _ContenidoEnDisco)
        else hashlib.sha256(contenido_cacheable).hexdigest()
    )
    return _clasificar_base_clase_sat_cache(
        nombre, contenido_cacheable, file_hash, version
    )


@st.cache_data(show_spinner=False, max_entries=8, ttl=600)
def _clasificar_base_clase_sat_cache(
    _nombre: str, _contenido: ContenidoArchivo, file_hash: str, version: str
) -> str | None:
    columnas = {
        _norm(str(columna))
        for columna in _columnas_archivo_clase_sat(_nombre, _contenido)
    }
    es_encabezados = (
        {"uuid", "estatus"}.issubset(columnas)
        and bool({"total", "total mxn tc"} & columnas)
        and bool({"tipo documento", "tipo de documento", "tipo de comprobante"} & columnas)
    )
    es_emitidos = (
        "uuid cfdi emitido" in columnas
        and "fecha" in columnas
        and "importe" in columnas
        and bool({"clave", "clave sat"} & columnas)
    )
    es_egresos = (
        bool({"codigo sat", "clave"} & columnas)
        and {
            "fecha", "importe",
            "impuestos trasladados", "impuestos retenidos",
        }.issubset(columnas)
    )
    if es_encabezados:
        return "encabezados"
    if es_emitidos:
        return "emitidos"
    if es_egresos:
        return "egresos"
    return None


_emitidos_productos_cache.clear = _emitidos_productos_resumen_cache.clear
_egresos_productos_cache.clear = _egresos_productos_resumen_cache.clear
_clasificar_base_clase_sat.clear = _clasificar_base_clase_sat_cache.clear


@st.cache_data(show_spinner="Leyendo el catálogo oficial del SAT…", max_entries=1)
def _leer_catalogo_sat(ruta: str, firma: int, version: str) -> dict:
    """Hoja `c_ClaveProdServ` (encabezado en la fila 5: `skiprows=4`) -> {'claves': {clave_8: Descripción}, 'archivo': nombre}. `firma` (fecha de modificación del archivo) invalida la
    caché si se reemplaza el catálogo. KeyError si la hoja no trae las columnas esperadas."""
    df = _leer_excel_seguro(
        ruta, sheet_name="c_ClaveProdServ", skiprows=4, dtype=str
    )
    col_clave, col_desc = buscar_columna(df.columns, "c_ClaveProdServ"), buscar_columna(df.columns, "Descripcion")
    if col_clave is None or col_desc is None:
        raise KeyError(f"La hoja c_ClaveProdServ no trae las columnas c_ClaveProdServ y Descripción. Columnas encontradas: {list(df.columns)}")
    claves = _normalizar_clave_sat(df[col_clave])
    valida = claves.str.fullmatch(r"\d{8}")
    return {"claves": dict(zip(claves[valida], df.loc[valida, col_desc].fillna("").astype(str).str.strip())), "archivo": Path(ruta).name}



def _ruta_catalogo_sat() -> Path | None:
    """Busca el catálogo SAT primero en `data/` y luego en la raíz y carpeta del módulo."""
    base = Path(__file__).resolve().parent
    carpetas = (base.parent / "data", base.parent, base)
    nombres = ("catCFDI.xls", "catCFDI.xlsx")
    for nombre in nombres:
        for carpeta in carpetas:
            ruta = carpeta / nombre
            if ruta.is_file():
                return ruta
    for carpeta in carpetas:
        otros = sorted((p for p in carpeta.glob("catCFDI*.xls*") if p.is_file()), key=lambda p: p.name, reverse=True)
        if otros:
            return otros[0]
    return None

def cargar_catalogo_sat() -> dict | None:
    """Catálogo SAT de la carpeta del proyecto (en caché); None si no está o no se puede leer."""
    ruta = _ruta_catalogo_sat()
    if ruta is None:
        return None
    try:
        return _leer_catalogo_sat(str(ruta), ruta.stat().st_mtime_ns, CODIGO_VERSION)
    except (KeyError, ValueError, OSError):
        return None

def descripciones_clase_sat(d: pd.DataFrame, catalogo: dict | None) -> dict[str, str]:
    if d.empty or "Clase" not in d.columns:
        return {}
    claves = (catalogo or {}).get("claves", {})
    salida = {}
    for clave in d["Clase"].dropna().astype(str).unique():
        clave_8 = clave.strip().zfill(8)
        if clave_8 == CLASE_GENERICA_SAT:
            salida[clave] = ETIQUETA_CLAVE_GENERICA
        else:
            salida[clave] = claves.get(clave_8, "Sin catálogo")
    return salida

def actividades_declaradas_csf(actividades) -> list[tuple[str, float]]:
    """[(actividad, porcentaje)] de la tabla de la Constancia (DataFrame con `Actividad Económica` y `Porcentaje (%)`, o None), de mayor a menor porcentaje. Se omiten los renglones sin
    actividad, sin porcentaje legible o con 0%."""
    filas = []
    if actividades is not None:
        for _, r in actividades.iterrows():
            v = r.get("Actividad Económica")
            nombre = "" if v is None or pd.isna(v) else str(v).strip()
            pct = pd.to_numeric(r.get("Porcentaje (%)"), errors="coerce")
            if nombre and pd.notna(pct) and pct > 0:
                filas.append((nombre, float(pct)))
    return sorted(filas, key=lambda f: -f[1])
