"""Gateway de modelos: cada tarea de AIDM pide aquí su modelo.

Cada tarea tiene un perfil según el trabajo que hace (extracción, cálculo, redacción…), y cada perfil es una lista
de modelos en orden: se usa el primero y los demás son sus reservas, de otros proveedores, por si falla, se queda
sin cupo gratuito o tarda más de lo que permite el yaml. Todo está en data_structures/modelos.yaml; en el .env solo
van las claves de los proveedores.

Para probar otro modelo en una tarea sin tocar el yaml, ponlo en el .env como MODELO_<TAREA>: va primero y las
reservas del perfil siguen detrás.
    MODELO_COSTES=gemini/gemini-3.6-flash

Cada llamada deja una línea «[gateway]» en el log, con la tarea, el modelo que ha respondido (o la reserva), los
tokens y los segundos, y avisa si la respuesta se ha cortado por el límite de tokens. Al acabar el informe, la
línea «[gateway] Consumo de la ejecución» suma los tokens de cada modelo, lo que costarían pagando y lo que se ha
gastado de los cupos gratuitos (precios y cupos, en el yaml). Con GRABAR_LLAMADAS=1 en el
.env, además se guardan los prompts y las respuestas en pruebas_modelos/grabaciones/, para compararlos con
pruebas_modelos/comparar.py. Llevan datos del cliente: esa carpeta no se sube.
"""
import asyncio
import concurrent.futures
import contextvars
import json
import logging
import os
import re
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

# Fallo 66: nada de red al arrancar ni en cada ejecución. Van antes de importar LiteLLM y CrewAI, que los leen al cargarse.
# LiteLLM bajaba de GitHub su tabla de modelos en cada arranque (hasta 5 s, más con el proxy de la empresa); la que trae
# instalada tiene todos los del yaml. CrewAI mandaba sus trazas a telemetry.crewai.com en cada crew.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
os.environ.setdefault("CREWAI_DISABLE_TELEMETRY", "true")
os.environ.setdefault("OTEL_SDK_DISABLED", "true")

import litellm
import yaml
from crewai import LLM
from dotenv import load_dotenv
import almacen
import sesion
load_dotenv(".env")
from zoneinfo import ZoneInfo

MODELOS_PATH = Path("data_structures/modelos.yaml")
GRABACIONES = Path("pruebas_modelos/grabaciones")
TIMEOUT = 300  # segundos por llamada si el yaml no dice otra cosa; el 3 nov, el equipo esperó 2 × 600 s a Gemini
_VARIABLE = re.compile(r"\$\{(\w+)\}")


class ModeloDeTarea(str):
    """El nombre del modelo, que se usa como un texto normal, pero que recuerda su tarea y sus reservas: así
    build_llm() y parametros() les ponen las reservas del perfil y la etiqueta con que se registra cada llamada."""

    def __new__(cls, nombre: str, tarea: str = "", reservas: tuple[str, ...] = ()):
        modelo = super().__new__(cls, nombre)
        modelo.tarea = tarea
        modelo.reservas = tuple(reservas)
        return modelo


