
from unittest.mock import patch

from fastapi.testclient import TestClient


def test_informe_terminado_no_ejecuta_graph():
    import api

    sesion_id = "123e4567-e89b-42d3-a456-426614174000"

    informe_guardado = {
        "estado": "hecho",
        "html": "<h1>Informe de prueba</h1>",
        "nombre_archivo": "informe_prueba.html",
    }

    with (
        patch.object(api.almacen, "URL", "postgresql://simulado"),
        patch.object(api.almacen, "existe_sesion", return_value=True),
        patch.object(
            api.almacen,
            "ultimo_informe",
            return_value=informe_guardado,
        ),
        patch.object(api, "run_graph") as graph,
    ):
        cliente = TestClient(api.app)
        cliente.cookies.set("aidm_sesion", sesion_id)

        respuesta = cliente.post(
            "/api/chat",
            json={
                "prompt": "Continuar",
                "history": [{"role": "user", "content": "Continuar"}],
            },
        )

        assert respuesta.status_code == 200
        assert respuesta.json()["completed"] is True
        assert respuesta.json()["report_html"] == informe_guardado["html"]
        assert respuesta.json()["filename"] == "informe_prueba.html"

        graph.assert_not_called()


def test_chat_aisla_sesiones_http():
    import api
    import sesion

    sesiones = [
        "123e4567-e89b-42d3-a456-426614174001",
        "123e4567-e89b-42d3-a456-426614174002",
    ]

    observadas = []

    def grafo_simulado(*args, **kwargs):
        observadas.append(sesion.actual())
        return {
            "assistant_response": "Respuesta de prueba",
            "completion_reached": False,
        }

    with (
        patch.object(api.almacen, "URL", "postgresql://simulado"),
        patch.object(api.almacen, "existe_sesion", return_value=True),
        patch.object(api.almacen, "ultimo_informe", return_value=None),
        patch.object(api, "run_graph", side_effect=grafo_simulado),
    ):
        for identificador in sesiones:
            cliente = TestClient(api.app)
            cliente.cookies.set("aidm_sesion", identificador)

            respuesta = cliente.post(
                "/api/chat",
                json={"prompt": "Hola", "history": []},
            )

            assert respuesta.status_code == 200
            assert respuesta.json()["reply"] == "Respuesta de prueba"

    assert observadas == sesiones
    assert sesion.actual() is None


def test_chat_dos_peticiones_http_simultaneas():
    import concurrent.futures
    import threading
    import time

    import api
    import sesion

    sesiones = [
        "123e4567-e89b-42d3-a456-426614174011",
        "123e4567-e89b-42d3-a456-426614174012",
    ]

    observadas = []
    bloqueo = threading.Lock()
    inicio = threading.Barrier(2)

    def grafo_simulado(*args, **kwargs):
        identificador = sesion.actual()

        with bloqueo:
            observadas.append(identificador)

        time.sleep(0.1)

        return {
            "assistant_response": f"Respuesta {identificador}",
            "completion_reached": False,
        }

    def enviar_peticion(identificador):
        cliente = TestClient(api.app)
        cliente.cookies.set("aidm_sesion", identificador)

        inicio.wait(timeout=10)

        respuesta = cliente.post(
            "/api/chat",
            json={"prompt": "Hola", "history": []},
        )

        return identificador, respuesta

    with (
        patch.object(api.almacen, "URL", "postgresql://simulado"),
        patch.object(api.almacen, "existe_sesion", return_value=True),
        patch.object(api.almacen, "ultimo_informe", return_value=None),
        patch.object(api, "run_graph", side_effect=grafo_simulado),
    ):
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            resultados = list(pool.map(enviar_peticion, sesiones))

    for identificador, respuesta in resultados:
        assert respuesta.status_code == 200
        assert respuesta.json()["reply"] == f"Respuesta {identificador}"

    assert len(observadas) == 2
    assert set(observadas) == set(sesiones)
    assert sesion.actual() is None
