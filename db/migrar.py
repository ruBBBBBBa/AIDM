
"""Aplica las migraciones SQL pendientes de AIDM."""

import os
from pathlib import Path

import psycopg

CARPETA = Path(__file__).resolve().parent / "migraciones"


def migrar(url: str | None = None) -> list[str]:
    url = url or os.getenv("AIDM_DB_URL", "").strip()

    if not url:
        return []

    aplicadas = []

    with psycopg.connect(url, autocommit=True) as con:
        con.execute(
            "CREATE TABLE IF NOT EXISTS migraciones ("
            "version text PRIMARY KEY, "
            "aplicada timestamptz NOT NULL DEFAULT now())"
        )

        hechas = {
            fila[0]
            for fila in con.execute("SELECT version FROM migraciones")
        }

        for archivo in sorted(CARPETA.glob("*.sql")):
            if archivo.stem in hechas:
                continue

            with con.transaction():
                con.execute(archivo.read_text(encoding="utf-8"))
                con.execute(
                    "INSERT INTO migraciones (version) VALUES (%s)",
                    (archivo.stem,)
                )

            aplicadas.append(archivo.stem)

    return aplicadas


if __name__ == "__main__":
    print(migrar() or "Nada que aplicar")
