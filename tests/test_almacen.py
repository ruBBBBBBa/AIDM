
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

@pytest.mark.skipif(
    not os.getenv("AIDM_DB_URL_TEST") or not almacen.URL,
    reason="PostgreSQL de pruebas no configurado",
)
def test_leer_metricas_informe():
    from decimal import Decimal

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    sesion_id = almacen.crear_sesion()

    try:
        informe_id = almacen.empezar_informe(sesion_id)

        almacen.registrar_llamada(
            sesion=sesion_id,
            informe_id=informe_id,
            tarea="arquitectura",
            modelo="gemini/gemini-3.6-flash",
            tokens_entrada=100,
            tokens_salida=20,
            tokens_cache=40,
            segundos=1.5,
            coste_eur=Decimal("0.0012345678"),
        )

        almacen.registrar_llamada(
            sesion=sesion_id,
            informe_id=informe_id,
            tarea="roadmap",
            modelo="gemini/gemini-3.6-flash",
            tokens_entrada=50,
            tokens_salida=10,
            tokens_cache_escritura=5,
            segundos=2.5,
            coste_eur=None,
        )

        metricas = almacen.leer_metricas_informe(
            sesion_id,
            informe_id,
        )

        assert metricas == {
            "llamadas": 2,
            "tokens_entrada": 150,
            "tokens_salida": 30,
            "tokens_cache": 40,
            "tokens_cache_escritura": 5,
            "segundos_acumulados": 4.0,
            "segundos_espera_acumulados": None,
            "llamadas_con_espera_medida": 0,
            "coste_eur": Decimal("0.0012345678"),
            "llamadas_con_coste": 1,
        }

    finally:
        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id = %s",
                (sesion_id,),
            )

@pytest.mark.skipif(
    not os.getenv("AIDM_DB_URL_TEST") or not almacen.URL,
    reason="PostgreSQL de pruebas no configurado",
)
def test_metricas_informe_aislamiento():
    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    sesion_a = almacen.crear_sesion()
    sesion_b = almacen.crear_sesion()

    try:
        informe_a1 = almacen.empezar_informe(sesion_a)
        almacen.marcar_informe(sesion_a, "generando")

        almacen.registrar_llamada(
            sesion=sesion_a,
            informe_id=informe_a1,
            tarea="arquitectura",
            modelo="modelo_prueba",
            tokens_entrada=100,
        )

        almacen.marcar_informe(sesion_a, "error")

        informe_a2 = almacen.empezar_informe(sesion_a)
        informe_b = almacen.empezar_informe(sesion_b)

        assert informe_a1 != informe_a2

        # Un informe nuevo todavía no tiene llamadas.
        metricas_vacias = almacen.leer_metricas_informe(
            sesion_a, informe_a2
        )

        assert metricas_vacias["llamadas"] == 0
        assert metricas_vacias["coste_eur"] is None

        almacen.registrar_llamada(
            sesion=sesion_a,
            informe_id=informe_a2,
            tarea="roadmap",
            modelo="modelo_prueba",
            tokens_entrada=200,
        )

        almacen.registrar_llamada(
            sesion=sesion_b,
            informe_id=informe_b,
            tarea="arquitectura",
            modelo="modelo_prueba",
            tokens_entrada=300,
        )

        assert almacen.leer_metricas_informe(
            sesion_a, informe_a1
        )["tokens_entrada"] == 100

        assert almacen.leer_metricas_informe(
            sesion_a, informe_a2
        )["tokens_entrada"] == 200

        assert almacen.leer_metricas_informe(
            sesion_b, informe_b
        )["tokens_entrada"] == 300

        # Accesos cruzados entre sesiones.
        assert almacen.leer_metricas_informe(
            sesion_a, informe_b
        ) is None

        assert almacen.leer_metricas_informe(
            sesion_b, informe_a1
        ) is None

    finally:
        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id IN (%s, %s)",
                (sesion_a, sesion_b),
            )


