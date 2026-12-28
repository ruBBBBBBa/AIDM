import pytest
import gateway


GROQ = "groq/openai/gpt-oss-120b"
CLOUDFLARE = "cloudflare/@cf/openai/gpt-oss-120b"
GEMINI = "gemini/gemini-3.6-flash"

MENSAJES = [{"role": "user", "content": "Proyecto simulado"}]


@pytest.fixture
def contador(monkeypatch):
    estado = {"entrada": 0}

    config = {
        "modelos": {
            GROQ: {
                "max_tokens": 4096,
                "tokens_por_minuto": 8000,
            }
        }
    }

    monkeypatch.setattr(gateway, "_config", lambda: config)
    monkeypatch.setattr(
        gateway.litellm,
        "token_counter",
        lambda **kw: estado["entrada"],
    )
    return estado


def test_groq_compatible(contador):
    contador["entrada"] = 3904

    llamada = {
        "model": GROQ,
        "messages": MENSAJES,
        "max_tokens": 4096,
    }

    assert gateway._sin_incompatibles_tpm(llamada) == llamada


def test_reserva_groq_incompatible(contador):
    contador["entrada"] = 7400

    llamada = {
        "model": GEMINI,
        "messages": MENSAJES,
        "fallbacks": [
            {"model": CLOUDFLARE, "max_tokens": 8192},
            {"model": GROQ, "max_tokens": 4096},
        ],
    }

    resultado = gateway._sin_incompatibles_tpm(llamada)

    assert resultado["fallbacks"] == [
        {"model": CLOUDFLARE, "max_tokens": 8192},
    ]
    assert len(llamada["fallbacks"]) == 2
    assert resultado["messages"] == MENSAJES


def test_promocionar_reserva_compatible(contador):
    contador["entrada"] = 7400

    resultado = gateway._sin_incompatibles_tpm({
        "model": GROQ,
        "messages": MENSAJES,
        "max_tokens": 4096,
        "num_retries": 0,
        "fallbacks": [
            {"model": CLOUDFLARE, "max_tokens": 8192},
        ],
    })

    assert resultado["model"] == CLOUDFLARE
    assert resultado["max_tokens"] == 8192
    assert resultado["messages"] == MENSAJES


def test_sin_modelos_compatibles(contador):
    contador["entrada"] = 7400

    with pytest.raises(ValueError, match="Ningun modelo candidato"):
        gateway._sin_incompatibles_tpm({
            "model": GROQ,
            "messages": MENSAJES,
            "max_tokens": 4096,
        })


def test_max_completion_tokens(contador):
    contador["entrada"] = 7000

    llamada = {
        "model": GROQ,
        "messages": MENSAJES,
        "max_completion_tokens": 1000,
    }

    assert gateway._sin_incompatibles_tpm(llamada) == llamada


def test_error_contador_no_bloquea(contador, monkeypatch):
    def fallar(**kwargs):
        raise RuntimeError("Contador no disponible")

    monkeypatch.setattr(gateway.litellm, "token_counter", fallar)

    llamada = {"model": GROQ, "messages": MENSAJES}

    assert gateway._sin_incompatibles_tpm(llamada) == llamada


def test_groq_tpm_no_reintenta_ni_bloquea():
    class Error429(Exception):
        status_code = 429

    error = Error429("Request too large: Limit 8000 TPM, Requested 11505")
    saltados = set(gateway._saltados)
    apartados = dict(gateway._apartados)

    assert gateway.sin_reintentar(GROQ, error)
    assert set(gateway._saltados) == saltados
    assert gateway._apartados == apartados

    assert not gateway.sin_reintentar(
        GROQ, Error429("Temporary rate limit exceeded")
    )
