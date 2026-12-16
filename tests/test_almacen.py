
"""Pruebas iniciales del almacenamiento de AIDM."""

import uuid

import almacen
import sesion


def test_crear_sesion_genera_uuid():
    """Una sesión nueva tiene un identificador válido."""
    if almacen.URL:
        return

    identificador = almacen.crear_sesion()
    assert uuid.UUID(identificador)


def test_contexto_sesion():
    """La sesión activa puede recuperarse."""
    token = sesion.SESION.set("sesion-prueba")
    try:
        assert sesion.actual() == "sesion-prueba"
    finally:
        sesion.SESION.reset(token)


def test_contexto_en_hilo():
    """El contexto de sesión llega a otros hilos."""
    from concurrent.futures import ThreadPoolExecutor

    token = sesion.SESION.set("cliente-A")
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            resultado = sesion.en_hilo(pool, sesion.actual).result()
        assert resultado == "cliente-A"
    finally:
        sesion.SESION.reset(token)


import os

import pytest
import psycopg


@pytest.mark.skipif(
    not os.getenv("AIDM_DB_URL_TEST"),
    reason="PostgreSQL de pruebas no configurado",
)
def test_migraciones_postgresql():
    """Comprueba que las migraciones pueden aplicarse una sola vez."""
    from db.migrar import migrar

    url = os.environ["AIDM_DB_URL_TEST"]

    primera = migrar(url)
    segunda = migrar(url)

    assert segunda == []

    with psycopg.connect(url) as conexion:
        tablas = {
            fila[0]
            for fila in conexion.execute(
                """
                SELECT tablename
                FROM pg_tables
                WHERE schemaname = 'public'
                """
            )
        }

    esperadas = {
        "sesiones",
        "casos",
        "mensajes",
        "informes",
        "llamadas",
        "cupos_modelo",
    }

    assert esperadas.issubset(tablas)


@pytest.mark.skipif(
    not os.getenv("AIDM_DB_URL_TEST") or not almacen.URL,
    reason="PostgreSQL de pruebas no configurado",
)
def test_finalizar_informe_sin_duplicados():
    import almacen

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    sesion_id = almacen.crear_sesion()

    informe_inicial = almacen.empezar_informe(sesion_id)

    informe_final = almacen.guardar_informe_completo(
        sesion_id,
        "<h1>Informe de prueba</h1>",
        "informe_prueba.html",
    )

    assert informe_final == informe_inicial

    guardado = almacen.ultimo_informe(sesion_id)

    assert guardado["estado"] == "hecho"
    assert guardado["fraccion"] == 1
    assert guardado["html"] == "<h1>Informe de prueba</h1>"

    with almacen._conexion() as con:
        cantidad = con.execute(
            "SELECT COUNT(*) FROM informes WHERE sesion_id = %s",
            (sesion_id,),
        ).fetchone()[0]

    assert cantidad == 1
