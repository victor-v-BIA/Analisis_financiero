import faulthandler
import logging
import os
import sys

import pandas as pd


faulthandler.enable(file=sys.stderr)

logger = logging.getLogger("app_monitor")
if not logger.handlers:
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(
        logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
    )
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def _ram_mb() -> float:
    try:
        with open("/proc/self/status", "r", encoding="utf-8") as status_file:
            for line in status_file:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) / 1024.0
    except OSError:
        pass
    return -1.0


def log_paso(paso: str) -> None:
    logger.info(
        "[PASO] %s | RAM: %.1f MB | PID: %s",
        paso,
        _ram_mb(),
        os.getpid(),
    )
    for handler in logger.handlers:
        handler.flush()
    sys.stderr.flush()


def log_df(nombre: str, df: pd.DataFrame) -> None:
    mb = df.memory_usage(deep=True).sum() / (1024 * 1024)
    log_paso(
        f"{nombre}: {len(df):,} filas x {len(df.columns)} cols ({mb:.1f} MB)"
    )