@pytest.mark.skipif(
    not os.getenv("AIDM_DB_URL_TEST") or not almacen.URL,
    reason="PostgreSQL de pruebas no configurado",
)
def test_metricas_modelos_informe():
    from decimal import Decimal

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    sesion_id = almacen.crear_sesion()

    try:
        informe_id = almacen.empezar_informe(sesion_id)

        assert almacen.leer_metricas_modelos_informe(
            sesion_id, informe_id
        ) == []

        for modelo, entrada, salida, cache, coste in [
            ("modelo-a", 100, 20, 40, Decimal("0.001")),
            ("modelo-a", 200, 30, None, Decimal("0.002")),
            ("modelo-b", 500, 100, 0, None),
        ]:
            almacen.registrar_llamada(
                sesion=sesion_id,
                informe_id=informe_id,
                tarea="test_metricas_modelos",
                modelo=modelo,
                tokens_entrada=entrada,
                tokens_salida=salida,
                tokens_cache=cache,
                segundos=1.5,
                coste_eur=coste,
            )

        resultado = almacen.leer_metricas_modelos_informe(
            sesion_id,
            informe_id,
        )

        assert resultado == [
            {
                "modelo": "modelo-a",
                "llamadas": 2,
                "tokens_entrada": 300,
                "tokens_salida": 50,
                "tokens_cache": 40,
                "tokens_cache_escritura": None,
                "segundos_acumulados": 3.0,
                "segundos_espera_acumulados": None,
                "llamadas_con_espera_medida": 0,
                "coste_eur": Decimal("0.003"),
                "llamadas_con_coste": 2,
            },
            {
                "modelo": "modelo-b",
                "llamadas": 1,
                "tokens_entrada": 500,
                "tokens_salida": 100,
                "tokens_cache": 0,
                "tokens_cache_escritura": None,
                "segundos_acumulados": 1.5,
                "segundos_espera_acumulados": None,
                "llamadas_con_espera_medida": 0,
                "coste_eur": None,
                "llamadas_con_coste": 0,
            },
        ]

        assert almacen.leer_metricas_modelos_informe(
            str(uuid.uuid4()), informe_id
        ) is None

        completas = almacen.leer_metricas_informe_completas(
            sesion_id, informe_id
        )

        assert completas["modelos"] == resultado

        assert completas["totales"] == (
            almacen.leer_metricas_informe(
                sesion_id, informe_id
            )
        )

        assert completas["totales"]["llamadas"] == 3
        assert completas["totales"]["tokens_entrada"] == 800
        assert completas["totales"]["tokens_salida"] == 150
        assert completas["totales"]["coste_eur"] == Decimal("0.003")
        assert completas["totales"]["llamadas_con_coste"] == 2

        assert almacen.leer_metricas_informe_completas(
            str(uuid.uuid4()), informe_id
        ) is None

    finally:
        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id = %s",
                (sesion_id,),
            )

@pytest.mark.skipif(
    not os.getenv("AIDM_DB_URL_TEST") or not almacen.URL,
    reason="PostgreSQL de pruebas no configurado",
)
def test_leer_metricas_sesion():
    from decimal import Decimal

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    sesion_a = almacen.crear_sesion()
    sesion_b = almacen.crear_sesion()

    try:
        assert almacen.leer_metricas_sesion(
            sesion_a
        )["llamadas"] == 0

        almacen.registrar_llamada(
            sesion=sesion_a,
            informe_id=None,
            tarea="discovery",
            modelo="modelo-prueba",
            tokens_entrada=100,
            tokens_salida=20,
            segundos=1.5,
            coste_eur=Decimal("0.001"),
        )

        informe_a1 = almacen.empezar_informe(sesion_a)
        almacen.marcar_informe(sesion_a, "generando")

        almacen.registrar_llamada(
            sesion=sesion_a,
            informe_id=informe_a1,
            tarea="arquitectura",
            modelo="modelo-prueba",
            tokens_entrada=200,
            tokens_salida=30,
            tokens_cache=50,
            segundos=2.5,
            coste_eur=Decimal("0.002"),
        )

        almacen.marcar_informe(sesion_a, "error")
        informe_a2 = almacen.empezar_informe(sesion_a)

        almacen.registrar_llamada(
            sesion=sesion_a,
            informe_id=informe_a2,
            tarea="roadmap",
            modelo="modelo-prueba",
            tokens_entrada=300,
            tokens_salida=50,
            tokens_cache_escritura=10,
            segundos=3.0,
            coste_eur=Decimal("0.003"),
        )

        almacen.registrar_llamada(
            sesion=sesion_b,
            informe_id=None,
            tarea="discovery",
            modelo="modelo-prueba",
            tokens_entrada=900,
        )

        assert almacen.leer_metricas_sesion(sesion_a) == {
            "llamadas": 3,
            "tokens_entrada": 600,
            "tokens_salida": 100,
            "tokens_cache": 50,
            "tokens_cache_escritura": 10,
            "segundos_acumulados": 7.0,
            "segundos_espera_acumulados": None,
            "llamadas_con_espera_medida": 0,
            "coste_eur": Decimal("0.006"),
            "llamadas_con_coste": 3,
            "informes_con_llamadas": 2,
            "llamadas_sin_informe": 1,
        }

        assert almacen.leer_metricas_sesion(
            sesion_b
        )["tokens_entrada"] == 900

        assert almacen.leer_metricas_sesion(
            str(uuid.uuid4())
        ) is None

    finally:
        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id IN (%s, %s)",
                (sesion_a, sesion_b),
            )

