
import os
from copy import deepcopy
from unittest.mock import patch

import psycopg
import pytest
from fastapi.testclient import TestClient


@pytest.fixture
def sesiones_prueba(monkeypatch):
    """Crea sesiones independientes en la base de datos de pruebas."""
    if not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    import almacen
    import api

    assert almacen.URL, "PostgreSQL no configurado"

    for url in (almacen.URL, os.environ["AIDM_DB_URL_TEST"]):
        with psycopg.connect(url) as con:
            nombre = con.execute(
                "SELECT current_database()"
            ).fetchone()[0]

            assert nombre == "aidm_test", "Base de datos incorrecta"

    monkeypatch.setattr(api, "informe", None)
    monkeypatch.setattr(api, "estado", deepcopy(api.estado))

    sesiones = []
    clientes = []

    def crear():
        cliente = TestClient(api.app)
        clientes.append(cliente)

        respuesta = cliente.post("/api/sesion")
        assert respuesta.status_code == 200

        identificador = respuesta.json()["sesion_id"]
        sesiones.append(identificador)

        return cliente, identificador

    try:
        yield crear
    finally:
        for cliente in clientes:
            cliente.close()

        with almacen._conexion() as con:
            for identificador in sesiones:
                con.execute(
                    "DELETE FROM sesiones WHERE id = %s",
                    (identificador,),
                )


def test_error_generacion_aislado(sesiones_prueba):
    import almacen
    import sesion
    import api

    cliente_a, a = sesiones_prueba()
    cliente_b, b = sesiones_prueba()

    html_b = "<h1>Informe Empresa B</h1>"

    almacen.guardar_informe_completo(
        b, html_b, "empresa_b.html"
    )

    def grafo_con_error(*args, **kwargs):
        assert sesion.actual() == a

        almacen.empezar_informe(a)
        almacen.marcar_informe(a, "generando")

        error = RuntimeError("Fallo simulado: CLIENTE_PRUEBA_CONFIDENCIAL")
        error.status_code = 429
        raise error

    with patch.object(
        api, "run_graph", side_effect=grafo_con_error
    ):
        respuesta = cliente_a.post(
            "/api/chat",
            json={"prompt": "Prueba de error", "history": []},
        )

    informe_a = almacen.ultimo_informe(a)
    estado_a = cliente_a.get("/api/estado").json()
    informe_b = cliente_b.get("/api/informe").json()

    assert respuesta.json()["error"] == api.MENSAJE_ERROR_CHAT
    assert "CLIENTE_PRUEBA_CONFIDENCIAL" not in respuesta.text
    assert "429" not in respuesta.json()["error"]
    assert informe_a["estado"] == "error"
    assert informe_a["error"] == "RuntimeError 429"
    assert "CLIENTE_PRUEBA_CONFIDENCIAL" not in informe_a["error"]
    assert informe_a["terminado"] is not None
    assert not estado_a["ocupado"]
    assert not estado_a["completado"]
    assert informe_b["report_html"] == html_b
    assert almacen.ultimo_informe(b)["estado"] == "hecho"


def test_reintento_despues_de_error(sesiones_prueba):
    import almacen
    import sesion
    import api
    import graph
    import utils

    cliente, a = sesiones_prueba()

    almacen.empezar_informe(a)
    almacen.marcar_informe(
        a, "error", error="Fallo anterior simulado"
    )

    anterior = almacen.ultimo_informe(a)
    html = "<h1>Informe recuperado correctamente</h1>"

    def grafo_reintento(*args, **kwargs):
        assert sesion.actual() == a

        with (
            patch.object(graph.posicionamiento, "lanzar"),
            patch.object(graph.progreso, "pintar_pendiente"),
            patch.object(graph.progreso, "avanzar"),
            patch.object(graph.gateway, "escribir_cupos"),
            patch.object(graph, "elegir_plataforma", return_value={}),
        ):
            graph.plataforma_node({"problem_case": {}})

        assert almacen.ultimo_informe(a)["estado"] == "generando"

        utils.guardar_html_del_informe(
            utils.INFORME_GENERADO, html
        )

        return {
            "assistant_response": "Informe generado",
            "completion_reached": True,
            "problem_case": {},
        }

    with patch.object(
        api, "run_graph", side_effect=grafo_reintento
    ):
        respuesta = cliente.post(
            "/api/chat",
            json={"prompt": "Reintentar", "history": []},
        )

    nuevo = almacen.ultimo_informe(a)

    with almacen._conexion() as con:
        estado_anterior = con.execute(
            "SELECT estado FROM informes WHERE id = %s",
            (anterior["id"],),
        ).fetchone()[0]

    assert respuesta.json()["completed"] is True
    assert nuevo["id"] != anterior["id"]
    assert nuevo["estado"] == "hecho"
    assert nuevo["html"] == utils.fuentes_locales(html)
    assert estado_anterior == "error"
    assert not cliente.get("/api/estado").json()["ocupado"]


def test_error_guardado_final(sesiones_prueba):
    import almacen
    import sesion
    import api
    import utils

    cliente, a = sesiones_prueba()
    html = "<h1>Informe de prueba</h1>"

    def grafo_correcto(*args, **kwargs):
        assert sesion.actual() == a

        almacen.empezar_informe(a)
        almacen.marcar_informe(a, "generando")

        utils.guardar_html_del_informe(
            utils.INFORME_GENERADO, html
        )

        return {
            "assistant_response": "Informe generado",
            "completion_reached": True,
            "problem_case": {},
        }

    with (
        patch.object(
            api, "run_graph", side_effect=grafo_correcto
        ),
        patch.object(
            almacen,
            "guardar_informe_completo",
            side_effect=RuntimeError("Fallo simulado de guardado"),
        ),
    ):
        respuesta = cliente.post(
            "/api/chat",
            json={"prompt": "Prueba de guardado", "history": []},
        )

    informe = almacen.ultimo_informe(a)
    estado = cliente.get("/api/estado").json()

    assert respuesta.json()["error"] == api.MENSAJE_ERROR_CHAT
    assert informe["error"] == "RuntimeError"
    assert informe["estado"] == "error"
    assert informe["terminado"] is not None
    assert not estado["ocupado"]
    assert not estado["completado"]
    assert informe["html"] == html



def test_recuperacion_arranque_api(sesiones_prueba):
    from unittest.mock import patch
    from fastapi.testclient import TestClient

    import api
    import almacen

    activa = almacen.crear_sesion()
    abandonada = almacen.crear_sesion()

    try:
        with almacen.bloqueo_generacion(abandonada) as adquirido:
            assert adquirido
            almacen.empezar_informe(abandonada)
            almacen.marcar_informe(abandonada, "generando")

        with almacen.bloqueo_generacion(activa) as adquirido:
            assert adquirido
            almacen.empezar_informe(activa)
            almacen.marcar_informe(activa, "generando")

            with TestClient(api.app) as cliente:
                assert almacen.ultimo_informe(abandonada)["estado"] == "error"
                assert almacen.ultimo_informe(activa)["estado"] == "generando"

                cliente.cookies.set(api.COOKIE_SESION, activa)

                with patch.object(api, "run_graph") as grafo:
                    respuesta = cliente.post(
                        "/api/chat",
                        json={"prompt": "Prueba", "history": []},
                    )

                    assert respuesta.status_code == 409
                    grafo.assert_not_called()

    finally:
        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id IN (%s, %s)",
                (activa, abandonada),
            )
