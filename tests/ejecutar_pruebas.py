"""Ejecutor aislado de las pruebas de regresión de AIDM."""

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path


RAIZ = Path(__file__).resolve().parent.parent
DIRECTORIO_TESTS = RAIZ / "tests"

TESTS_POSTGRESQL = {
    "test_almacen.py",
    "test_api_errores_postgresql.py",
    "test_api_metricas_postgresql.py",
    "test_gateway_postgresql.py",
    "test_graph_postgresql.py",
}

TESTS_MIXTOS = {
    "test_almacen.py",
}

TESTS_EXTERNOS = {
    "test_fallback.py",
    "test_fallback2.py",
    "test_modelos.py",
}

TESTS_SCRIPTS = {
    "test_arranque_local.py",
    "test_comparar_modelos.py",
    "test_contexto_cliente.py",
    "test_costes_ceros.py",
    "test_costes_componentes.py",
    "test_costes_equipo.py",
    "test_costes_fases.py",
    "test_costes_fases_minimo.py",
    "test_costes_json.py",
    "test_costes_json_envuelto.py",
    "test_costes_json_reparado.py",
    "test_costes_justificacion.py",
    "test_costes_perfiles.py",
    "test_costes_perfiles_cortados.py",
    "test_costes_resumen.py",
    "test_costes_sin_tarifa.py",
    "test_costes_tildes.py",
    "test_costes_unitarios.py",
    "test_datos_decision.py",
    "test_discovery_formato.py",
    "test_discovery_inventos.py",
    "test_discovery_listas.py",
    "test_discovery_relleno.py",
    "test_discovery_respuestas.py",
    "test_discovery_update.py",
    "test_discovery_vaga.py",
    "test_estructura_sin_importes.py",
    "test_gateway.py",
    "test_interfaz_aviso.py",
    "test_interfaz_informe.py",
    "test_interfaz_sin_relanzar.py",
    "test_md_br.py",
    "test_md_to_html.py",
    "test_plataforma.py",
    "test_plataforma_despliegue.py",
    "test_plataforma_existentes.py",
    "test_plataforma_usos.py",
    "test_presupuesto_unico.py",
    "test_prompts_sesgo.py",
    "test_roadmap_contexto.py",
    "test_roadmap_plataforma.py",
    "test_secciones_sin_importes.py",
}

def seleccionar_tests(modo: str) -> list[Path]:
    """Selecciona los archivos de pruebas según el modo."""
    archivos = sorted(DIRECTORIO_TESTS.glob("test_*.py"))

    seleccionados = []

    for archivo in archivos:
        nombre = archivo.name

        if nombre in TESTS_EXTERNOS:
            continue

        if modo == "local":
            if nombre in TESTS_POSTGRESQL and nombre not in TESTS_MIXTOS:
                continue

        elif modo == "postgresql":
            if nombre not in TESTS_POSTGRESQL:
                continue

        else:
            raise ValueError(f"Modo desconocido: {modo}")

        seleccionados.append(archivo)

    return seleccionados

def preparar_entorno(modo: str) -> dict[str, str]:
    """Prepara un entorno independiente y seguro."""
    entorno = os.environ.copy()

    if modo == "local":
        entorno["AIDM_DB_URL"] = ""
        entorno["AIDM_DB_URL_TEST"] = ""

    elif modo == "postgresql":
        import psycopg

        url_test = entorno.get("AIDM_DB_URL_TEST", "").strip()

        if not url_test:
            raise RuntimeError(
                "AIDM_DB_URL_TEST no está configurada"
            )

        with psycopg.connect(url_test, connect_timeout=5) as con:
            base = con.execute(
                "SELECT current_database()"
            ).fetchone()[0]

        if base != "aidm_test":
            raise RuntimeError(
                "Por seguridad, las pruebas requieren aidm_test"
            )

        entorno["AIDM_DB_URL"] = url_test
        entorno["AIDM_DB_URL_TEST"] = url_test

    else:
        raise ValueError(f"Modo desconocido: {modo}")

    entorno["PYTHONUTF8"] = "1"

    return entorno

