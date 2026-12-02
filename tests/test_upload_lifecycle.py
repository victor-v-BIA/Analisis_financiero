import gc
import os
import tempfile
import threading
import time
import unittest
from contextlib import nullcontext
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

import pandas as pd

from core.loader import (
    leer_archivo,
    limpiar_temporales_expirados,
    materializar_archivos_subidos,
)
from utils import ejecutar_con_semaforo


class UploadLifecycleTests(unittest.TestCase):
    def test_persisted_uploads_keep_extensions_and_read_after_upload_is_released(self):
        fuente = pd.DataFrame({"UUID": ["abc-123"], "Unused": ["large-unused"]})

        csv_file = BytesIO()
        fuente.to_csv(csv_file, index=False)
        parquet_file = BytesIO()
        fuente.to_parquet(parquet_file, index=False)
        excel_file = BytesIO()
        fuente.to_excel(excel_file, index=False, engine="openpyxl")

        class UploadedFile(BytesIO):
            def __init__(self, nombre, contenido):
                super().__init__(contenido)
                self.name = nombre
                self.file_id = nombre
                self.size = len(contenido)

        uploads = [
            ("datos.csv", csv_file.getvalue(), "csv"),
            ("datos.parquet", parquet_file.getvalue(), "parquet"),
            ("datos.xlsx", excel_file.getvalue(), "xlsx"),
        ]
        with tempfile.TemporaryDirectory() as temp_dir:
            session_state = {}
            with (
                patch("core.loader.tempfile.gettempdir", return_value=temp_dir),
                patch("core.loader.st.session_state", session_state),
            ):
                for nombre, contenido, scope in uploads:
                    uploaded = UploadedFile(nombre, contenido)
                    archivo = materializar_archivos_subidos(
                        [uploaded], scope=scope
                    )[0]
                    del uploaded
                    gc.collect()

                    self.assertEqual(archivo.contenido.path.suffix, f".{scope}")
                    resultado = leer_archivo(nombre, archivo.getvalue())
                    self.assertEqual(resultado["UUID"].tolist(), ["abc-123"])

    def test_ttl_removes_old_files_but_keeps_recent_and_session_active_files(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir) / "st_uploads"
            expired_dir = root / "expired"
            active_dir = root / "active"
            recent_dir = root / "recent"
            for directory in (expired_dir, active_dir, recent_dir):
                directory.mkdir(parents=True)

            old_file = expired_dir / "old.csv"
            active_file = active_dir / "active.xlsx"
            recent_file = recent_dir / "recent.parquet"
            for path in (old_file, active_file, recent_file):
                path.write_bytes(b"data")

            now = time.time()
            os.utime(old_file, (now - 3600, now - 3600))
            os.utime(active_file, (now - 3600, now - 3600))
            session_state = {
                "uploaded_meta_main": {
                    "active-id": {"path": str(active_file)}
                }
            }
            with (
                patch("core.loader.tempfile.gettempdir", return_value=temp_dir),
                patch("core.loader.st.session_state", session_state),
                patch("core.loader._ultima_limpieza_temporales", 0),
                patch("core.loader.time.monotonic", return_value=100000),
            ):
                eliminados = limpiar_temporales_expirados(ttl_segundos=100)

            self.assertEqual(eliminados, 1)
            self.assertFalse(old_file.exists())
            self.assertTrue(active_file.exists())
            self.assertTrue(recent_file.exists())

    def test_semaphore_serializes_work_and_releases_after_exception(self):
        semaforo = threading.Semaphore(1)
        primera_entrada = threading.Event()
        liberar_primera = threading.Event()
        segunda_inicio = threading.Event()
        segunda_termino = threading.Event()

        def trabajo_lento():
            primera_entrada.set()
            liberar_primera.wait(timeout=3)

        def segunda_tarea():
            segunda_termino.set()

        with patch("utils.st.spinner", return_value=nullcontext()):
            primero = threading.Thread(
                target=ejecutar_con_semaforo,
                args=(semaforo, trabajo_lento),
            )
            primero.start()
            self.assertTrue(primera_entrada.wait(timeout=2))

            def ejecutar_segundo():
                segunda_inicio.set()
                ejecutar_con_semaforo(semaforo, segunda_tarea)

            segundo = threading.Thread(target=ejecutar_segundo)
            segundo.start()
            self.assertTrue(segunda_inicio.wait(timeout=2))
            self.assertFalse(segunda_termino.wait(timeout=0.1))
            liberar_primera.set()
            primero.join(timeout=3)
            segundo.join(timeout=3)

        self.assertFalse(primero.is_alive())
        self.assertFalse(segundo.is_alive())
        self.assertTrue(segunda_termino.is_set())

        def fallar():
            raise RuntimeError("error de prueba")

        with self.assertRaisesRegex(RuntimeError, "error de prueba"):
            ejecutar_con_semaforo(semaforo, fallar)
        self.assertTrue(semaforo.acquire(blocking=False))
        semaforo.release()


if __name__ == "__main__":
    unittest.main()
