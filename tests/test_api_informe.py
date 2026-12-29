
from unittest.mock import patch

from fastapi.testclient import TestClient


from contextlib import nullcontext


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
        patch.object(
            api.almacen, "bloqueo_generacion",
            side_effect=lambda sesion: nullcontext(True)
        ),
        patch.object(
            api.almacen, "recuperar_informes_interrumpidos",
            return_value=0
        ),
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
        patch.object(
            api.almacen, "bloqueo_generacion",
            side_effect=lambda sesion: nullcontext(True)
        ),
        patch.object(
            api.almacen, "recuperar_informes_interrumpidos",
            return_value=0
        ),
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
        patch.object(
            api.almacen, "bloqueo_generacion",
            side_effect=lambda sesion: nullcontext(True)
        ),
        patch.object(
            api.almacen, "recuperar_informes_interrumpidos",
            return_value=0
        ),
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


def test_caso_aislado_por_sesion():
    import api

    sesion_a = "123e4567-e89b-42d3-a456-426614174021"
    sesion_b = "123e4567-e89b-42d3-a456-426614174022"

    casos = {
        sesion_a: {"cliente": "Empresa A"},
        sesion_b: {"cliente": "Empresa B"},
    }

    def leer_caso_simulado(sesion_id):
        return casos[sesion_id]

    with (
        patch.object(api.almacen, "URL", "postgresql://simulado"),
        patch.object(
            api.almacen, "bloqueo_generacion",
            side_effect=lambda sesion: nullcontext(True)
        ),
        patch.object(
            api.almacen, "recuperar_informes_interrumpidos",
            return_value=0
        ),
        patch.object(api.almacen, "existe_sesion", return_value=True),
        patch.object(
            api.almacen,
            "leer_caso",
            side_effect=leer_caso_simulado,
        ),
    ):
        cliente_a = TestClient(api.app)
        cliente_a.cookies.set("aidm_sesion", sesion_a)

        cliente_b = TestClient(api.app)
        cliente_b.cookies.set("aidm_sesion", sesion_b)

        respuesta_a = cliente_a.get("/api/caso")
        respuesta_b = cliente_b.get("/api/caso")

    assert respuesta_a.status_code == 200
    assert respuesta_b.status_code == 200

    assert respuesta_a.json() == {"cliente": "Empresa A"}
    assert respuesta_b.json() == {"cliente": "Empresa B"}


def test_informes_independientes_por_sesion():
    import api

    sesion_a = "123e4567-e89b-42d3-a456-426614174031"
    sesion_b = "123e4567-e89b-42d3-a456-426614174032"

    informes = {
        sesion_a: {
            "report_html": "<h1>Informe Empresa A</h1>",
            "filename": "informe_a.html",
        },
        sesion_b: {
            "report_html": "<h1>Informe Empresa B</h1>",
            "filename": "informe_b.html",
        },
    }

    def informe_simulado(sesion_id):
        return informes.get(sesion_id)

    with (
        patch.object(api.almacen, "URL", "postgresql://simulado"),
        patch.object(
            api.almacen, "bloqueo_generacion",
            side_effect=lambda sesion: nullcontext(True)
        ),
        patch.object(
            api.almacen, "recuperar_informes_interrumpidos",
            return_value=0
        ),
        patch.object(api.almacen, "existe_sesion", return_value=True),
        patch.object(
            api,
            "_informe_terminado",
            side_effect=informe_simulado,
        ),
    ):
        cliente_a = TestClient(api.app)
        cliente_a.cookies.set("aidm_sesion", sesion_a)

        cliente_b = TestClient(api.app)
        cliente_b.cookies.set("aidm_sesion", sesion_b)

        respuesta_a = cliente_a.get("/api/informe")
        respuesta_b = cliente_b.get("/api/informe")

    assert respuesta_a.status_code == 200
    assert respuesta_b.status_code == 200

    assert respuesta_a.json() == informes[sesion_a]
    assert respuesta_b.json() == informes[sesion_b]

    assert "Empresa B" not in respuesta_a.json()["report_html"]
    assert "Empresa A" not in respuesta_b.json()["report_html"]


def test_estado_independiente_por_sesion():
    import api

    sesion_a = "123e4567-e89b-42d3-a456-426614174041"
    sesion_b = "123e4567-e89b-42d3-a456-426614174042"

    informes = {
        sesion_a: {
            "estado": "generando",
            "fraccion": 0.25,
            "texto_progreso": "Preparando Empresa A",
            "avisos": ["Aviso Empresa A"],
        },
        sesion_b: {
            "estado": "generando",
            "fraccion": 0.75,
            "texto_progreso": "Preparando Empresa B",
            "avisos": ["Aviso Empresa B"],
        },
    }

    with (
        patch.object(api.almacen, "URL", "postgresql://simulado"),
        patch.object(
            api.almacen, "bloqueo_generacion",
            side_effect=lambda sesion: nullcontext(True)
        ),
        patch.object(
            api.almacen, "recuperar_informes_interrumpidos",
            return_value=0
        ),
        patch.object(api.almacen, "existe_sesion", return_value=True),
        patch.object(
            api.almacen,
            "ultimo_informe",
            side_effect=lambda sesion_id: informes.get(sesion_id),
        ),
    ):
        cliente_a = TestClient(api.app)
        cliente_a.cookies.set("aidm_sesion", sesion_a)

        cliente_b = TestClient(api.app)
        cliente_b.cookies.set("aidm_sesion", sesion_b)

        respuesta_a = cliente_a.get("/api/estado")
        respuesta_b = cliente_b.get("/api/estado")

    assert respuesta_a.status_code == 200
    assert respuesta_b.status_code == 200

    estado_a = respuesta_a.json()
    estado_b = respuesta_b.json()

    assert estado_a["fraccion"] == 0.25
    assert estado_b["fraccion"] == 0.75

    assert estado_a["texto"] == "Preparando Empresa A"
    assert estado_b["texto"] == "Preparando Empresa B"

    assert estado_a["avisos"] == [
        {"id": 1, "texto": "Aviso Empresa A"}
    ]
    assert estado_b["avisos"] == [
        {"id": 1, "texto": "Aviso Empresa B"}
    ]

    assert estado_a["generando_informe"] is True
    assert estado_b["generando_informe"] is True


