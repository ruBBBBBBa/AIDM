import asyncio
import logging
from datetime import datetime, timezone

import pytest
import gateway


CF = "cloudflare/@cf/openai/gpt-oss-120b"
CF2 = "cloudflare/@cf/mistralai/mistral-small-3.1-24b-instruct"
GEMINI = "gemini/gemini-3.5-flash-lite"
GROQ = "groq/openai/gpt-oss-120b"

ERROR = "You have used up your daily free allocation of 10,000 neurons"


@pytest.fixture(autouse=True)
def aislar_cupo(tmp_path, monkeypatch):
    monkeypatch.setattr(
        gateway,
        "CUPOS_CLOUDFLARE_PATH",
        tmp_path / "cupo_cloudflare.json",
    )
    monkeypatch.setattr(gateway, "_dia_cloudflare_agotado", None)


def test_detectar_cupo_diario():
    assert gateway.sin_cupo_cloudflare(ERROR)
    assert not gateway.sin_cupo_cloudflare("Rate limit exceeded")
    assert not gateway.sin_cupo_cloudflare("Service unavailable")


def test_persistencia_y_reinicio_utc(monkeypatch):
    antes = datetime(2026, 12, 29, 23, 59, tzinfo=timezone.utc)
    despues = datetime(2026, 12, 30, 0, 1, tzinfo=timezone.utc)

    gateway._anotar_cloudflare(antes)
    assert gateway.cloudflare_agotado(antes)

    monkeypatch.setattr(gateway, "_dia_cloudflare_agotado", None)

    assert gateway.cloudflare_agotado(antes)
    assert not gateway.cloudflare_agotado(despues)


def test_no_reintentar_cupo_diario():
    assert gateway.sin_reintentar(CF, ERROR)
    assert gateway.cloudflare_agotado()
    assert not gateway.sin_reintentar(CF, "Temporary rate limit")


def test_eliminar_reservas_cloudflare():
    gateway._anotar_cloudflare()

    llamada = {
        "model": GEMINI,
        "fallbacks": [
            {"model": CF},
            {"model": CF2},
            {"model": GROQ},
        ],
    }

    resultado = gateway._sin_cloudflare_agotado(llamada)

    assert resultado["fallbacks"] == [{"model": GROQ}]
    assert len(llamada["fallbacks"]) == 3


def test_promover_otro_proveedor():
    gateway._anotar_cloudflare()

    resultado = gateway._sin_cloudflare_agotado({
        "model": CF,
        "max_tokens": 8192,
        "fallbacks": [
            {"model": CF2},
            {"model": GROQ, "max_tokens": 4096},
        ],
    })

    assert resultado["model"] == GROQ
    assert resultado["max_tokens"] == 4096


def test_sin_reservas_disponibles():
    gateway._anotar_cloudflare()

    with pytest.raises(gateway.litellm.RateLimitError):
        gateway._sin_cloudflare_agotado({
            "model": CF,
            "fallbacks": [{"model": CF2}],
        })


def test_cupo_disponible_no_modifica():
    llamada = {
        "model": CF,
        "fallbacks": [{"model": CF2}],
    }

    assert gateway._sin_cloudflare_agotado(llamada) == llamada


def test_seleccion_de_modelos(monkeypatch):
    gateway._anotar_cloudflare()
    monkeypatch.setattr(gateway, "_fuera_de_juego", lambda: set())

    config = {
        "perfiles": {"prueba": [CF, CF2, GEMINI]},
        "tareas": {"prueba_cf": "prueba"},
    }

    _, modelos = gateway.modelos_de("prueba_cf", config)

    assert modelos == [GEMINI]


def test_filtro_detecta_error_de_reserva():
    registro = logging.LogRecord(
        "LiteLLM",
        logging.ERROR,
        __file__,
        1,
        f"Fallback attempt failed for model {CF}: litellm.RateLimitError: {ERROR}",
        (),
        None,
    )

    gateway._FiltroDeLiteLLM().filter(registro)

    assert gateway.cloudflare_agotado()


def test_async_bloquea_siguientes_modelos(monkeypatch):
    llamadas = []

    async def original(*args, **kwargs):
        llamadas.append(kwargs["model"])
        raise RuntimeError(ERROR)

    monkeypatch.setattr(
        gateway._acompletion_con_turno,
        "original",
        original,
    )

    monkeypatch.setattr(
        gateway,
        "_esperar_turno",
        lambda kwargs: 0,
    )

    with pytest.raises(RuntimeError):
        asyncio.run(
            gateway._acompletion_con_turno(model=CF)
        )

    assert gateway.cloudflare_agotado()

    with pytest.raises(gateway.litellm.RateLimitError):
        asyncio.run(
            gateway._acompletion_con_turno(model=CF2)
        )

    assert llamadas == [CF]