def test_registrar_llamada_segundos_espera():
    if not almacen.URL or not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    sesion_id = almacen.crear_sesion()

    try:
        for espera in (None, 0.0, 1.25):
            almacen.registrar_llamada(
                sesion=sesion_id,
                informe_id=None,
                tarea="test_segundos_espera",
                modelo="modelo-prueba",
                segundos=2.0,
                segundos_espera=espera,
            )

        with almacen._conexion() as con:
            filas = con.execute(
                """
                SELECT segundos_espera
                FROM llamadas
                WHERE sesion_id = %s
                ORDER BY id
                """,
                (sesion_id,),
            ).fetchall()

        assert filas == [(None,), (0.0,), (1.25,)]

    finally:
        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id = %s",
                (sesion_id,),
            )

def test_metricas_segundos_espera():
    if not almacen.URL or not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    sesion_id = almacen.crear_sesion()

    try:
        informe_id = almacen.empezar_informe(sesion_id)

        for modelo, espera, informe in [
            ("modelo-a", None, informe_id),
            ("modelo-a", 0.0, informe_id),
            ("modelo-b", 1.25, informe_id),
            ("modelo-b", 0.5, None),
        ]:
            almacen.registrar_llamada(
                sesion=sesion_id,
                informe_id=informe,
                tarea="test_metricas_espera",
                modelo=modelo,
                segundos=2.0,
                segundos_espera=espera,
            )

        informe = almacen.leer_metricas_informe(
            sesion_id, informe_id
        )

        assert informe["segundos_espera_acumulados"] == 1.25
        assert informe["llamadas_con_espera_medida"] == 2

        completas = almacen.leer_metricas_informe_completas(
            sesion_id, informe_id
        )

        assert completas["totales"] == informe

        modelos = {
            m["modelo"]: m for m in completas["modelos"]
        }

        assert modelos["modelo-a"]["segundos_espera_acumulados"] == 0.0
        assert modelos["modelo-a"]["llamadas_con_espera_medida"] == 1

        assert modelos["modelo-b"]["segundos_espera_acumulados"] == 1.25
        assert modelos["modelo-b"]["llamadas_con_espera_medida"] == 1

        sesion = almacen.leer_metricas_sesion(sesion_id)

        assert sesion["segundos_espera_acumulados"] == 1.75
        assert sesion["llamadas_con_espera_medida"] == 3

    finally:
        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id = %s",
                (sesion_id,),
            )