def ejecutar_test(
    archivo: Path,
    entorno: dict[str, str],
) -> tuple[int, float]:
    """Ejecuta un archivo de pruebas en un proceso independiente."""
    inicio = time.monotonic()

    codigo = (
        "import os, sys; "
        "import almacen; "
        "assert almacen.URL == os.environ['AIDM_DB_URL']; "
    )

    if archivo.name in TESTS_SCRIPTS:
        codigo += (
            "import runpy; "
            "runpy.run_path(sys.argv[1], run_name='__main__')"
        )
        argumentos = [str(archivo)]
    else:
        codigo += (
            "import pytest; "
            "raise SystemExit(pytest.main(sys.argv[1:]))"
        )
        argumentos = [str(archivo), "-v", "-s"]

    resultado = subprocess.run(
        [sys.executable, "-u", "-c", codigo, *argumentos],
        cwd=RAIZ,
        env=entorno,
        check=False,
    )

    segundos = time.monotonic() - inicio

    return resultado.returncode, segundos


def clasificar_resultado(codigo: int, archivo: Path) -> str:
    """Clasifica el resultado segun el tipo de prueba."""
    if codigo == 0:
        return "OK_SCRIPT" if archivo.name in TESTS_SCRIPTS else "OK"

    if codigo == 5 and archivo.name not in TESTS_SCRIPTS:
        return "SIN_TESTS"

    return "ERROR"


def mostrar_resumen(resultados: list[dict]) -> None:
    """Muestra el resultado de la batería de pruebas."""
    correctos = sum(r["estado"] == "OK" for r in resultados)
    scripts = sum(r["estado"] == "OK_SCRIPT" for r in resultados)
    sin_tests = sum(r["estado"] == "SIN_TESTS" for r in resultados)
    errores = sum(r["estado"] == "ERROR" for r in resultados)
    segundos = sum(r["segundos"] for r in resultados)

    print("\n" + "=" * 75)
    print("RESUMEN DE PRUEBAS AIDM")
    print("=" * 75)

    for r in resultados:
        print(
            f"{r['estado']:12} "
            f"{r['archivo']:40} "
            f"{r['segundos']:8.2f} s"
        )

    print("-" * 75)
    print(f"Archivos ejecutados: {len(resultados)}")
    print(f"Correctos (pytest): {correctos}")
    print(f"Correctos (scripts): {scripts}")
    print(f"Total correctos: {correctos + scripts}")
    print(f"Sin tests recopilados: {sin_tests}")
    print(f"Errores: {errores}")
    print(f"Tiempo total: {segundos:.2f} s")
    print("=" * 75)

def main() -> int:
    parser = argparse.ArgumentParser(
    description="Ejecutor aislado de pruebas de AIDM"
)

    parser.add_argument(
        "modo",
        choices=["local", "postgresql", "todos"],
    )

    parser.add_argument(
        "--listar",
        action="store_true",
        help="Muestra las pruebas sin ejecutarlas",
    )

    args = parser.parse_args()

    modos = (
        ["local", "postgresql"]
        if args.modo == "todos"
        else [args.modo]
    )

    resultados = []

    for modo in modos:
        archivos = seleccionar_tests(modo)

        print(f"\nMODO: {modo.upper()}")
        print(f"Archivos seleccionados: {len(archivos)}")

        if args.listar:
            for archivo in archivos:
                print(f"  {archivo.name}")
            continue

        entorno = preparar_entorno(modo)

        for archivo in archivos:
            print(f"\nEjecutando: {archivo.name}")

            codigo, segundos = ejecutar_test(
                archivo,
                entorno,
            )

            resultados.append({
                "archivo": f"{modo}/{archivo.name}",
                "estado": clasificar_resultado(codigo, archivo),
                "segundos": segundos,
            })

    if args.listar:
        return 0

    mostrar_resumen(resultados)

    return 1 if any(
        r["estado"] in {"ERROR", "SIN_TESTS"}
        for r in resultados
    ) else 0


if __name__ == "__main__":
    raise SystemExit(main())