def _config() -> dict:
    """Se lee en cada llamada: un cambio en el yaml vale para la siguiente ejecución, sin reiniciar Streamlit."""
    with open(MODELOS_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _resolver(valor) -> str:
    """«${VARIABLE}» → su valor en el .env; un nombre de modelo se queda igual."""
    return _VARIABLE.sub(lambda m: os.getenv(m.group(1), ""), str(valor or "")).strip()


def _escribir(linea: str) -> None:
    """Una línea entera de una vez y sin esperar: con el log en un archivo, print() las dejaba en el búfer y salían
    desordenadas respecto a los avisos de LiteLLM."""
    sys.stdout.write(linea + "\n")
    sys.stdout.flush()


def contenido_activo() -> bool:
    """Fallo 13: con AIDM_LOG_CONTENIDO=1 el log puede llevar lo que dice el cliente y lo que escribe el modelo. Apagada
    por defecto (en Azure, los logs van a Monitor). Se mira en cada llamada, como GRABAR_LLAMADAS."""
    return os.getenv("AIDM_LOG_CONTENIDO", "").strip().lower() in ("1", "si", "sí", "true")


def log_contenido(etiqueta: str, texto) -> None:
    """Fallo 13: escribe `texto` (datos del cliente) en el log solo si AIDM_LOG_CONTENIDO está activa."""
    if contenido_activo():
        _escribir(f"[{etiqueta}] (contenido, AIDM_LOG_CONTENIDO=1)\n{texto}")


# --- Fallo 95: un modelo que no está en el plan del proveedor se salta ---
# El 14 nov, Mistral Large 4 contestó 403 «This model is not available in your subscription tier» (tier_not_allowed)
# en las 7 llamadas de redacción; LiteLLM reintentó cada una dos veces antes de pasar a Gemini. Ese error no se arregla
# repitiendo: no se reintenta, el modelo se salta durante el resto del proceso y el log lo dice una sola vez.
_FUERA_DEL_PLAN = re.compile(r"tier_not_allowed|not available in your subscription tier|billing_no_api_budget_configured|You need a subscription|payment method is required", re.IGNORECASE)
_saltados: dict[str, str] = {}  # modelo → por qué se salta
_bloqueo_saltados = threading.Lock()


def fuera_del_plan(error) -> bool:
    return bool(_FUERA_DEL_PLAN.search(str(error)))


def _saltar(modelo, error) -> None:
    """Fallo 95: apunta el modelo como fuera del plan y lo dice en el log, solo la primera vez."""
    modelo = str(modelo or "")
    if not modelo:
        return
    with _bloqueo_saltados:
        if modelo in _saltados:
            return
        _saltados[modelo] = "403 tier_not_allowed"
    _escribir(f"[gateway] {modelo} no está en el plan de su proveedor (403 tier_not_allowed: «not available in your "
              "subscription tier»): no se reintenta y se salta durante el resto del proceso")


# --- Fallo 100: el 503 y el 429 por minuto de Gemini no se reintentan en el mismo modelo ---
# El 17 nov, 3.6 Flash dio 503 («high demand») desde las 09:27. LiteLLM reintentó cada llamada 2 veces en el mismo
# modelo (3 peticiones por llamada), el cupo del día se acabó a las 09:32 sin una respuesta buena, y el limitador del 96,
# que cuenta una petición por llamada, no llegaba a todas: salieron también 429 por minuto. Ninguno de los dos se arregla
# repitiendo en el momento: la llamada pasa a la reserva sin reintentar y, con el 503, el modelo se aparta unos minutos
# («apartar_minutos» en el yaml; 5 si no lo dice) para que las siguientes llamadas ni lo prueben.
_SOBRECARGA = re.compile(r"\b503\b|UNAVAILABLE|high demand|ServiceUnavailable|overloaded", re.IGNORECASE)
_LIMITE_POR_MINUTO = re.compile(r"PerMinute|per minute", re.IGNORECASE)
APARTAR_MINUTOS = 5
_apartados: dict[str, float] = {}  # modelo → hora (time.monotonic) hasta la que se aparta
_bloqueo_apartados = threading.Lock()


def motivo_sin_reintento(modelo, error) -> str:
    """Fallo 100: «503 (alta demanda)» o «429 por minuto» si el error es de un modelo de Gemini y no se arregla
    repitiendo en el mismo modelo; "" en cualquier otro caso (esos siguen con los reintentos del yaml). El 429 del
    cupo diario no entra aquí: lo trata el fallo 92."""
    texto, codigo = str(error), getattr(error, "status_code", None)
    es_429 = codigo == 429 or re.search(r"\b429\b|RESOURCE_EXHAUSTED|RateLimit", texto, re.IGNORECASE)
    # Fallo 112: el 18 nov, ministral dio 429 en el discovery y LiteLLM lo reintentó 3 veces (unos 8 s) antes de pasar a
    # Flash-Lite, que respondió igualmente. Un 429 de Mistral pasa a la reserva sin reintentar.
    if (
        str(modelo or "").startswith("groq/")
        and es_429
        and re.search(r"request too large", texto, re.IGNORECASE)
        and re.search(r"TPM|tokens per minute", texto, re.IGNORECASE)
    ):
        return "429 (peticion supera el limite TPM)"

    if str(modelo or "").startswith("cloudflare/") and sin_cupo_cloudflare(error):
        return "429 (cupo diario Cloudflare)"

    if str(modelo or "").startswith("mistral/"):
        return "429 (límite de velocidad)" if es_429 else ""
    if not str(modelo or "").startswith("gemini/"):
        return ""
    if codigo == 503 or _SOBRECARGA.search(texto):
        return "503 (alta demanda)"
    if es_429 and _LIMITE_POR_MINUTO.search(texto) and not _CUPO_DIARIO.search(texto):
        return "429 por minuto"
    return ""


def _minutos_apartado(modelo, config: dict | None = None) -> float:
    """Los minutos que se aparta un modelo tras un 503: los del yaml (los suyos o los de su proveedor) o 5."""
    config = config if config is not None else _config()
    proveedor = str(modelo).partition("/")[0]
    reglas = {**((config.get("proveedores") or {}).get(proveedor) or {}),
              **((config.get("modelos") or {}).get(str(modelo)) or {})}
    try:
        return float(reglas.get("apartar_minutos", APARTAR_MINUTOS))
    except (TypeError, ValueError):
        return float(APARTAR_MINUTOS)


def _apartados_vigentes(ahora: float | None = None) -> set[str]:
    """Los modelos apartados por un 503 que aún no han cumplido su tiempo."""
    ahora = time.monotonic() if ahora is None else ahora
    with _bloqueo_apartados:
        for m in [m for m, hasta in _apartados.items() if hasta <= ahora]:
            del _apartados[m]
        return set(_apartados)


def sin_reintentar(modelo, error, ahora: float | None = None) -> bool:
    """Fallo 100: True si el error es de los que no se reintentan en el mismo modelo (503 o 429 por minuto de
    Gemini). Con el 503, además, aparta el modelo unos minutos, y el log lo dice una sola vez por apartado."""
    motivo = motivo_sin_reintento(modelo, error)
    if not motivo:
        return False
    if motivo == "429 (cupo diario Cloudflare)":
        _anotar_cloudflare()
        return True

    modelo, minutos = str(modelo), 0.0
    nuevo = True
    if motivo.startswith("503"):
        try:
            minutos = _minutos_apartado(modelo)
        except Exception:
            minutos = float(APARTAR_MINUTOS)
        ahora = time.monotonic() if ahora is None else ahora
        with _bloqueo_apartados:
            nuevo = _apartados.get(modelo, 0.0) <= ahora
            _apartados[modelo] = max(_apartados.get(modelo, 0.0), ahora + minutos * 60)
    if nuevo:
        aparte = f"; se aparta {minutos:g} minutos".replace(".", ",") if minutos > 0 else ""
        _escribir(f"[gateway] {modelo} dio {motivo}: no se reintenta en el mismo modelo{aparte}")
    return True


def _fuera_de_juego() -> set[str]:
    """Fallo 95: los modelos fuera del plan. Fallo 99: y los de Gemini con el cupo del día agotado, hasta las 00:00 PT. El
    16 nov, con gemini-3.6-flash agotado, cada llamada lo seguía probando primero y el limitador del 96 hacía esperar
    hasta 90 s a las fases del roadmap por un hueco de ese modelo."""
    try:
        agotados = {m for m, n, limite, agotado in cupos_gemini() if agotado or n >= limite}
    except Exception:
        agotados = set()
    for modelo in agotados:
        _avisar_agotado(modelo)
    return set(_saltados) | agotados | _apartados_vigentes()  # fallo 100: y los apartados por un 503


_avisados_agotados: set[str] = set()


def _avisar_agotado(modelo: str) -> None:
    """Fallo 99: una sola línea en el log por modelo agotado."""
    with _bloqueo_saltados:
        if modelo in _avisados_agotados:
            return
        _avisados_agotados.add(modelo)
    _, reinicio = _cupo_gemini()
    _escribir(f"[gateway] {modelo} ha agotado el cupo del día: se salta hasta las {reinicio} PT, sin esperar turno")

def _sin_saltados(kwargs: dict) -> dict:
    """Fallo 95: la llamada sin los modelos saltados; si el primero lo está, va la primera reserva que no lo esté, con
    sus reglas. Si lo están todos, la llamada se queda como está y el error se verá. Fallo 99: también sin los que han
    agotado el cupo del día."""
    fuera = _fuera_de_juego()
    if not fuera:
        return kwargs
    reservas = [r if isinstance(r, dict) else {"model": str(r)} for r in kwargs.get("fallbacks") or []]
    quedan = [r for r in reservas if str(r.get("model")) not in fuera]
    if str(kwargs.get("model", "")) not in fuera:
        return {**kwargs, "fallbacks": quedan} if len(quedan) != len(reservas) else kwargs
    if not quedan:
        return kwargs
    nuevos = {k: v for k, v in kwargs.items() if k not in ("num_retries", "timeout", "max_tokens", "fallbacks")}
    nuevos.update(quedan[0])
    if quedan[1:]:
        nuevos["fallbacks"] = quedan[1:]
    return nuevos




def _error_cloudflare_local(modelo: str):
    return litellm.RateLimitError(
        "Cloudflare daily free allocation of 10000 neurons exhausted. "
        "Local gateway exclusion until 00:00 UTC.",
        llm_provider="cloudflare",
        model=modelo,
    )


def _sin_cloudflare_agotado(kwargs: dict) -> dict:
    if not cloudflare_agotado():
        return kwargs

    modelo = str(kwargs.get("model", ""))

    reservas = [
        r if isinstance(r, dict) else {"model": str(r)}
        for r in kwargs.get("fallbacks") or []
    ]

    quedan = [
        r for r in reservas
        if not str(r.get("model", "")).startswith("cloudflare/")
    ]

    if not modelo.startswith("cloudflare/"):
        if len(quedan) == len(reservas):
            return kwargs

        resultado = dict(kwargs)

        if quedan:
            resultado["fallbacks"] = quedan
        else:
            resultado.pop("fallbacks", None)

        return resultado

    if not quedan:
        raise _error_cloudflare_local(modelo)

    base = {
        k: v for k, v in kwargs.items()
        if k not in (
            "num_retries", "timeout", "max_tokens",
            "max_completion_tokens", "fallbacks",
        )
    }

    resultado = {**base, **quedan[0]}

    if quedan[1:]:
        resultado["fallbacks"] = quedan[1:]

    return resultado


def _peticion_cabe_tpm(kwargs: dict, config: dict) -> bool:
    """Comprueba el presupuesto estimado de tokens sin llamar al modelo."""
    modelo = str(kwargs.get("model", ""))
    proveedor = modelo.partition("/")[0]

    reglas = {
        **((config.get("proveedores") or {}).get(proveedor) or {}),
        **((config.get("modelos") or {}).get(modelo) or {}),
    }

    limite = reglas.get("tokens_por_minuto")
    mensajes = kwargs.get("messages")

    if not limite or not isinstance(mensajes, (list, tuple)):
        return True

    try:
        opciones = {"model": modelo, "messages": mensajes}

        for clave in ("tools", "tool_choice"):
            if kwargs.get(clave) is not None:
                opciones[clave] = kwargs[clave]

        entrada = litellm.token_counter(**opciones)

        salida = max(
            int(kwargs.get("max_tokens") or 0),
            int(kwargs.get("max_completion_tokens") or 0),
        ) or int(reglas.get("max_tokens") or 0)

        total = int(entrada) + salida
        limite = int(limite)

    except Exception:
        return True

    if total <= limite:
        return True

    _escribir(
        f"[gateway] {modelo} excluido para esta peticion: "
        f"{total} tokens estimados superan su limite de {limite} TPM"
    )
    return False


def _sin_incompatibles_tpm(kwargs: dict) -> dict:
    """Excluye modelos incompatibles solo para la peticion actual."""
    config = _config()

    reservas = [
        r if isinstance(r, dict) else {"model": str(r)}
        for r in kwargs.get("fallbacks") or []
    ]

    base = {
        k: v for k, v in kwargs.items()
        if k not in (
            "num_retries", "timeout", "max_tokens",
            "max_completion_tokens", "fallbacks",
        )
    }

    quedan = [
        r for r in reservas
        if _peticion_cabe_tpm({**base, **r}, config)
    ]

    if _peticion_cabe_tpm(kwargs, config):
        if len(quedan) == len(reservas):
            return kwargs

        resultado = dict(kwargs)
        if quedan:
            resultado["fallbacks"] = quedan
        else:
            resultado.pop("fallbacks", None)
        return resultado

    if not quedan:
        raise ValueError(
            "Ningun modelo candidato admite el presupuesto "
            "estimado de tokens de esta peticion"
        )

    resultado = {**base, **quedan[0]}

    if quedan[1:]:
        resultado["fallbacks"] = quedan[1:]

    return resultado


def modelos_de(tarea: str, config: dict | None = None, con_saltados: bool = False) -> tuple[str, list[str]]:
    """El perfil de la tarea y su lista de modelos, con MODELO_<TAREA> delante si está en el .env. Una tarea que no
    está en el yaml usa el perfil de «por_defecto»; un «perfil» con «/» se toma como un modelo suelto. Fallo 95: sin
    los modelos que el proveedor ha dicho que no están en el plan (salvo que no quede ninguno)."""
    config = config if config is not None else _config()
    perfiles, tareas = config.get("perfiles") or {}, config.get("tareas") or {}
    if tarea not in tareas:
        _escribir(f"[gateway] Ojo: la tarea «{tarea}» no está en {MODELOS_PATH}; se usa el perfil por defecto")
    perfil = str(tareas.get(tarea) or config.get("por_defecto") or "")
    lista = perfiles.get(perfil) or ([perfil] if "/" in perfil else [])
    lista = [m for m in (_resolver(x) for x in lista) if m]
    propio = os.getenv(f"MODELO_{tarea.upper()}", "").strip()
    if propio:
        lista = [propio] + [m for m in lista if m != propio]
    if con_saltados:
        return perfil, lista
    fuera = _fuera_de_juego()  # fallo 99: también los agotados del día
    agotado_cf = cloudflare_agotado()
    return perfil, [
        m for m in lista
        if m not in fuera
        and not (agotado_cf and str(m).startswith("cloudflare/"))
    ] or lista


def modelo(tarea: str) -> ModeloDeTarea:
    """El modelo de una tarea (el primero de su perfil), con sus reservas. Lo escribe en el log."""
    perfil, lista = modelos_de(tarea)
    if not lista:
        _escribir(f"[gateway] {tarea}: sin modelo (perfil «{perfil}»); revisa {MODELOS_PATH}")
        return ModeloDeTarea("", tarea)
    origen = f"MODELO_{tarea.upper()} del .env" if os.getenv(f"MODELO_{tarea.upper()}", "").strip() else f"perfil {perfil}"
    reservas = f"; reservas: {', '.join(lista[1:])}" if lista[1:] else ""
    saltados = [m for m in modelos_de(tarea, con_saltados=True)[1] if m not in lista]  # fallos 95 y 99
    saltados = ("; se salta " + ", ".join(f"{m} ({'fuera del plan' if m in _saltados else 'apartado por 503' if m in _apartados_vigentes() else 'sin cupo hoy'})"
                                          for m in saltados)) if saltados else ""
    _escribir(f"[gateway] {tarea}: {lista[0]} ({origen}{reservas}{saltados})")
    return ModeloDeTarea(lista[0], tarea, tuple(lista[1:]))


def _reglas(model_name: str, config: dict | None = None) -> dict:
    """Reintentos, tope de salida y tope de tiempo de un modelo, según el yaml: las de su proveedor («proveedores:»)
    y, encima, las suyas («modelos:»). Cloudflare sin regla lleva 4096 de tope de salida, porque si no corta a 256."""
    config = config if config is not None else _config()
    proveedor = str(model_name).partition("/")[0]
    reglas = {**((config.get("proveedores") or {}).get(proveedor) or {}),
              **((config.get("modelos") or {}).get(str(model_name)) or {})}
    params = {"num_retries": reglas.get("num_retries", 2),
              "timeout": reglas.get("timeout") or config.get("timeout_por_defecto") or TIMEOUT}
    max_tokens = reglas.get("max_tokens") or (4096 if str(model_name).startswith("cloudflare/") else None)
    if max_tokens:
        params["max_tokens"] = max_tokens
    return params


def parametros(model_name: str, **extra) -> dict:
    """Para el LLM de CrewAI o litellm.completion: las reglas del modelo y, si viene de modelo(), las reservas de su
    perfil (cada una con sus reglas) y la tarea, que se usa al registrar la llamada. `extra` manda sobre las reglas."""
    config = _config()
    params = _reglas(model_name, config)
    reservas = getattr(model_name, "reservas", ())
    if reservas:
        params["fallbacks"] = [{"model": r, **_reglas(r, config)} for r in reservas]
    tarea = getattr(model_name, "tarea", "")
    if tarea:
        params["metadata"] = {"aidm_tarea": tarea}
    return {**params, **extra}


def build_llm(model_name: str, **extra):
    """LLM para CrewAI con las reglas del modelo, sus reservas y su tarea. `extra` (fallo 132: max_tokens) manda sobre
    las reglas del primer modelo; las reservas siguen con las suyas."""
    params = parametros(model_name, **extra)
    if str(model_name).startswith("gemini/"):
        # Gemini también por LiteLLM: el cliente nativo de CrewAI no admite reservas y pide instalar google-genai
        params["provider"] = "litellm"
    return LLM(model=str(model_name), **params)


def completar(model: str, messages: list[dict], **kwargs):
    """litellm.completion con los parámetros del gateway (discovery, Terraform). Queda registrada como las demás."""
    return litellm.completion(model=str(model), messages=messages, **parametros(model, **kwargs))


# --- Registro de cada llamada: una línea en el log y, con GRABAR_LLAMADAS=1, el prompt y la respuesta ---

_bloqueo = threading.Lock()
_archivo: Path | None = None  # uno por arranque del programa, al grabar la primera llamada
_consumo: dict[str, dict[str, int]] = {}  # llamadas y tokens de cada modelo que ha respondido, desde el último resumen
_consumo_sesiones: dict[str, dict[str, dict[str, int]]] = {}
MAX_SESIONES_CONSUMO = 1024


def _miles(n) -> str:
    return f"{int(n or 0):,}".replace(",", ".")


def _registrar(
    tarea: str,
    modelo_usado: str,
    mensajes,
    respuesta: str,
    uso: dict | None,
    segundos: float | None,
    error: str = "",
    cortada: bool = False,
    segundos_espera: float | None = None,
) -> None:
    """`cortada`: la respuesta ha llegado al límite de tokens (el tope de salida o la ventana del modelo) y le falta
    el final. Un JSON cortado lo detecta su lector, pero un texto cortado llegaría al informe sin aviso."""

    uso = uso or {}
    entrada, salida = uso.get("prompt_tokens"), uso.get("completion_tokens")

    # Metricas de lectura y escritura de cache.
    detalles = uso.get("prompt_tokens_details") or {}

    if hasattr(detalles, "model_dump"):
        detalles = detalles.model_dump()

    if not isinstance(detalles, dict):
        detalles = {}

    tokens_cache = detalles.get("cached_tokens")
    tokens_cache_escritura = detalles.get("cache_write_tokens")

    if tokens_cache_escritura is None:
        tokens_cache_escritura = detalles.get("cache_creation_tokens")

    tiempo = f" · {segundos:.1f} s".replace(".", ",") if segundos is not None else ""
    if error:
        _escribir(f"[gateway] {tarea or '¿tarea?'} · {modelo_usado} falló{tiempo}: {error[:300]}")
    else:
        tokens = f" · {_miles(entrada)} tokens de entrada y {_miles(salida)} de salida" if entrada is not None else ""
        corte = " · cortada: ha llegado al límite de tokens" if cortada else ""
        _escribir(f"[gateway] {tarea or '¿tarea?'} · {modelo_usado}{tokens}{tiempo}{corte}")
        _sumar(modelo_usado, entrada, salida)


    # Persistencia de métricas en PostgreSQL.
    # No depende de GRABAR_LLAMADAS ni del archivo JSONL.
    sesion_id = sesion.actual()



    if almacen.URL and sesion_id:
        try:
            informe_id = sesion.informe_actual()

            try:
                coste_eur = _coste_llamada_eur(
                    modelo_usado, entrada, salida
                )
            except Exception:
                coste_eur = None
                logging.exception("No se pudo calcular el coste en euros")


            almacen.registrar_llamada(
                sesion=sesion_id,
                informe_id=informe_id,
                tarea=tarea or "sin_tarea",
                modelo=modelo_usado,
                tokens_entrada=entrada,
                tokens_salida=salida,
                segundos=segundos,
                coste_eur=coste_eur,
                tokens_cache=tokens_cache,
                tokens_cache_escritura=tokens_cache_escritura,
                segundos_espera=segundos_espera,
            )

        except Exception:
            logging.exception(
                "No se pudo registrar la llamada en PostgreSQL"
            )


    if os.getenv("GRABAR_LLAMADAS", "").strip().lower() not in ("1", "si", "sí", "true"):
        return
    global _archivo
    with _bloqueo:
        if _archivo is None:
            GRABACIONES.mkdir(parents=True, exist_ok=True)
            _archivo = GRABACIONES / f"{datetime.now():%Y%m%d_%H%M%S}.jsonl"
        if isinstance(mensajes, str):
            mensajes = [{"role": "user", "content": mensajes}]
        registro = {"fecha": datetime.now().isoformat(timespec="seconds"), "tarea": tarea, "modelo": modelo_usado,
                    "mensajes": mensajes or [], "respuesta": respuesta or "", "tokens_entrada": entrada,
                    "tokens_salida": salida, "segundos": segundos, "error": error or None, "cortada": cortada}
        with open(_archivo, "a", encoding="utf-8") as f:
            f.write(json.dumps(registro, ensure_ascii=False, default=str) + "\n")



# --- Fallo 92: las peticiones de hoy a cada modelo de Gemini, entre ejecuciones ---
# El plan gratuito da 20 al día por modelo, y el 12 nov se acabaron a mitad del roadmap sin que el log lo anunciara:
# cada ejecución gasta unas 10. Se cuentan las respuestas de Gemini (no las simuladas de los tests) y, si Google
# contesta que no queda cupo (RESOURCE_EXHAUSTED), el modelo queda agotado hasta el reinicio.
CUPOS_PATH = Path("data_structures/cupos_gemini.json")
_bloqueo_cupos = threading.Lock()
_SIN_CUPO = re.compile(r"RESOURCE_EXHAUSTED|free_tier_requests|exceeded your current quota", re.IGNORECASE)
# Fallo 92 (16 nov): el 14 nov, un 429 por minuto (quotaId GenerateRequestsPerMinutePerProjectPerModel-FreeTier, 5 por
# minuto) dejó Gemini «agotado hasta las 09:00 (15 de 20)» cuando quedaban 5. Solo el cupo diario (quotaId …PerDay…,
# «requests per day limit») lo deja agotado; el de por minuto lo espera el limitador del fallo 96.
_CUPO_DIARIO = re.compile(r"PerDay|per day limit", re.IGNORECASE)


def sin_cupo_diario(error) -> bool:
    """Fallo 92: el error es el del cupo diario de Gemini, no el de por minuto (ni otro 429)."""
    texto = str(error)
    return bool(_SIN_CUPO.search(texto) and _CUPO_DIARIO.search(texto))



# Cuota diaria compartida de Cloudflare (reinicio a las 00:00 UTC).
CUPOS_CLOUDFLARE_PATH = Path("data_structures/cupo_cloudflare.json")
_bloqueo_cloudflare = threading.Lock()
_dia_cloudflare_agotado = None


def sin_cupo_cloudflare(error) -> bool:
    texto = str(error).lower()
    return (
        "daily free allocation" in texto
        and "neurons" in texto
        and ("used up" in texto or "exhausted" in texto)
    )


def _dia_cloudflare(ahora: datetime | None = None) -> str:
    zona = ZoneInfo("UTC")

    if ahora is None:
        ahora = datetime.now(zona)
    elif ahora.tzinfo is None:
        ahora = ahora.replace(tzinfo=zona)
    else:
        ahora = ahora.astimezone(zona)

    return ahora.date().isoformat()


def _leer_cloudflare(dia: str) -> bool:
    try:
        datos = json.loads(
            CUPOS_CLOUDFLARE_PATH.read_text(encoding="utf-8")
        )
        return (
            isinstance(datos, dict)
            and datos.get("dia") == dia
            and datos.get("agotado") is True
        )
    except (OSError, ValueError):
        return False


def cloudflare_agotado(ahora: datetime | None = None) -> bool:
    dia = _dia_cloudflare(ahora)

    with _bloqueo_cloudflare:
        return (
            _dia_cloudflare_agotado == dia
            or _leer_cloudflare(dia)
        )


def _anotar_cloudflare(ahora: datetime | None = None) -> None:
    global _dia_cloudflare_agotado

    dia = _dia_cloudflare(ahora)

    with _bloqueo_cloudflare:
        if _dia_cloudflare_agotado == dia:
            return

        previo = _leer_cloudflare(dia)
        _dia_cloudflare_agotado = dia

        if previo:
            return

        temporal = CUPOS_CLOUDFLARE_PATH.with_name(
            CUPOS_CLOUDFLARE_PATH.name
            + f".{os.getpid()}.{threading.get_ident()}.tmp"
        )

        try:
            CUPOS_CLOUDFLARE_PATH.parent.mkdir(
                parents=True, exist_ok=True
            )
            temporal.write_text(
                json.dumps({"dia": dia, "agotado": True}),
                encoding="utf-8",
            )
            temporal.replace(CUPOS_CLOUDFLARE_PATH)

        except OSError:
            try:
                temporal.unlink(missing_ok=True)
            except OSError:
                pass

    _escribir(
        "[gateway] Cloudflare ha agotado su cuota diaria: "
        "se excluyen todos sus modelos hasta las 00:00 UTC"
    )


ZONA_CUPO_GEMINI = ZoneInfo("America/Los_Angeles")


def _cupo_gemini(config: dict | None = None) -> tuple[int, str]:
    cupo = (
        (config if config is not None else _config())
        .get("cupos") or {}
    ).get("gemini") or {}

    return (
        int(cupo.get("peticiones_dia") or 0),
        str(cupo.get("reinicio") or "00:00"),
    )


def _dia_de_cupo(
    reinicio: str,
    ahora: datetime | None = None,
) -> str:
    """Calcula el día del cupo según la hora del Pacífico."""

    if ahora is None:
        ahora = datetime.now(ZONA_CUPO_GEMINI)
    elif ahora.tzinfo is None:
        ahora = ahora.replace(tzinfo=ZONA_CUPO_GEMINI)
    else:
        ahora = ahora.astimezone(ZONA_CUPO_GEMINI)

    hora, _, minuto = reinicio.partition(":")

    corte = ahora.replace(
        hour=int(hora),
        minute=int(minuto or 0),
        second=0,
        microsecond=0,
    )

    dia = ahora.date() if ahora >= corte else (
        ahora.date() - timedelta(days=1)
    )

    return dia.isoformat()

def _leer_cupos(reinicio: str, ahora: datetime | None = None) -> dict:
    """Los contadores del día de cupo; si el archivo es de otro día (o no está o no se lee), empiezan de cero."""
    dia = _dia_de_cupo(reinicio, ahora)
    try:
        datos = json.loads(CUPOS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        datos = {}
    if not isinstance(datos, dict) or datos.get("dia") != dia or not isinstance(datos.get("modelos"), dict):
        datos = {"dia": dia, "modelos": {}}
    return datos


def _anotar_gemini(modelo: str, agotado: bool = False, ahora: datetime | None = None) -> None:
    """Una petición más a un modelo de Gemini, o (agotado) el aviso de Google de que no queda cupo hoy."""
    if not str(modelo).startswith("gemini/"):
        return
    try:
        _, reinicio = _cupo_gemini()
        with _bloqueo_cupos:
            datos = _leer_cupos(reinicio, ahora)
            cuenta = datos["modelos"].setdefault(str(modelo), {"peticiones": 0, "agotado": False})
            if agotado:
                cuenta["agotado"] = True
            else:
                cuenta["peticiones"] = int(cuenta.get("peticiones", 0)) + 1
            CUPOS_PATH.parent.mkdir(parents=True, exist_ok=True)
            CUPOS_PATH.write_text(json.dumps(datos, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass  # el contador nunca puede romper una llamada


def cupos_gemini(config: dict | None = None, ahora: datetime | None = None) -> list[tuple[str, int, int, bool]]:
    """(modelo, peticiones de hoy, límite, agotado) de cada modelo de Gemini del yaml y de los que ya se han usado hoy."""
    config = config if config is not None else _config()
    limite, reinicio = _cupo_gemini(config)
    if not limite:
        return []
    with _bloqueo_cupos:
        usados = _leer_cupos(reinicio, ahora)["modelos"]
    del_yaml = [_resolver(m) for lista in (config.get("perfiles") or {}).values() for m in lista or []]
    modelos = list(dict.fromkeys(m for m in del_yaml + list(usados) if str(m).startswith("gemini/")))
    return [(m, int((usados.get(m) or {}).get("peticiones", 0)), limite, bool((usados.get(m) or {}).get("agotado")))
            for m in modelos]


def _texto_cupo(peticiones: int, limite: int, agotado: bool, reinicio: str) -> str:
    if agotado or peticiones >= limite:
        return f"agotado hasta las {reinicio} PT ({peticiones} de {limite} peticiones hoy)"
    return f"quedan {limite - peticiones} de {limite} peticiones hoy"


def escribir_cupos(momento: str = "Al empezar el informe") -> None:
    """Fallo 92: una línea en el log con lo que queda hoy de cada modelo de Gemini. La llama el grafo al empezar."""
    try:
        config = _config()
        _, reinicio = _cupo_gemini(config)
        cupos = cupos_gemini(config)
        partes = [f"{m}: {_texto_cupo(n, limite, agotado, reinicio)}" for m, n, limite, agotado in cupos]
        # Fallo 99: si al primero de algún perfil le quedan menos de las que suele gastar una ejecución, se avisa
        por_ejecucion = int(((config.get("cupos") or {}).get("gemini") or {}).get("por_ejecucion") or 0)
        principales = {_resolver(lista[0]) for lista in (config.get("perfiles") or {}).values() if lista}
        cortos = [(m, 0 if agotado else max(limite - n, 0)) for m, n, limite, agotado in cupos
                  if m in principales and (agotado or limite - n < por_ejecucion)]
    except Exception:
        return
    if partes:
        _escribir(f"[gateway] {momento}, cupo de Gemini (vuelve a empezar a las {reinicio} PT): " + "; ".join(partes))
    for modelo, quedan in cortos if por_ejecucion else []:
        _escribir(f"[gateway] Ojo: a {modelo} le quedan {quedan} peticiones hoy y una ejecución gasta unas "
                  f"{por_ejecucion}: el resto de sus llamadas irán a sus reservas (más lentas o de menos calidad)")


def motivo_de_error(error, texto: str = "") -> str:
    """Fallo 148: de un error del proveedor, su tipo y su código («ServiceUnavailableError 503»), sin su texto: el texto
    puede llevar lo que se le envió. `texto` es el mensaje, para cuando no llega la excepción."""
    texto = texto or str(error or "")
    tipo = type(error).__name__ if isinstance(error, BaseException) else (
        (re.search(r"litellm\.(\w+)", texto) or re.search(r"(\w+Error)", texto) or [None, "error"])[1])
    codigo = getattr(error, "status_code", None)
    if not codigo:
        codigo = (re.search(r'"code":\s*(\d{3})', texto) or re.search(r"\b([45]\d\d)\b", texto) or [None, ""])[1]
    return f"{tipo} {codigo}".strip()


class _FiltroDeLiteLLM(logging.Filter):
    """Fallo 92: LiteLLM escribe «Fallback attempt failed for model gemini/…: … RESOURCE_EXHAUSTED …» cuando falla un
    modelo de la lista; ese error no llega al gateway si responde una reserva. Así se sabe que el cupo está agotado.

    Fallo 148: ese mismo aviso, para cualquier modelo, dice el motivo (tipo y código) y no el texto del proveedor ni el
    traceback, que pueden llevar lo que dice el cliente. Solo se recorta el error de LiteLLM; el de cualquier otro tipo
    (un fallo nuestro dentro de la llamada) pasa entero. Con AIDM_LOG_CONTENIDO=1 no se toca nada."""

    _FALLO = re.compile(r"Fallback attempt failed for model (\S+?): (.*)", re.DOTALL)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            m = self._FALLO.match(record.getMessage())
            if not m:
                return True
            modelo, texto = m.groups()
            error = record.exc_info[1] if record.exc_info and record.exc_info[1] else None
            if modelo.startswith("cloudflare/") and sin_cupo_cloudflare(f"{texto} {error or ''}"):
                _anotar_cloudflare()
            if modelo.startswith("gemini/") and sin_cupo_diario(f"{texto} {error or ''}"):  # fallo 92: solo el diario
                _anotar_gemini(modelo, agotado=True)
            del_proveedor = (error is not None and type(error).__module__.startswith("litellm")) or (
                error is None and re.match(r"litellm\.\w+", texto) is not None)
            if del_proveedor and not contenido_activo():
                record.msg, record.args = f"Fallback attempt failed for model {modelo}: {motivo_de_error(error, texto)}", ()
                record.exc_info = record.exc_text = record.stack_info = None
        except Exception:
            pass  # el registro nunca puede romper la llamada
        return True


def _sumar(modelo_usado: str, entrada, salida) -> None:
    """Suma la llamada al modelo que de verdad ha respondido: si fue una reserva, el de «→ reserva X»."""
    modelo = modelo_usado.rpartition(" → reserva ")[2]
    import sesion

    sesion_id = sesion.actual()

    with _bloqueo:
        if sesion_id:
            clave = str(sesion_id)
            acumulado = _consumo_sesiones.pop(clave, {})
            _consumo_sesiones[clave] = acumulado

            while len(_consumo_sesiones) > MAX_SESIONES_CONSUMO:
                _consumo_sesiones.pop(next(iter(_consumo_sesiones)))
        else:
            acumulado = _consumo

        cuenta = acumulado.setdefault(
            modelo, {"llamadas": 0, "entrada": 0, "salida": 0}
        )
        cuenta["llamadas"] += 1
        cuenta["entrada"] += int(entrada or 0)
        cuenta["salida"] += int(salida or 0)


def _llamadas(n: int) -> str:
    return "1 llamada" if n == 1 else f"{_miles(n)} llamadas"


def _dolares(cantidad: float) -> str:
    return f"{cantidad:.4f} $".replace(".", ",")


def _por_ciento(parte: float, total: float) -> str:
    return f"{100 * parte / total:.1f} %".replace(".", ",")

def _coste(cuenta: dict, precio: dict) -> float:
    """Con el precio en dólares por millón de tokens, de entrada y de salida."""
    return (
        cuenta["entrada"] * precio.get("entrada", 0)
        + cuenta["salida"] * precio.get("salida", 0)
    ) / 1_000_000

def _coste_llamada_eur(modelo_usado: str, entrada, salida) -> float | None:
    """Calcula el coste teorico de pago de una llamada en euros."""
    import yaml
    from pathlib import Path

    modelo = modelo_usado.rpartition(" \u2192 reserva ")[2]
    precio = (_config().get("precios") or {}).get(modelo)

    if not precio or entrada is None or salida is None:
        return None

    ruta = Path(__file__).resolve().parent / "data_structures" / "costes.yaml"

    config_costes = yaml.safe_load(
        ruta.read_text(encoding="utf-8")
    )

    cambio = float(config_costes["cambio"]["usd_por_eur"])

    if cambio <= 0:
        raise ValueError("Tipo de cambio no valido")

    coste_usd = _coste(
        {"entrada": entrada, "salida": salida},
        precio,
    )

    return coste_usd / cambio


def resumen_consumo(reiniciar: bool = True) -> None:
    """Escribe en el log lo que ha gastado la ejecución: las llamadas y los tokens de cada modelo, lo que costarían
    pagando por tokens («precios:» del yaml), lo mismo con cada modelo de pago de «candidatos:» y qué parte de los
    cupos gratuitos del día se ha usado («cupos:»). Lo llama run_graph() al acabar el informe; con `reiniciar`, la
    cuenta vuelve a cero para la siguiente ejecución. Cuenta desde el resumen anterior: incluye el discovery."""
    import sesion

    sesion_id = sesion.actual()

    with _bloqueo:
        if sesion_id:
            clave = str(sesion_id)
            acumulado = _consumo_sesiones.get(clave, {})
        else:
            acumulado = _consumo

        consumo = {
            modelo: dict(cuenta)
            for modelo, cuenta in acumulado.items()
        }

        if reiniciar:
            if sesion_id:
                _consumo_sesiones.pop(clave, None)
            else:
                _consumo.clear()
    if not consumo:
        return
    config = _config()
    precios, cupos = config.get("precios") or {}, config.get("cupos") or {}
    total = {"llamadas": 0, "entrada": 0, "salida": 0}
    pagando, sin_precio, neuronas, lineas = 0.0, [], {}, []
    for modelo, cuenta in sorted(consumo.items(), key=lambda m: -(m[1]["entrada"] + m[1]["salida"])):
        for clave in total:
            total[clave] += cuenta[clave]
        precio = precios.get(modelo)
        if precio:
            pagando += _coste(cuenta, precio)
            pago = f" · pagando, {_dolares(_coste(cuenta, precio))} ({precio.get('como', modelo)})"
        else:
            sin_precio.append(modelo)
            pago = " · sin precio en el yaml"
        proveedor, _, nombre = modelo.partition("/")
        cupo = cupos.get(proveedor) or {}
        gratis = []
        if cupo.get("peticiones_dia"):
            gratis.append(f"{_por_ciento(cuenta['llamadas'], cupo['peticiones_dia'])} de sus "
                          f"{_miles(cupo['peticiones_dia'])} peticiones al día")
        if cupo.get("tokens_dia"):
            gratis.append(f"{_por_ciento(cuenta['entrada'] + cuenta['salida'], cupo['tokens_dia'])} de sus "
                          f"{_miles(cupo['tokens_dia'])} tokens al día")
        tasa = (cupo.get("neuronas_por_millon") or {}).get(nombre)
        if tasa:
            neuronas[proveedor] = neuronas.get(proveedor, 0) + _coste(cuenta, {"entrada": tasa[0], "salida": tasa[1]})
        gratis = f" · gratis: {', '.join(gratis)}" if gratis else ""
        lineas.append(f"  {modelo}: {_llamadas(cuenta['llamadas'])}, {_miles(cuenta['entrada'])} tokens de entrada y "
                      f"{_miles(cuenta['salida'])} de salida{pago}{gratis}")
    for proveedor, gastadas in neuronas.items():
        al_dia = (cupos.get(proveedor) or {}).get("neuronas_dia")
        if al_dia:
            lineas.append(f"  {proveedor}: {_miles(round(gastadas))} de sus {_miles(al_dia)} neuronas al día "
                          f"({_por_ciento(gastadas, al_dia)})")
    # Fallo 92: lo que queda hoy de cada modelo de Gemini, contando también las ejecuciones anteriores
    _, reinicio = _cupo_gemini(config)
    for modelo, peticiones, limite, agotado in cupos_gemini(config):
        if peticiones or agotado or modelo in consumo:
            lineas.append(f"  {modelo}, cupo de hoy: {_texto_cupo(peticiones, limite, agotado, reinicio)}")
    for nombre, precio in (config.get("candidatos") or {}).items():
        lineas.append(f"  Todo con {nombre}: {_dolares(_coste(total, precio))}")
    falta = f" (sin contar {', '.join(sin_precio)}, que no tiene precio)" if sin_precio else ""
    lineas.insert(0, f"[gateway] Consumo de la ejecución: {_llamadas(total['llamadas'])}, {_miles(total['entrada'])} "
                     f"tokens de entrada y {_miles(total['salida'])} de salida; pagando, {_dolares(pagando)}{falta}")
    _escribir("\n".join(lineas))

def _modelo_usado(respuesta, kwargs: dict) -> str:
    """El modelo pedido o, si respondió una reserva, «pedido → reserva X». LiteLLM dice en la respuesta qué modelo y
    qué proveedor han respondido; se busca entre las reservas de la llamada."""
    pedido = str(kwargs.get("model", ""))
    usado = str(getattr(respuesta, "model", "") or "")
    proveedor = str((getattr(respuesta, "_hidden_params", None) or {}).get("custom_llm_provider") or "")
    reservas = [str(r.get("model", "") if isinstance(r, dict) else r) for r in kwargs.get("fallbacks") or []]
    for reserva in reservas:
        if usado and reserva.endswith(usado) and (not proveedor or reserva.startswith(f"{proveedor}/")):
            return f"{pedido} → reserva {reserva}"
    if proveedor and not pedido.startswith(f"{proveedor}/"):
        otra = next((r for r in reservas if r.startswith(f"{proveedor}/")), f"{proveedor}/{usado}")
        return f"{pedido} → reserva {otra}"
    return pedido


# Fallo 82: el 12 nov, la fase de BI del roadmap fueron 8.192 «!» (gpt-oss-120b en Cloudflare, reserva de Gemini sin
# cupo), y se dio por buena: solo se avisaba de que estaba cortada. Ahora una respuesta degenerada cuenta como fallo y
# se pide a la siguiente reserva. Es degenerada si un mismo trozo de 1–30 caracteres se repite 20 veces o más seguidas
# y ocupa 400 caracteres o más, o si un texto largo usa casi un solo carácter. Las tablas markdown, los separadores
# (|---|, ----) y las listas no cuentan: un trozo hecho solo de esos signos tiene que ocupar 3.000 caracteres.
_SIGNOS_MARKDOWN = set("|-:=*_#~`+.>/\\ \t\r\n")
_TROZO_REPETIDO = re.compile(r"(.{1,30}?)\1{19,}", re.DOTALL)
AVISO_DEGENERADA = ("**No se ha podido generar esta sección.** Los modelos disponibles han devuelto un texto no "
                    "válido (por ejemplo, un mismo carácter repetido miles de veces). Hay que volver a generarla.")


def motivo_degenerada(texto: str) -> str:
    """Fallo 82: por qué una respuesta es degenerada («"!" repetido 8.192 veces seguidas»), o "" si es normal."""
    texto = (texto or "").strip()
    if len(texto) < 200:
        return ""
    for m in _TROZO_REPETIDO.finditer(texto):
        trozo, largo = m.group(1), len(m.group(0))
        if not trozo.strip():
            continue  # espacios y saltos de línea
        if largo >= (3000 if set(trozo) <= _SIGNOS_MARKDOWN else 400):
            return f"«{trozo.strip()[:20]}» repetido {_miles(largo // len(trozo))} veces seguidas"
    if len(texto) >= 1000:
        visibles = [c for c in texto if not c.isspace()]
        distintos = set(visibles)
        if len(distintos) <= 10:
            return f"solo {len(distintos)} caracteres distintos en {_miles(len(texto))}"
        letras = Counter(c for c in visibles if c not in _SIGNOS_MARKDOWN)
        if letras:
            caracter, veces = letras.most_common(1)[0]
            if veces > 0.5 * len(visibles):
                return f"«{caracter}» es el {round(100 * veces / len(visibles))} % del texto"
    return ""


def _reservas_que_quedan(respuesta, kwargs: dict) -> tuple[str, list[dict]]:
    """Fallo 82: el modelo que ha respondido y las reservas que van detrás de él en la lista de la llamada."""
    usado = _modelo_usado(respuesta, kwargs).rpartition(" → reserva ")[2]
    reservas = [r if isinstance(r, dict) else {"model": str(r)} for r in kwargs.get("fallbacks") or []]
    nombres = [str(kwargs.get("model", ""))] + [str(r.get("model", "")) for r in reservas]
    return usado, reservas[nombres.index(usado):] if usado in nombres else reservas


# --- Fallo 96: como mucho N peticiones por minuto móvil a cada modelo ---
# Gemini gratis admite 5 por minuto y modelo (quotaId GenerateRequestsPerMinutePerProjectPerModel-FreeTier). El 14 nov,
# con las 7 fases del roadmap a la vez, la de BI recibió un 429 y pasó a Cloudflare. Ahora la llamada que llegaría al
# límite espera su turno. Cada modelo guarda las horas reservadas de sus peticiones; una nueva toma la primera hora que
# deje como mucho N en cualquier minuto. Con un bloqueo, vale entre los hilos del roadmap y de costes ∥ perfiles.
VENTANA = 60.0  # segundos
MARGEN = 1.0    # segundos de más, para no rozar el límite
_reservas_por_minuto: dict[str, list[float]] = {}
_bloqueo_minuto = threading.Lock()


def _limite_por_minuto(modelo: str, config: dict | None = None) -> int:
    """Las peticiones por minuto del yaml para un modelo (las suyas o las de su proveedor); 0 si no tiene límite."""
    config = config if config is not None else _config()
    proveedor = str(modelo).partition("/")[0]
    reglas = {**((config.get("proveedores") or {}).get(proveedor) or {}),
              **((config.get("modelos") or {}).get(str(modelo)) or {})}
    return int(reglas.get("peticiones_por_minuto") or 0)


def _reservar_hueco(modelo: str, limite: int, ahora: float | None = None) -> float:
    """Fallo 96: reserva la hora de la siguiente petición a `modelo` y devuelve cuántos segundos hay que esperar."""
    if limite <= 0:
        return 0.0
    ahora = time.monotonic() if ahora is None else ahora
    with _bloqueo_minuto:
        horas = [h for h in _reservas_por_minuto.get(modelo, []) if h > ahora - VENTANA - MARGEN]
        hora = ahora if len(horas) < limite else max(ahora, horas[-limite] + VENTANA + MARGEN)
        horas.append(hora)
        _reservas_por_minuto[modelo] = horas
    return hora - ahora


def _esperar_turno(kwargs: dict) -> float:
    """Fallo 96: reserva el hueco del modelo de la llamada y dice en el log cuánto va a esperar. Devuelve los segundos."""
    modelo = str(kwargs.get("model", ""))
    if "mock_response" in kwargs:
        return 0.0  # las respuestas simuladas de los tests no van al proveedor
    try:
        if modelo in _fuera_de_juego():
            return 0.0  # fallo 99: un modelo sin cupo hoy no reserva hueco ni hace esperar a nadie
        limite = _limite_por_minuto(modelo)
        espera = _reservar_hueco(modelo, limite)
    except Exception:
        return 0.0  # el limitador nunca puede romper una llamada
    if espera >= 0.5:  # fallo 99: el 16 nov salían «espera 0,0 s», que no dicen nada
        metadata = kwargs.get("metadata")
        tarea = metadata.get("aidm_tarea") if isinstance(metadata, dict) else ""
        segundos = f"{espera:.1f}".replace(".", ",")
        _escribir(f"[gateway] {tarea or '¿tarea?'} · {modelo} espera {segundos} s para no pasar de {limite} "
                  "peticiones por minuto")
    return espera

# Medicion de esperas independiente por llamada al modelo.
_esperas_llamada: contextvars.ContextVar[list[float] | None] = (
    contextvars.ContextVar(
        "aidm_esperas_llamada",
        default=None,
    )
)


def _anotar_espera(segundos: float) -> None:
    """Acumula el tiempo de espera de la llamada activa."""
    esperas = _esperas_llamada.get()

    if esperas is not None:
        esperas.append(segundos)

async def _acompletion_con_turno(*args, **kwargs):
    """Fallo 96: cada modelo de la lista de reservas va por litellm.acompletion: aquí espera su turno si hace falta."""
    modelo = str(kwargs.get("model", ""))

    if modelo.startswith("cloudflare/") and cloudflare_agotado():
        raise _error_cloudflare_local(modelo)

    espera = _esperar_turno(kwargs)
    if espera > 0:
        inicio_espera = time.monotonic()

        try:
            await asyncio.sleep(espera)
        finally:
            _anotar_espera(
                time.monotonic() - inicio_espera
            )
    try:
        return await _acompletion_con_turno.original(*args, **kwargs)
    except Exception as exc:
        if modelo.startswith("cloudflare/") and sin_cupo_cloudflare(exc):
            _anotar_cloudflare()
        raise


# --- Fallo 147: un solo event loop para las llamadas con reservas ---
# litellm.completion con reservas abre un event loop nuevo en cada llamada y lo cierra al volver, y el LoggingWorker de
# LiteLLM (que está ligado a un loop) se quedaba con el log de cada llamada sin procesar: 100 llamadas dejaban 100
# tareas en cola y un aviso «event loop changed» por llamada. Ahora el gateway manda la llamada asíncrona a un loop que
# vive en su propio hilo mientras el proceso esté en marcha, y el worker procesa su cola en él.
ESPERA_MAXIMA_LLAMADA = 1800  # s: un hilo no se queda colgado para siempre si la llamada no vuelve
_loop: asyncio.AbstractEventLoop | None = None
_hilo_del_loop: threading.Thread | None = None
_bloqueo_loop = threading.Lock()


def _loop_del_gateway() -> asyncio.AbstractEventLoop:
    global _loop, _hilo_del_loop
    with _bloqueo_loop:
        if _loop is None or _hilo_del_loop is None or not _hilo_del_loop.is_alive():
            nuevo = asyncio.new_event_loop()
            hilo = threading.Thread(target=nuevo.run_forever, name="aidm-gateway-loop", daemon=True)
            hilo.start()
            _loop, _hilo_del_loop = nuevo, hilo
        return _loop


def en_el_loop(funcion_async, *args, **kwargs):
    """Ejecuta `funcion_async(*args, **kwargs)` en el loop del gateway y espera su resultado (como mucho
    ESPERA_MAXIMA_LLAMADA s). La corrutina corre con una copia del contexto de quien llama, así que sus ContextVar
    (la sesión de la base de datos, por ejemplo) se ven dentro. Desde el propio hilo del loop no se puede esperar."""
    loop = _loop_del_gateway()
    if threading.current_thread() is _hilo_del_loop:
        raise RuntimeError("Llamada síncrona al gateway desde su propio event loop: se bloquearía. Dentro de una "
                           "corrutina usa «await litellm.acompletion(...)».")
    contexto = contextvars.copy_context()
    resultado: concurrent.futures.Future = concurrent.futures.Future()
    tareas: list[asyncio.Task] = []
    abandonada = threading.Event()

    def lanzar() -> None:
        if abandonada.is_set():
            return
        tarea = loop.create_task(funcion_async(*args, **kwargs), context=contexto)
        tareas.append(tarea)

        def terminada(t: asyncio.Task) -> None:
            if t.cancelled():
                resultado.cancel()
            elif t.exception() is not None:
                resultado.set_exception(t.exception())
            else:
                resultado.set_result(t.result())
        tarea.add_done_callback(terminada)

    loop.call_soon_threadsafe(lanzar)
    try:
        return resultado.result(timeout=ESPERA_MAXIMA_LLAMADA)
    except TimeoutError:
        abandonada.set()
        for tarea in tareas:
            loop.call_soon_threadsafe(tarea.cancel)
        raise TimeoutError(f"La llamada al modelo no ha vuelto en {ESPERA_MAXIMA_LLAMADA} s; se cancela") from None


def _llamar(original, args, kwargs):
    """Fallo 95: sin reservas, LiteLLM reintenta en la misma llamada aunque el error sea de plan. Aquí el primer intento
    va sin reintentos y, si el error no es de plan, se repite con los que quedan (los mismos intentos en total que
    antes). Con reservas, los reintentos los corta _num_reintentos()."""
    reintentos = int(kwargs.get("num_retries") or 0)
    if kwargs.get("fallbacks"):
        # Fallo 147: por el loop del gateway y con la acompletion de LiteLLM sin envolver: cada modelo de la lista espera
        # su turno en _acompletion_con_turno (esta llamada, no, para no tomar dos veces el del primero)
        return en_el_loop(_acompletion_con_turno.original, *args, **kwargs)
    espera = _esperar_turno(kwargs)  # fallo 96: sin reservas, la llamada va directa al modelo
    if espera > 0:
        inicio_espera = time.monotonic()

        try:
            time.sleep(espera)
        finally:
            _anotar_espera(
                time.monotonic() - inicio_espera
            )
    if not reintentos:
        return original(*args, **kwargs)
    try:
        return original(*args, **{**kwargs, "num_retries": 0})
    except Exception as exc:
        if fuera_del_plan(exc) or sin_reintentar(kwargs.get("model"), exc):  # fallo 100
            raise
    return original(*args, **{**kwargs, "num_retries": reintentos - 1})


def _num_reintentos(kwargs=None, exception=None, **resto):
    """Fallo 95: los reintentos que decide LiteLLM tras un error dentro de la lista de reservas (cada modelo va por
    acompletion). Un error de plan no se reintenta: se salta el modelo y LiteLLM pasa a la siguiente reserva."""
    if fuera_del_plan(exception):
        _saltar((kwargs or {}).get("model"), exception)
        return 0, {**(kwargs or {}), "num_retries": 0}
    if sin_reintentar((kwargs or {}).get("model"), exception):  # fallo 100: Gemini con 503 o 429 por minuto
        # LiteLLM pone en el error «Retried: N times» con el num_retries de estos kwargs aunque no reintente (etiqueta falsa)
        return 0, {**(kwargs or {}), "num_retries": 0}
    return _num_reintentos.original(kwargs=kwargs, exception=exception, **resto)


def _completion_registrada(*args, **kwargs):
    """litellm.completion, y si la llamada viene del gateway (lleva su tarea), se registra. La usan tanto CrewAI como
    completar(), así que sale una línea por llamada, con el modelo que de verdad ha respondido. Antes se registraba
    con los eventos de CrewAI, que solo saben el primer modelo: el 3 nov, el log decía Gemini 3.8 Flash en las 7 fases
    del roadmap y no había respondido en ninguna."""
    original = _completion_registrada.original
    metadata = kwargs.get("metadata")
    tarea = metadata.get("aidm_tarea") if isinstance(metadata, dict) else None
    if not tarea:
        return original(*args, **kwargs)
    kwargs = _sin_saltados(kwargs)  # fallo 95: los modelos fuera del plan no se llaman
    kwargs = _sin_cloudflare_agotado(kwargs)
    kwargs = _sin_incompatibles_tpm(kwargs)
    inicio = time.monotonic()
    esperas = []
    token_esperas = _esperas_llamada.set(esperas)

    try:
        respuesta = _llamar(original, args, kwargs)
    except Exception as exc:
        if str(kwargs.get("model", "")).startswith("cloudflare/") and sin_cupo_cloudflare(exc):
            _anotar_cloudflare()

        if fuera_del_plan(exc):
            _saltar(kwargs.get("model"), exc)

        try:
            _registrar(
                tarea,
                str(kwargs.get("model", "")),
                kwargs.get("messages"),
                "",
                None,
                time.monotonic() - inicio,
                f"{type(exc).__name__}: {exc}"
                if contenido_activo()
                else motivo_de_error(exc),
                segundos_espera=(
                    None if isinstance(exc, TimeoutError)
                    else sum(esperas, 0.0)
                ),
            )

            if sin_cupo_diario(exc):
                _anotar_gemini(
                    str(kwargs.get("model", "")),
                    agotado=True,
                )
        except Exception:
            pass

        raise
    finally:
        _esperas_llamada.reset(token_esperas)

    if "mock_response" not in kwargs:  # fallo 92: una petición más del cupo de Gemini (las de los tests no cuentan)
        _anotar_gemini(_modelo_usado(respuesta, kwargs).rpartition(" → reserva ")[2])
    texto = ""
    try:
        uso_original = getattr(respuesta, "usage", None)

        if uso_original is None:
            uso = None
        elif hasattr(uso_original, "model_dump"):
            uso = uso_original.model_dump()
        elif isinstance(uso_original, dict):
            uso = dict(uso_original)
        else:
            uso = {
                "prompt_tokens": getattr(
                    uso_original, "prompt_tokens", None
                ),
                "completion_tokens": getattr(
                    uso_original, "completion_tokens", None
                ),
            }

        texto = respuesta.choices[0].message.content or ""
        cortada = getattr(respuesta.choices[0], "finish_reason", None) == "length"
        _registrar(
            tarea,
            _modelo_usado(respuesta, kwargs),
            kwargs.get("messages"),
            texto,
            uso,
            time.monotonic() - inicio,
            cortada=cortada,
            segundos_espera=sum(esperas, 0.0),
        )
    except Exception:
        pass  # una respuesta en streaming, por ejemplo: se devuelve igual, sin registrar
    # Fallo 82: una respuesta degenerada no llega al informe. Se pide a la siguiente reserva (con sus reglas y las que
    # quedan detrás); si no queda ninguna, se devuelve un aviso en lugar de la basura. No se lanza una excepción:
    # CrewAI repetiría la tarea (más peticiones del cupo) y, en la propuesta, tiraría las cuatro secciones.
    try:
        motivo = motivo_degenerada(texto) if isinstance(texto, str) else ""
    except Exception:
        motivo = ""  # la comprobación nunca puede romper la llamada
    if not motivo:
        return respuesta
    usado, quedan = _reservas_que_quedan(respuesta, kwargs)
    if not quedan:
        _escribir(f"[gateway] {tarea} · {usado} ha dado una respuesta degenerada ({motivo}) y no quedan reservas: "
                  "la sección sale vacía, con un aviso")
        respuesta.choices[0].message.content = AVISO_DEGENERADA
        return respuesta
    siguiente, resto = quedan[0], quedan[1:]
    _escribir(f"[gateway] {tarea} · {usado} ha dado una respuesta degenerada ({motivo}); pasa a la reserva "
              f"{siguiente.get('model')}")
    nuevos = {k: v for k, v in kwargs.items() if k not in ("num_retries", "timeout", "max_tokens", "fallbacks")}
    nuevos.update(siguiente)  # el modelo de la reserva y sus reglas
    if resto:
        nuevos["fallbacks"] = resto
    return _completion_registrada(*args, **nuevos)


if not getattr(litellm.completion, "aidm_gateway", False):  # una sola vez, aunque el módulo se importe de nuevo
    _completion_registrada.original = litellm.completion
    _completion_registrada.aidm_gateway = True
    litellm.completion = _completion_registrada
    logging.getLogger("LiteLLM").addFilter(_FiltroDeLiteLLM())  # fallos 92 y 148
    _num_reintentos.original = litellm.utils._get_wrapper_num_retries  # fallo 95
    litellm.utils._get_wrapper_num_retries = _num_reintentos
    _acompletion_con_turno.original = litellm.acompletion  # fallo 96
    litellm.acompletion = _acompletion_con_turno