def test_recuperacion_informes_interrumpidos():
    if not os.getenv("AIDM_DB_URL_TEST") or not almacen.URL:
        pytest.skip("PostgreSQL de pruebas no configurado")

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    activa = almacen.crear_sesion()
    abandonada = almacen.crear_sesion()
    antigua = almacen.crear_sesion()
    completada = almacen.crear_sesion()

    try:
        almacen.empezar_informe(antigua)
        almacen.marcar_informe(antigua, "generando")

        with almacen.bloqueo_generacion(completada) as adquirido:
            assert adquirido
            almacen.empezar_informe(completada)
            almacen.marcar_informe(completada, "hecho")

        with almacen.bloqueo_generacion(abandonada) as adquirido:
            assert adquirido
            informe_id = almacen.empezar_informe(abandonada)
            almacen.marcar_informe(abandonada, "generando")

            almacen.registrar_llamada(
                sesion=abandonada,
                informe_id=informe_id,
                tarea="test_recuperacion",
                modelo="modelo-prueba",
                tokens_entrada=100,
            )

        with almacen.bloqueo_generacion(activa) as adquirido:
            assert adquirido
            almacen.empezar_informe(activa)
            almacen.marcar_informe(activa, "generando")

            with almacen.bloqueo_generacion(activa) as segundo:
                assert not segundo

            almacen.recuperar_informes_interrumpidos()

            assert almacen.ultimo_informe(activa)["estado"] == "generando"

            informe = almacen.ultimo_informe(abandonada)
            assert informe["estado"] == "error"
            assert informe["error"] == "GeneracionInterrumpida"
            assert informe["terminado"] is not None

            assert almacen.ultimo_informe(antigua)["estado"] == "generando"

            with almacen.bloqueo_generacion(antigua) as adquirido:
                assert not adquirido
            assert almacen.ultimo_informe(completada)["estado"] == "hecho"

            with almacen._conexion() as con:
                assert con.execute(
                    "SELECT COUNT(*) FROM llamadas WHERE informe_id = %s",
                    (informe_id,),
                ).fetchone()[0] == 1

    finally:
        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id IN (%s, %s, %s, %s)",
                (activa, abandonada, antigua, completada),
            )


def test_reintento_informe_interrumpido():
    if not os.getenv("AIDM_DB_URL_TEST") or not almacen.URL:
        pytest.skip("PostgreSQL de pruebas no configurado")

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    sesion_id = almacen.crear_sesion()

    try:
        with pytest.raises(RuntimeError, match="Interrupcion simulada"):
            with almacen.bloqueo_generacion(sesion_id) as adquirido:
                assert adquirido
                anterior = almacen.empezar_informe(sesion_id)
                almacen.marcar_informe(sesion_id, "generando")
                raise RuntimeError("Interrupcion simulada")

        assert almacen.ultimo_informe(sesion_id)["estado"] == "generando"

        with almacen.bloqueo_generacion(sesion_id) as adquirido:
            assert adquirido
            assert almacen.ultimo_informe(sesion_id)["estado"] == "error"

            nuevo = almacen.empezar_informe(sesion_id)
            assert nuevo != anterior
            almacen.marcar_informe(sesion_id, "hecho")

        assert almacen.ultimo_informe(sesion_id)["estado"] == "hecho"

    finally:
        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id = %s",
                (sesion_id,),
            )



def test_posicionamiento_informe_exacto():
    if not os.getenv("AIDM_DB_URL_TEST") or not almacen.URL:
        pytest.skip("PostgreSQL de pruebas no configurado")

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    a = almacen.crear_sesion()
    b = almacen.crear_sesion()
    datos = {"area": "Analitica", "competidores": []}

    try:
        anterior = almacen.empezar_informe(a)
        almacen.marcar_informe(a, "error")

        nuevo = almacen.empezar_informe(a)
        almacen.marcar_informe(a, "generando")

        otro = almacen.empezar_informe(b)

        assert not almacen.guardar_posicionamiento(
            a, datos, informe_id=anterior
        )

        assert not almacen.guardar_posicionamiento(
            a, datos, informe_id=otro
        )

        assert almacen.leer_posicionamiento(a) is None
        assert almacen.leer_posicionamiento(b) is None

        assert almacen.guardar_posicionamiento(
            a, datos, informe_id=nuevo
        )

        assert almacen.leer_posicionamiento(a) == datos
        assert almacen.leer_posicionamiento(b) is None

        almacen.marcar_informe(a, "hecho")
        siguiente = almacen.empezar_informe(a)

        assert almacen.guardar_posicionamiento(
            a, datos, informe_id=nuevo
        )

        assert almacen.ultimo_informe(a)["id"] == siguiente or (
            str(almacen.ultimo_informe(a)["id"]) == siguiente
        )
        assert almacen.leer_posicionamiento(a) is None

    finally:
        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id IN (%s, %s)",
                (a, b),
            )
