import pytest

from agents import posicionamiento
import sesion


def test_posicionamiento_conserva_informe(monkeypatch):
    datos = {"area": "Analitica", "competidores": []}
    guardados = []

    monkeypatch.setattr(
        posicionamiento.almacen, "URL", "postgresql://simulado"
    )
    monkeypatch.setattr(
        posicionamiento, "_actual_por_sesion", {"sesion-a": 1}
    )
    monkeypatch.setattr(
        posicionamiento, "pedir", lambda *args: "{}"
    )
    monkeypatch.setattr(
        posicionamiento, "limpiar", lambda *args: datos
    )

    def guardar(sesion_id, resultado, *, informe_id):
        guardados.append((sesion_id, informe_id, resultado))
        return True

    monkeypatch.setattr(
        posicionamiento.almacen, "guardar_posicionamiento", guardar
    )

    token_sesion = sesion.SESION.set("sesion-a")
    token_informe = sesion.INFORME.set("informe-a")

    try:
        assert posicionamiento.trabajar({}, 1) == datos

        assert guardados == [
            ("sesion-a", "informe-a", datos)
        ]
    finally:
        sesion.INFORME.reset(token_informe)
        sesion.SESION.reset(token_sesion)


def test_posicionamiento_sin_informe_no_lanza_hilo(monkeypatch):
    monkeypatch.setattr(
        posicionamiento.almacen, "URL", "postgresql://simulado"
    )
    monkeypatch.delenv("AIDM_SIN_POSICIONAMIENTO", raising=False)

    def prohibido(*args, **kwargs):
        pytest.fail("No debe lanzar un hilo ni escribir archivos")

    monkeypatch.setattr(posicionamiento.sesion, "hilo", prohibido)
    monkeypatch.setattr(posicionamiento, "_borrar", prohibido)

    token_sesion = sesion.SESION.set("sesion-a")
    token_informe = sesion.INFORME.set(None)

    try:
        posicionamiento.lanzar({})
    finally:
        sesion.INFORME.reset(token_informe)
        sesion.SESION.reset(token_sesion)
