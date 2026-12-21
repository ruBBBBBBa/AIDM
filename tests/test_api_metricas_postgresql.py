"""Pruebas de integración de la API de métricas de AIDM."""

import os
import uuid
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def clientes_metricas():
    """Crea clientes con sesiones independientes."""

    if not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    import almacen

    assert almacen.URL, "PostgreSQL no configurado"

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    import api

    sesiones = []
    clientes = []

    def crear():
        cliente = TestClient(api.app)
        clientes.append(cliente)

        respuesta = cliente.post("/api/sesion")
        assert respuesta.status_code == 200

        sesion_id = respuesta.json()["sesion_id"]
        sesiones.append(sesion_id)

        return cliente, sesion_id

    try:
        yield crear
    finally:
        for cliente in clientes:
            cliente.close()

        with almacen._conexion() as con:
            for sesion_id in sesiones:
                con.execute(
                    "DELETE FROM sesiones WHERE id = %s",
                    (sesion_id,),
                )

def test_api_metricas_sesion(clientes_metricas):
    import almacen

    cliente, sesion_id = clientes_metricas()

    almacen.registrar_llamada(
        sesion=sesion_id,
        informe_id=None,
        tarea="discovery",
        modelo="modelo-prueba",
        tokens_entrada=100,
        tokens_salida=20,
        tokens_cache=40,
        tokens_cache_escritura=5,
        segundos=1.5,
        coste_eur=Decimal("0.0012345678"),
    )

    respuesta = cliente.get("/api/metricas")

    assert respuesta.status_code == 200

    assert respuesta.json() == {
        "llamadas": 1,
        "tokens_entrada": 100,
        "tokens_salida": 20,
        "tokens_cache": 40,
        "tokens_cache_escritura": 5,
        "segundos_acumulados": 1.5,
        "segundos_espera_acumulados": None,
        "llamadas_con_espera_medida": 0,
        "coste_eur": "0.0012345678",
        "llamadas_con_coste": 1,
        "informes_con_llamadas": 0,
        "llamadas_sin_informe": 1,
    }
def test_api_metricas_informe(clientes_metricas):
    import almacen

    cliente, sesion_id = clientes_metricas()
    informe_id = almacen.empezar_informe(sesion_id)

    ruta = f"/api/metricas/informe/{informe_id}"

    # Informe sin llamadas.
    respuesta = cliente.get(ruta)

    assert respuesta.status_code == 200
    assert respuesta.json()["totales"]["llamadas"] == 0
    assert respuesta.json()["totales"]["coste_eur"] is None
    assert respuesta.json()["modelos"] == []

    almacen.registrar_llamada(
        sesion=sesion_id,
        informe_id=informe_id,
        tarea="arquitectura",
        modelo="modelo-a",
        tokens_entrada=100,
        tokens_salida=20,
        segundos=1.5,
        coste_eur=Decimal("0.0012345678"),
    )

    almacen.registrar_llamada(
        sesion=sesion_id,
        informe_id=informe_id,
        tarea="roadmap",
        modelo="modelo-b",
        tokens_entrada=200,
        tokens_salida=50,
        segundos=2.5,
        coste_eur=None,
    )

    respuesta = cliente.get(ruta)

    assert respuesta.status_code == 200

    datos = respuesta.json()

    assert datos["informe_id"] == str(informe_id)

    assert datos["totales"]["llamadas"] == 2
    assert datos["totales"]["tokens_entrada"] == 300
    assert datos["totales"]["tokens_salida"] == 70
    assert datos["totales"]["segundos_acumulados"] == 4.0
    assert datos["totales"]["segundos_espera_acumulados"] is None
    assert datos["totales"]["llamadas_con_espera_medida"] == 0
    assert datos["totales"]["coste_eur"] == "0.0012345678"
    assert datos["totales"]["llamadas_con_coste"] == 1

    modelos = {
        m["modelo"]: m
        for m in datos["modelos"]
    }

    assert len(modelos) == 2
    assert modelos["modelo-a"]["tokens_entrada"] == 100
    assert modelos["modelo-b"]["tokens_entrada"] == 200
    assert modelos["modelo-a"]["coste_eur"] == "0.0012345678"
    assert modelos["modelo-b"]["coste_eur"] is None

