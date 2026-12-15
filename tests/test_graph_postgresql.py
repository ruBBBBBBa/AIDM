
import os
from unittest.mock import patch

import pytest


def test_plataforma_crea_informe_sin_duplicados():
    if not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    import almacen
    import graph
    import sesion

    sesion_id = almacen.crear_sesion()
    token = sesion.SESION.set(sesion_id)

    try:
        with (
            patch.object(graph.posicionamiento, "lanzar"),
            patch.object(
                graph,
                "elegir_plataforma",
                side_effect=lambda caso: caso,
            ),
            patch.object(graph.gateway, "escribir_cupos"),
            patch.object(graph.progreso, "pintar_pendiente"),
            patch.object(graph.progreso, "avanzar"),
        ):
            graph.plataforma_node({"problem_case": {}})
            graph.plataforma_node({"problem_case": {}})
    finally:
        sesion.SESION.reset(token)

    with almacen._conexion() as con:
        cantidad = con.execute(
            "SELECT COUNT(*) FROM informes WHERE sesion_id = %s",
            (sesion_id,),
        ).fetchone()[0]

    assert cantidad == 1
    assert almacen.ultimo_informe(sesion_id)["estado"] == "generando"


def test_progreso_y_avisos_independientes():
    import api
    import almacen
    import sesion

    if not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    sesion_a = almacen.crear_sesion()
    sesion_b = almacen.crear_sesion()

    almacen.empezar_informe(sesion_a)
    almacen.empezar_informe(sesion_b)

    def actualizar(sesion_id, fraccion, mensaje):
        token = sesion.SESION.set(sesion_id)
        try:
            api.pintar_progreso(fraccion, mensaje)
            api.avisar(f"Aviso {mensaje}")
        finally:
            sesion.SESION.reset(token)

    actualizar(sesion_a, 0.25, "Empresa A")
    actualizar(sesion_b, 0.75, "Empresa B")

    informe_a = almacen.ultimo_informe(sesion_a)
    informe_b = almacen.ultimo_informe(sesion_b)

    assert informe_a["fraccion"] == pytest.approx(0.25)
    assert informe_b["fraccion"] == pytest.approx(0.75)

    assert informe_a["texto_progreso"] == "Empresa A"
    assert informe_b["texto_progreso"] == "Empresa B"

    assert "Aviso Empresa A" in informe_a["avisos"]
    assert "Aviso Empresa B" in informe_b["avisos"]

    assert "Aviso Empresa B" not in informe_a["avisos"]
    assert "Aviso Empresa A" not in informe_b["avisos"]


def test_posicionamiento_independiente_por_sesion():
    from unittest.mock import patch

    import almacen
    import sesion
    from agents import posicionamiento as pos

    if not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    sesion_a = almacen.crear_sesion()
    sesion_b = almacen.crear_sesion()

    almacen.empezar_informe(sesion_a)
    almacen.empezar_informe(sesion_b)

    datos_a = {
        "cliente": "Empresa A",
        "competidores": [],
    }
    datos_b = {
        "cliente": "Empresa B",
        "competidores": [],
    }

    def ejecutar(sesion_id, numero, datos):
        token = sesion.SESION.set(sesion_id)

        try:
            with (
                patch.object(pos, "pedir", return_value="{}"),
                patch(
                    "agents.discovery_agent_logic._leer_json",
                    return_value=datos,
                ),
                patch.object(pos, "limpiar", return_value=datos),
            ):
                return pos.trabajar({}, numero)
        finally:
            sesion.SESION.reset(token)

    try:
        with pos._cerrojo:
            pos._actual_por_sesion[sesion_a] = 1
            pos._actual_por_sesion[sesion_b] = 1

        assert ejecutar(sesion_a, 1, datos_a) == datos_a
        assert ejecutar(sesion_b, 1, datos_b) == datos_b

        assert almacen.leer_posicionamiento(sesion_a) == datos_a
        assert almacen.leer_posicionamiento(sesion_b) == datos_b

        # Una ejecución antigua de A ya no puede guardar.
        with pos._cerrojo:
            pos._actual_por_sesion[sesion_a] = 2

        datos_antiguos = {
            "cliente": "Resultado antiguo",
            "competidores": [],
        }

        assert ejecutar(sesion_a, 1, datos_antiguos) is None

        assert almacen.leer_posicionamiento(sesion_a) == datos_a
        assert almacen.leer_posicionamiento(sesion_b) == datos_b

        # La ejecución nueva de A sí puede actualizar.
        datos_nuevos = {
            "cliente": "Empresa A actualizada",
            "competidores": [],
        }

        assert ejecutar(sesion_a, 2, datos_nuevos) == datos_nuevos

        assert almacen.leer_posicionamiento(sesion_a) == datos_nuevos
        assert almacen.leer_posicionamiento(sesion_b) == datos_b

    finally:
        with pos._cerrojo:
            pos._actual_por_sesion.pop(sesion_a, None)
            pos._actual_por_sesion.pop(sesion_b, None)
