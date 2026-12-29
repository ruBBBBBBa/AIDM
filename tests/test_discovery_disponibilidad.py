from concurrent.futures import Future
from copy import deepcopy

import pytest

from agents import discovery_agent_logic as discovery


@pytest.mark.parametrize("error", [
    "RateLimitError 429",
    "ServiceUnavailableError 503",
    "ConnectionError",
    None,
])
def test_discovery_no_disponible(monkeypatch, error):
    caso = {
        "status": "pending fields",
        "nombre_del_cliente": {"value": "Nortek Industrial"},
        "sector": {"value": ""},
    }

    original = deepcopy(caso)
    futuro = Future()
    llamadas = []

    monkeypatch.setattr(
        discovery, "load_problem_case", lambda: caso
    )

    monkeypatch.setattr(
        discovery, "_pedir_estado", lambda *args: futuro
    )

    monkeypatch.setattr(
        discovery, "_get_pending_fields",
        lambda caso: ["sector: Sector"]
    )

    monkeypatch.setattr(
        discovery.gateway, "modelo",
        lambda tarea: "modelo-prueba" if error else ""
    )

    def simular_llamada(*args, **kwargs):
        llamadas.append(kwargs)
        raise RuntimeError(error)

    monkeypatch.setattr(
        discovery.gateway, "completar", simular_llamada
    )

    def operacion_prohibida(*args, **kwargs):
        pytest.fail("No debe modificar el caso ni continuar el discovery")

    for nombre in (
        "_apply_plan",
        "_sync_status_with_content",
        "_guardar_campo_preguntado",
        "_sin_repetir",
        "_con_respuesta_cerrada",
    ):
        monkeypatch.setattr(discovery, nombre, operacion_prohibida)

    respuesta = discovery.run_agent("Somos una empresa industrial")

    assert respuesta == discovery.MENSAJE_IA_NO_DISPONIBLE
    assert caso == original
    assert futuro.cancelled()
    assert len(llamadas) == (1 if error else 0)

    if error:
        assert error not in respuesta