def test_api_metricas_aislamiento(clientes_metricas):
    import almacen

    cliente_a, sesion_a = clientes_metricas()
    cliente_b, sesion_b = clientes_metricas()

    informe_a = almacen.empezar_informe(sesion_a)
    informe_b = almacen.empezar_informe(sesion_b)

    almacen.registrar_llamada(
        sesion=sesion_a,
        informe_id=informe_a,
        tarea="arquitectura",
        modelo="modelo-a",
        tokens_entrada=100,
        coste_eur=Decimal("0.001"),
    )

    almacen.registrar_llamada(
        sesion=sesion_b,
        informe_id=informe_b,
        tarea="arquitectura",
        modelo="modelo-b",
        tokens_entrada=500,
        coste_eur=Decimal("0.005"),
    )

    respuesta_a = cliente_a.get("/api/metricas")
    respuesta_b = cliente_b.get("/api/metricas")

    assert respuesta_a.status_code == 200
    assert respuesta_b.status_code == 200

    assert respuesta_a.json()["tokens_entrada"] == 100
    assert respuesta_b.json()["tokens_entrada"] == 500

    ruta_a = f"/api/metricas/informe/{informe_a}"
    ruta_b = f"/api/metricas/informe/{informe_b}"

    # Cada usuario puede consultar su propio informe.
    assert cliente_a.get(ruta_a).status_code == 200
    assert cliente_b.get(ruta_b).status_code == 200

    # Los accesos cruzados deben bloquearse.
    assert cliente_a.get(ruta_b).status_code == 404
    assert cliente_b.get(ruta_a).status_code == 404

def test_api_metricas_peticiones_invalidas(clientes_metricas):
    import api

    cliente, _ = clientes_metricas()

    identificador = str(uuid.uuid4())
    ruta = f"/api/metricas/informe/{identificador}"

    # Informe inexistente.
    assert cliente.get(ruta).status_code == 404

    # Identificador con formato incorrecto.
    assert cliente.get(
        "/api/metricas/informe/uuid-invalido"
    ).status_code == 422

    # Peticiones sin cookie de sesión.
    cliente.cookies.clear()

    assert cliente.get("/api/metricas").status_code == 409
    assert cliente.get(ruta).status_code == 409

    # Cookie con formato inválido.
    cliente.cookies.set(
        api.COOKIE_SESION,
        "sesion-invalida",
    )

    assert cliente.get("/api/metricas").status_code == 409

    # Cookie con UUID válido, pero sesión inexistente.
    cliente.cookies.clear()

    cliente.cookies.set(
        api.COOKIE_SESION,
        str(uuid.uuid4()),
    )

    assert cliente.get("/api/metricas").status_code == 409
    assert cliente.get(ruta).status_code == 409

def test_api_metricas_modo_archivos(monkeypatch):
    import almacen
    import api

    monkeypatch.setattr(almacen, "URL", "")

    cliente = TestClient(api.app)

    try:
        respuesta = cliente.get("/api/metricas")

        assert respuesta.status_code == 501
        assert "error" in respuesta.json()

        informe_id = str(uuid.uuid4())

        respuesta = cliente.get(
            f"/api/metricas/informe/{informe_id}"
        )

        assert respuesta.status_code == 501
        assert "error" in respuesta.json()

    finally:
        cliente.close()

def test_api_metricas_segundos_espera(clientes_metricas):
    import almacen

    cliente, sesion_id = clientes_metricas()
    informe_id = almacen.empezar_informe(sesion_id)

    for modelo, espera, informe in [
        ("modelo-a", 0.0, informe_id),
        ("modelo-b", 1.25, informe_id),
        ("modelo-c", None, informe_id),
        ("modelo-b", 0.5, None),
    ]:
        almacen.registrar_llamada(
            sesion=sesion_id,
            informe_id=informe,
            tarea="test_api_espera",
            modelo=modelo,
            segundos=2.0,
            segundos_espera=espera,
        )

    respuesta = cliente.get("/api/metricas")
    assert respuesta.status_code == 200

    datos = respuesta.json()

    assert datos["segundos_espera_acumulados"] == 1.75
    assert datos["llamadas_con_espera_medida"] == 3

    respuesta = cliente.get(
        f"/api/metricas/informe/{informe_id}"
    )
    assert respuesta.status_code == 200

    datos = respuesta.json()
    totales = datos["totales"]

    assert totales["segundos_espera_acumulados"] == 1.25
    assert totales["llamadas_con_espera_medida"] == 2

    modelos = {
        m["modelo"]: m for m in datos["modelos"]
    }

    assert modelos["modelo-a"]["segundos_espera_acumulados"] == 0.0
    assert modelos["modelo-b"]["segundos_espera_acumulados"] == 1.25
    assert modelos["modelo-c"]["segundos_espera_acumulados"] is None
    assert modelos["modelo-c"]["llamadas_con_espera_medida"] == 0