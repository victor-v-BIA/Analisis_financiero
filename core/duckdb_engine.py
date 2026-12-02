"""Helpers pequeños para consultar Parquet con DuckDB y spill a disco."""

import os
import tempfile
import unicodedata
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Sequence


@contextmanager
def duckdb_session(memory_limit_mb: int = 256, threads: int = 2) -> Iterator:
    """Abre una conexión acotada y efímera; siempre la cierra al salir."""
    if memory_limit_mb < 1:
        raise ValueError("memory_limit_mb debe ser positivo.")
    if threads < 1:
        raise ValueError("threads debe ser positivo.")

    import duckdb

    directorio_temporal = Path(tempfile.gettempdir()) / "duckdb_spill"
    directorio_temporal.mkdir(parents=True, exist_ok=True)
    conexion = duckdb.connect(":memory:")
    try:
        conexion.execute(f"SET memory_limit = '{memory_limit_mb}MB'")
        conexion.execute(f"SET threads = {threads}")
        ruta_spill = os.fspath(directorio_temporal).replace("'", "''")
        conexion.execute(f"SET temp_directory = '{ruta_spill}'")
        yield conexion
    finally:
        conexion.close()


def parquet_paths(
    archivos: Sequence[tuple[str, object]] | Sequence[object],
) -> list[str] | None:
    """Devuelve rutas únicamente si todas las fuentes existentes son Parquet."""
    rutas = []

    def expandir(archivo):
        if isinstance(archivo, tuple) and len(archivo) == 2:
            nombre, contenido = archivo
        else:
            nombre = getattr(archivo, "name", "")
            contenido = archivo

        if (
            isinstance(contenido, (list, tuple))
            and contenido
            and all(
                isinstance(parte, (list, tuple)) and len(parte) == 2
                for parte in contenido
            )
        ):
            for parte in contenido:
                expandir(parte)
            return

        ruta = getattr(contenido, "path", contenido)
        if not isinstance(ruta, (str, os.PathLike)):
            rutas.append(None)
            return
        ruta = Path(os.fspath(ruta))
        extension = Path(str(nombre) or ruta.name).suffix.casefold()
        if extension not in {".parquet", ".pqt"}:
            rutas.append(None)
            return
        if not ruta.is_file():
            rutas.append(None)
            return
        rutas.append(os.fspath(ruta))

    for archivo in archivos:
        expandir(archivo)
    if not rutas or any(ruta is None for ruta in rutas):
        return None
    return rutas


def parquet_scan_sql(
    *,
    union_by_name: bool = True,
    include_file_order: bool = False,
) -> str:
    opciones = [f"union_by_name={'true' if union_by_name else 'false'}"]
    if include_file_order:
        opciones.extend(("filename=true", "file_row_number=true"))
    return f"read_parquet(?, {', '.join(opciones)})"


def parquet_schema(conexion, rutas: Sequence[str]) -> list[str]:
    """Inspecciona el esquema unido antes de construir consultas dinámicas."""
    resultado = conexion.execute(
        f"DESCRIBE SELECT * FROM {parquet_scan_sql()}",
        [list(rutas)],
    ).fetchall()
    return [fila[0] for fila in resultado]


def quote_identifier(identificador: str) -> str:
    return '"' + identificador.replace('"', '""') + '"'


def normalize_name(nombre: str) -> str:
    return " ".join(
        unicodedata.normalize("NFKD", nombre)
        .encode("ascii", "ignore")
        .decode("ascii")
        .lower()
        .split()
    )


def column_expression(
    columnas: Sequence[str],
    variantes: Sequence[str],
    default_sql: str = "NULL",
) -> str:
    expresiones = []
    for variante in variantes:
        expresiones.extend(
            quote_identifier(columna)
            for columna in columnas
            if normalize_name(columna) == normalize_name(variante)
            and quote_identifier(columna) not in expresiones
        )
    if not expresiones:
        return default_sql
    return (
        f"COALESCE({', '.join(f'CAST({expr} AS VARCHAR)' for expr in expresiones)})"
        if len(expresiones) > 1
        else f"CAST({expresiones[0]} AS VARCHAR)"
    )


def number_expression(expresion: str) -> str:
    limpio = (
        f"regexp_replace(trim({expresion}), '[,$[:space:]]', '', 'g')"
    )
    entre_parentesis = (
        f"regexp_replace({limpio}, '^\\\\((.*)\\\\)$', '\\\\1')"
    )
    sin_guion_final = f"regexp_replace({limpio}, '-$', '')"
    return (
        "CASE "
        f"WHEN regexp_matches({limpio}, '^\\\\(.*\\\\)$') "
        f"THEN -TRY_CAST({entre_parentesis} AS DOUBLE) "
        f"WHEN regexp_matches({limpio}, '-$') "
        f"THEN -TRY_CAST({sin_guion_final} AS DOUBLE) "
        f"ELSE TRY_CAST({limpio} AS DOUBLE) END"
    )


def date_expression(expresion: str) -> str:
    texto = f"trim(CAST({expresion} AS VARCHAR))"
    formatos = (
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%d/%m/%Y",
        "%d-%m-%Y",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M",
        "%Y-%m-%d",
        "%Y/%m/%d",
    )
    casos = [
        f"WHEN try_strptime({texto}, '{formato}') IS NOT NULL "
        f"THEN CAST(try_strptime({texto}, '{formato}') AS DATE)"
        for formato in formatos
    ]
    return (
        "CASE "
        f"WHEN TRY_CAST({texto} AS DATE) IS NOT NULL "
        f"THEN TRY_CAST({texto} AS DATE) "
        + " ".join(casos)
        + " ELSE NULL END"
    )


def uuid_expression(expresion: str) -> str:
    normalizado = (
        f"upper(regexp_replace(trim(coalesce(CAST({expresion} AS VARCHAR), '')), "
        "'\\\\s+', '', 'g'))"
    )
    return f"CASE WHEN {normalizado} IN ('NAN', 'NONE') THEN '' ELSE {normalizado} END"