def test_reset_crea_sesion_sin_borrar_anterior():
    import api

    sesion_anterior = "123e4567-e89b-42d3-a456-426614174051"
    sesion_nueva = "123e4567-e89b-42d3-a456-426614174052"

    with (
        patch.object(api.almacen, "URL", "postgresql://simulado"),
        patch.object(
            api.almacen, "bloqueo_generacion",
            side_effect=lambda sesion: nullcontext(True)
        ),
        patch.object(
            api.almacen, "recuperar_informes_interrumpidos",
            return_value=0
        ),
        patch.object(
            api.almacen,
            "crear_sesion",
            return_value=sesion_nueva,
        ) as crear,
        patch.object(api.almacen, "guardar_caso") as guardar,
    ):
        cliente = TestClient(api.app)
        cliente.cookies.set("aidm_sesion", sesion_anterior)

        respuesta = cliente.post("/api/reset")

        assert respuesta.status_code == 200
        assert respuesta.json()["ok"] is True
        assert respuesta.json()["sesion_id"] == sesion_nueva

        assert respuesta.cookies.get("aidm_sesion") == sesion_nueva

        crear.assert_called_once()
        guardar.assert_not_called()


def test_posicionamiento_independiente_por_sesion():
    import api

    sesion_a = "123e4567-e89b-42d3-a456-426614174061"
    sesion_b = "123e4567-e89b-42d3-a456-426614174062"

    posicionamientos = {
        sesion_a: {"plataforma": "Azure", "cliente": "Empresa A"},
        sesion_b: {"plataforma": "AWS", "cliente": "Empresa B"},
    }

    with (
        patch.object(api.almacen, "URL", "postgresql://simulado"),
        patch.object(
            api.almacen, "bloqueo_generacion",
            side_effect=lambda sesion: nullcontext(True)
        ),
        patch.object(
            api.almacen, "recuperar_informes_interrumpidos",
            return_value=0
        ),
        patch.object(api.almacen, "existe_sesion", return_value=True),
        patch.object(
            api.almacen,
            "leer_posicionamiento",
            side_effect=lambda sesion_id: posicionamientos.get(sesion_id),
        ),
    ):
        cliente_a = TestClient(api.app)
        cliente_a.cookies.set("aidm_sesion", sesion_a)

        cliente_b = TestClient(api.app)
        cliente_b.cookies.set("aidm_sesion", sesion_b)

        respuesta_a = cliente_a.get("/api/posicionamiento")
        respuesta_b = cliente_b.get("/api/posicionamiento")

    assert respuesta_a.status_code == 200
    assert respuesta_b.status_code == 200

    assert respuesta_a.json() == posicionamientos[sesion_a]
    assert respuesta_b.json() == posicionamientos[sesion_b]

    assert respuesta_a.json() != respuesta_b.json()



def test_postgresql_no_modifica_estado_local(monkeypatch):
    from copy import deepcopy
    from contextlib import nullcontext
    from unittest.mock import patch
    from uuid import uuid4

    from fastapi.testclient import TestClient
    import api

    estado_local = {
        "ocupado": False,
        "generando_informe": False,
        "fraccion": 0.25,
        "texto": "Estado local",
        "avisos": [],
        "completado": False,
    }

    informe_local = {
        "report_html": "<html>Informe local</html>",
        "filename": "local.html",
    }

    original_estado = deepcopy(estado_local)
    original_informe = deepcopy(informe_local)

    monkeypatch.setattr(api, "estado", estado_local)
    monkeypatch.setattr(api, "informe", informe_local)

    sesion_id = str(uuid4())
    html = "<html>Informe PostgreSQL</html>"

    with (
        patch.object(api.almacen, "URL", "postgresql://simulado"),
        patch.object(api.almacen, "existe_sesion", return_value=True),
        patch.object(api.almacen, "ultimo_informe", return_value=None),
        patch.object(
            api.almacen, "bloqueo_generacion",
            side_effect=lambda sesion: nullcontext(True),
        ),
        patch.object(api, "_leer_informe", return_value=html),
        patch.object(api.almacen, "guardar_informe_completo") as guardar,
        patch.object(api, "run_graph") as grafo,
    ):
        cliente = TestClient(api.app)
        cliente.cookies.set(api.COOKIE_SESION, sesion_id)

        grafo.return_value = {
            "completion_reached": True,
            "assistant_response": "Informe terminado",
            "problem_case": {
                "nombre_del_cliente": {"value": "Cliente PostgreSQL"}
            },
        }

        respuesta = cliente.post(
            "/api/chat", json={"prompt": "Prueba", "history": []}
        )

        assert respuesta.status_code == 200
        assert respuesta.json()["completed"]
        assert respuesta.json()["report_html"] == html

        guardar.assert_called_once_with(
            sesion_id, html, respuesta.json()["filename"]
        )

        assert api.estado == original_estado
        assert api.informe == original_informe

        grafo.side_effect = RuntimeError("Fallo simulado")

        respuesta = cliente.post(
            "/api/chat", json={"prompt": "Otra prueba", "history": []}
        )

        assert respuesta.json()["error"] == api.MENSAJE_ERROR_CHAT
        assert api.estado == original_estado
        assert api.informe == original_informe
