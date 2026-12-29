import threading
from concurrent.futures import ThreadPoolExecutor

import gateway
import sesion


def test_consumo_sesiones_independientes(monkeypatch):
    monkeypatch.setattr(gateway, "_consumo", {})
    monkeypatch.setattr(gateway, "_consumo_sesiones", {})
    monkeypatch.setattr(gateway, "_config", lambda: {})
    monkeypatch.setattr(gateway, "cupos_gemini", lambda *args: [])

    registros = []
    barrera = threading.Barrier(2)

    monkeypatch.setattr(
        gateway, "_escribir",
        lambda texto: registros.append((sesion.actual(), texto))
    )

    def ejecutar(identificador, modelo, tokens, reiniciar):
        token = sesion.SESION.set(identificador)

        try:
            gateway._sumar(modelo, tokens, 10)
            barrera.wait(timeout=10)
            gateway.resumen_consumo(reiniciar=reiniciar)
        finally:
            sesion.SESION.reset(token)

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(
            ejecutar, "sesion-a", "modelo-a", 100, True
        )
        b = pool.submit(
            ejecutar, "sesion-b", "modelo-b", 200, False
        )

        a.result(timeout=20)
        b.result(timeout=20)

    logs = dict(registros)

    assert "modelo-a" in logs["sesion-a"]
    assert "modelo-b" not in logs["sesion-a"]

    assert "modelo-b" in logs["sesion-b"]
    assert "modelo-a" not in logs["sesion-b"]

    assert "sesion-a" not in gateway._consumo_sesiones
    assert gateway._consumo_sesiones["sesion-b"]["modelo-b"]["entrada"] == 200
    assert gateway._consumo == {}


def test_limite_acumuladores_sesiones(monkeypatch):
    monkeypatch.setattr(gateway, "_consumo_sesiones", {})
    monkeypatch.setattr(gateway, "MAX_SESIONES_CONSUMO", 2)

    for identificador in ("a", "b", "a", "c"):
        token = sesion.SESION.set(identificador)

        try:
            gateway._sumar("modelo-prueba", 100, 10)
        finally:
            sesion.SESION.reset(token)

    assert set(gateway._consumo_sesiones) == {"a", "c"}
    assert gateway._consumo_sesiones["a"]["modelo-prueba"]["llamadas"] == 2
