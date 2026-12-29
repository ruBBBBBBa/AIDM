import json
import difflib
import os
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import litellm
from dotenv import load_dotenv

import logging
from pydantic import ValidationError
import decisiones
import gateway
import utils
import sesion

from utils import (
    FieldUpdate,
    LIST_FIELDS,
    ProblemScopeUpdateRequest,
    TEXT_FIELDS,
    VALORES_CERRADOS,
    update_problem_scope_tool,
    load_problem_case,
    _recent_chat_transcript,
    es_valor_de_relleno,
    respuesta_cerrada,
)

load_dotenv(".env")
logger = logging.getLogger("aidm")

# Fallo 36: el campo por el que pregunta el asistente se guarda en el caso, para leer la respuesta en el turno siguiente.
CAMPO_PREGUNTADO = "campo_preguntado"

# Fallo 68: los campos que ya se han vuelto a preguntar por una respuesta vaga (una sola vez cada uno)
CAMPOS_REPREGUNTADOS = "campos_repreguntados"
# El modelo de decisión lee la respuesta mientras el LLM prepara el turno: así no añade espera
_EN_PARALELO = ThreadPoolExecutor(max_workers=1, thread_name_prefix="decision")
REPREGUNTA = {
    "es": "Necesito algo más concreto para poder estimarlo, aunque sea aproximado: una cifra, un rango o un nombre. ",
    "en": "I need something a bit more concrete to work with, even if it's rough: a figure, a range or a name. ",
}
_PALABRAS_EN = {"the", "and", "we", "our", "is", "are", "it", "of", "to", "in", "for", "with", "you", "your",
                "an", "do", "don't", "have", "what", "how", "which", "quite", "lot", "some", "usual", "about"}
_PALABRAS_ES = {"el", "la", "los", "las", "de", "que", "y", "en", "un", "una", "por", "con", "para", "es", "son",
                "no", "lo", "se", "nos", "tenemos", "qué", "cuántos", "bastante", "bastantes", "algo", "normal"}


def _get_pending_fields(problem_case: dict[str, Any]) -> list[str]:
    pending: list[str] = []
    for field_key, field_data in problem_case.items():
        if field_key == "status":
            continue
        if not isinstance(field_data, dict) or "value" not in field_data:
            continue

        value = field_data["value"]
        # Vacío o relleno tipo "no mencionado": el campo sigue pendiente.
        if isinstance(value, str) and es_valor_de_relleno(value):
            pending.append(field_key)
        elif isinstance(value, list) and len(value) == 0:
            pending.append(field_key)
        elif value is None:
            pending.append(field_key)

    dynamic_missing: list[str] = []
    for field_key in pending:
        field_data = problem_case.get(field_key, {})
        description = (field_data.get("description") or "").strip() if isinstance(field_data, dict) else ""
        if description:
            dynamic_missing.append(f"{field_key}: {description}")
        else:
            dynamic_missing.append(field_key)

    return dynamic_missing  


def _extract_json_object(text: str) -> str:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?", "", cleaned).strip()
        cleaned = re.sub(r"```$", "", cleaned).strip()

    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start == -1 or end == -1 or end <= start:
        return "{}"
    return cleaned[start : end + 1]

# Fallo 109: el 18 nov, Flash-Lite escribió «alg\u00ún» (un \u con solo dos cifras) en el JSON del discovery. json.loads
# lo rechazó, el turno se quedó sin cambios ni respuesta y el asistente volvió a pedir el volumen. Ahora se quitan los
# escapes no válidos y, si aún no se lee, se prueba json_repair (si está instalado). El log dice qué ha pasado.
_ESCAPE_NO_VALIDO = re.compile(r'\\u(?![0-9a-fA-F]{4})[0-9a-fA-F]{0,3}|\\(?=[^"\\/bfnrtu])')


def _leer_json(raw_output: str, etiqueta: str = "discovery", si_falla: str = "el turno sale sin cambios") -> Any:
    """El objeto del JSON del modelo, o None si no se puede leer ni reparándolo.
    Fallo 132: etiqueta y si_falla, para que el resumidor del informe lo use con sus propias líneas de log."""
    bruto = _extract_json_object(raw_output)
    try:
        return json.loads(bruto, strict=False)
    except ValueError as exc:
        error = exc
    try:
        payload = json.loads(_ESCAPE_NO_VALIDO.sub("", bruto), strict=False)
        logger.warning("[%s] El JSON del modelo traía escapes no válidos (%s): se han quitado", etiqueta, error)
        return payload
    except ValueError:
        pass
    try:
        from json_repair import repair_json
        payload = repair_json(bruto, return_objects=True)
        if isinstance(payload, dict) and payload:
            logger.warning("[%s] El JSON del modelo no era válido (%s): se ha reparado con json_repair", etiqueta, error)
            return payload
    except Exception:
        pass
    logger.error("[%s] No se ha podido leer el JSON del modelo (%s): %s", etiqueta, error, si_falla)
    return None


def _parse_plan(raw_output: str, allowed_fields: set[str]) -> dict[str, Any]:
    parsed: dict[str, Any] = {"updates": [], "assistant_reply": "", "update_status": None, "campo_preguntado": None}
    payload = _leer_json(raw_output)  # fallo 109
    if not isinstance(payload, dict):
        return parsed

    updates = payload.get("updates")
    if isinstance(updates, list):
        safe_updates: list[dict[str, Any]] = []
        for upd in updates:
            if not isinstance(upd, dict):
                continue
            field_key = upd.get("field_key")
            # Fallo 75: una lista (evidencias) nunca se sustituye, se le añade. El 12 nov el modelo no puso operation en
            # el turno del plazo, se aplicó replace y se perdieron las notas de los 13 turnos anteriores
            operation = upd.get("operation") or ("merge" if field_key in LIST_FIELDS else "replace")
            if field_key in LIST_FIELDS and operation == "replace":
                operation = "merge"
            value = upd.get("value")
            if field_key not in allowed_fields:
                continue
            if operation not in {"replace", "append", "merge"}:
                continue
            if value is None:
                continue
            safe_updates.append({"field_key": field_key, "value": value, "operation": operation})
        parsed["updates"] = safe_updates

    assistant_reply = payload.get("assistant_reply")
    if isinstance(assistant_reply, dict):
        # Algunos modelos devuelven {"text": "..."} en vez del texto directamente
        assistant_reply = assistant_reply.get("text") or ""
    if isinstance(assistant_reply, str):
        parsed["assistant_reply"] = assistant_reply.strip()

    update_status = payload.get("update_status")
    if update_status in {"pending fields", "completed"}:
        parsed["update_status"] = update_status

    if payload.get("campo_preguntado") in TEXT_FIELDS:
        parsed["campo_preguntado"] = payload["campo_preguntado"]

    return parsed

#RED DE SEGURIDAD PARA QUE EL DISCOVERY NO SE INVENTE DATOS QUE NO HA DADO EL USUARIO O INFLE LOS DADOS
_CIFRA = re.compile(r"\d+(?:[.,]\d+)*")
_ENUMERACION = re.compile(r"\(\d{1,2}\)|(?:^|(?<=\s))\d{1,2}[.)](?=\s)")  # (1)  1.  2)
_TODO = re.compile(r"\b100\s?%")  # «100 %» es otra forma de decir «todo»
# Fallo 110: el 18 nov, Flash-Lite escribió «50 por ciento»; «ciento» se leía como 100, que el usuario no había dicho, y
# se descartaron los KPIs. «por ciento» y «por cien» se cambian por «%» antes de buscar las cifras.
_POR_CIENTO = re.compile(r"\bpor\s*cien(?:to)?\b", re.IGNORECASE)

# Interpretación conservadora de números escritos en español para el filtro antifabricación.
# Solo valida equivalencias numéricas: no cambia el texto guardado en los campos.
_UNIDADES_ES = {
    "cero": 0, "un": 1, "uno": 1, "una": 1, "dos": 2, "tres": 3,
    "cuatro": 4, "cinco": 5, "seis": 6, "siete": 7, "ocho": 8,
    "nueve": 9, "diez": 10, "once": 11, "doce": 12, "trece": 13,
    "catorce": 14, "quince": 15, "dieciseis": 16, "diecisiete": 17,
    "dieciocho": 18, "diecinueve": 19, "veinte": 20, "veintiuno": 21,
    "veintiun": 21, "veintiuna": 21, "veintidos": 22,
    "veintitres": 23, "veinticuatro": 24, "veinticinco": 25,
    "veintiseis": 26, "veintisiete": 27, "veintiocho": 28,
    "veintinueve": 29, "treinta": 30, "cuarenta": 40,
    "cincuenta": 50, "sesenta": 60, "setenta": 70,
    "ochenta": 80, "noventa": 90, "cien": 100,
}
_DECENAS_ES = {"treinta", "cuarenta", "cincuenta", "sesenta", "setenta", "ochenta", "noventa"}
_CENTENAS_ES = {
    "ciento": 100, "doscientos": 200, "doscientas": 200,
    "trescientos": 300, "trescientas": 300, "cuatrocientos": 400,
    "cuatrocientas": 400, "quinientos": 500, "quinientas": 500,
    "seiscientos": 600, "seiscientas": 600, "setecientos": 700,
    "setecientas": 700, "ochocientos": 800, "ochocientas": 800,
    "novecientos": 900, "novecientas": 900,
}

def _numeros_escritos(texto: str) -> set[str]:
    """Reconoce números españoles 0-999, sin inferir cantidades no expresadas."""
    import unicodedata
    normal = unicodedata.normalize("NFD", texto or "")
    normal = "".join(c for c in normal if unicodedata.category(c) != "Mn").lower()
    palabras = re.findall(r"(?<!\w)[a-zñ]+(?!\w)", normal)
    hallados = set()
    i = 0
    while i < len(palabras):
        palabra = palabras[i]
        valor = None
        avance = 1
        if palabra in _CENTENAS_ES:
            valor = _CENTENAS_ES[palabra]
            j = i + 1
            if j < len(palabras) and palabras[j] in _DECENAS_ES:
                valor += _UNIDADES_ES[palabras[j]]
                avance += 1
                if j + 2 < len(palabras) and palabras[j + 1] == "y" and palabras[j + 2] in _UNIDADES_ES and _UNIDADES_ES[palabras[j + 2]] < 10:
                    valor += _UNIDADES_ES[palabras[j + 2]]
                    avance += 2
            elif j < len(palabras) and palabras[j] in _UNIDADES_ES:
                valor += _UNIDADES_ES[palabras[j]]
                avance += 1
        elif palabra in _UNIDADES_ES:
            valor = _UNIDADES_ES[palabra]
            if palabra in _DECENAS_ES and i + 2 < len(palabras) and palabras[i + 1] == "y" and palabras[i + 2] in _UNIDADES_ES and _UNIDADES_ES[palabras[i + 2]] < 10:
                valor += _UNIDADES_ES[palabras[i + 2]]
                avance = 3
        if valor is not None:
            hallados.add(str(valor))
            i += avance
        else:
            i += 1
    return hallados

def _cifras(texto: str) -> set[str]:
    """Números que aparecen en un texto, sin separadores: '90.000' y '90000' cuentan igual.
    No cuentan los de una enumeración ni el «100 %»."""
    limpio = _TODO.sub("", _ENUMERACION.sub("", _POR_CIENTO.sub("%", texto or "")))  # fallo 110
    cifras = {c.replace(".", "").replace(",", "") for c in _CIFRA.findall(limpio)}
    return cifras | _numeros_escritos(limpio)


def _sin_cifras_inventadas(updates: list[dict[str, Any]], textos_usuario: str) -> list[dict[str, Any]]:
    """Quita los valores con cifras que el usuario no ha dicho: suelen ser estimaciones del modelo."""
    dichas = _cifras(textos_usuario)
    limpios: list[dict[str, Any]] = []
    for upd in updates:
        valor = upd.get("value")
        if isinstance(valor, list):  # evidencias: se quitan solo las frases con cifras inventadas
            buenas = [v for v in valor if not isinstance(v, str) or _cifras(v) <= dichas]
            if len(buenas) < len(valor):
                logger.warning("Evidencias descartadas en '%s': %d con cifras que el usuario no ha dicho",
                               upd.get("field_key"), len(valor) - len(buenas))
            if buenas:
                limpios.append({**upd, "value": buenas})
            continue
        nuevas = _cifras(valor) - dichas if isinstance(valor, str) else set()
        if nuevas:
            logger.warning("Cambio descartado en '%s': lleva cifras que el usuario no ha dicho (%s)",
                           upd.get("field_key"), ", ".join(sorted(nuevas)))
            continue
        limpios.append(upd)
    return limpios

# Fallo 107 (a): una evidencia que solo dice que algo no se ha mencionado no es una frase del usuario
_SOLO_AUSENCIA = re.compile(r"\b(?:no se (?:ha |han )?mencionad\w*|no se mencionan?|sin mencionar|no menciona\w*|"
                            r"no se (?:ha )?(?:especificad\w*|indicad\w*|detallad\w*)|no se (?:especifica|indica|detalla)n?|"
                            r"sin especificar|sin detallar|not mentioned|no mention)\b")


def _sin_notas_de_ausencia(updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fallo 107 (a): quita de las evidencias los valores que dicen que algo no se ha mencionado («No se menciona
    volumen de datos…», «Buscan servicio integral sin mencionar…»). Son notas del modelo, no frases del cliente, y los
    agentes las leían como datos. El 19 nov salieron tres en los dos primeros turnos."""
    limpios: list[dict[str, Any]] = []
    for upd in updates:
        valor = upd.get("value")
        if upd.get("field_key") != "evidencias" or not isinstance(valor, list):
            limpios.append(upd)
            continue
        buenas = [v for v in valor if not (isinstance(v, str) and _SOLO_AUSENCIA.search(utils._normalize_text(v)))]
        if len(buenas) < len(valor):
            logger.warning("Evidencias descartadas: %d dicen que algo no se ha mencionado", len(valor) - len(buenas))
        if buenas:
            limpios.append({**upd, "value": buenas})
    return limpios


# Fallo 120: una evidencia con una deducción del modelo («(implícito por objetivo de unificación)») no es una frase del
# usuario: el 21 nov salió una
_DEDUCCION = re.compile(r"\b(?:implicit[oa]s?|implicitamente|se (?:deduce|infiere|presupone|supone)|deducid[oa]s?|"
                        r"inferid[oa]s?|por deduccion|presumiblemente|implied|inferred)\b")


def _sin_deducciones(updates: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Fallo 120: quita de las evidencias las que llevan una deducción del modelo («implícito por…», «se deduce…»)."""
    limpios: list[dict[str, Any]] = []
    for upd in updates:
        valor = upd.get("value")
        if upd.get("field_key") != "evidencias" or not isinstance(valor, list):
            limpios.append(upd)
            continue
        buenas = [v for v in valor if not (isinstance(v, str) and _DEDUCCION.search(utils._normalize_text(v)))]
        if len(buenas) < len(valor):
            logger.warning("Evidencias descartadas: %d llevan una deducción del modelo", len(valor) - len(buenas))
        if buenas:
            limpios.append({**upd, "value": buenas})
    return limpios


# Fallo 107 (b): si el usuario no ha respondido y el LLM repite la pregunta casi igual, se pasa a otro campo
PARECIDO_MAXIMO = 0.8
OTRA_PREGUNTA = {
    "es": "Lo dejamos para más adelante. Para avanzar, necesito este dato: ",
    "en": "Let's come back to that later. To move on, I need this: ",
}


def _se_repite(respuesta: str, anterior: str) -> bool:
    """Fallo 107 (b): la respuesta es casi la misma pregunta que el turno anterior."""
    a, b = utils._normalize_text(respuesta or ""), utils._normalize_text(anterior or "")
    return bool(a and b) and difflib.SequenceMatcher(None, a, b).ratio() >= PARECIDO_MAXIMO


def _sin_repetir(llm_reply: str, campo: str | None, problem_case_before: dict[str, Any],
                 problem_case_after: dict[str, Any], user_prompt: str,
                 chat_history: list[dict[str, str]] | None) -> tuple[str, str | None]:
    """Fallo 107 (b): el 19 nov el turno 2 repitió con las mismas palabras la pregunta del objetivo, que el usuario no
    había respondido. Si la respuesta repite la pregunta anterior sobre el mismo campo, que sigue sin dato, se pregunta
    por el siguiente campo pendiente; ese queda para más adelante. Sin otro campo pendiente, se deja como está."""
    anterior = _ultima_pregunta(chat_history)
    pendientes = [p.partition(": ")[0] for p in _get_pending_fields(problem_case_after)]  # «campo: descripción»
    if (not campo or campo != problem_case_before.get(CAMPO_PREGUNTADO) or not _se_repite(llm_reply, anterior)
            or campo not in pendientes):
        return llm_reply, campo
    otros = [c for c in pendientes if c != campo]
    if not otros:
        return llm_reply, campo
    siguiente = otros[0]
    descripcion = (problem_case_after.get(siguiente) or {}).get("description") or siguiente
    palabras = re.findall(r"[a-záéíóúñ']+", f"{user_prompt} {anterior}".lower())
    idioma = "en" if sum(p in _PALABRAS_EN for p in palabras) > sum(p in _PALABRAS_ES for p in palabras) else "es"
    print(f"[discovery] {campo}: la pregunta se repetía igual; se pasa a {siguiente}")
    return OTRA_PREGUNTA[idioma] + descripcion, siguiente


# Fallo 107 (c): una frase que da el discovery o el caso por completado («El discovery se considera completado»)
_DICE_COMPLETADO = re.compile(r"\b(?:discovery|el caso|the case|tengo todo)\b[^.?!]*\b(?:completad[oa]|completed?)\b"
                              r"|\b(?:completad[oa]|completed?)\b[^.?!]*\b(?:discovery|el caso|the case)\b")

# Fallo 107 (d): el 20 nov el último turno guardó el equipo técnico y en la misma respuesta volvía a preguntar por él
YA_LO_TENGO = {
    "es": "Gracias, eso ya lo tengo. Para avanzar, necesito este dato: ",
    "en": "Thanks, I already have that. To move on, I need this: ",
}


def _sin_preguntar_lo_dicho(llm_reply: str, campo: str | None, problem_case_after: dict[str, Any], user_prompt: str,
                            chat_history: list[dict[str, str]] | None) -> tuple[str, str | None]:
    """Fallo 107 (d): si la pregunta es por un campo que ya tiene dato (de este turno o de antes), se pregunta por el
    primer campo pendiente. Sin campos pendientes, o sin campo preguntado, se deja como está."""
    datos = problem_case_after.get(campo) if campo else None
    pendientes = [p.partition(": ")[0] for p in _get_pending_fields(problem_case_after)]
    if not isinstance(datos, dict) or "value" not in datos or campo in pendientes or not pendientes:
        return llm_reply, campo
    siguiente = pendientes[0]
    descripcion = (problem_case_after.get(siguiente) or {}).get("description") or siguiente
    palabras = re.findall(r"[a-záéíóúñ']+", f"{user_prompt} {_ultima_pregunta(chat_history)}".lower())
    idioma = "en" if sum(p in _PALABRAS_EN for p in palabras) > sum(p in _PALABRAS_ES for p in palabras) else "es"
    print(f"[discovery] {campo}: ya tiene dato; se pregunta por {siguiente}")
    return YA_LO_TENGO[idioma] + descripcion, siguiente


def _apply_plan(plan: dict[str, Any]) -> dict:
# Cada cambio se construye por separado: si uno no tiene el formato esperado, se descarta solo ese.
    updates: list[FieldUpdate] = []
    for upd in plan.get("updates", []):
        try:
            updates.append(FieldUpdate(**upd))
        except ValidationError as exc:
            logger.warning("Cambio descartado en '%s': formato no válido (%s)",
                           upd.get("field_key"), exc.errors()[0]["msg"])

    request = ProblemScopeUpdateRequest(
        updates=updates,
        update_status=plan.get("update_status"),
    )
    return update_problem_scope_tool(request)

# Fallback
def _sync_status_with_content() -> None:
    problem_case = load_problem_case()
    pending = _get_pending_fields(problem_case)
    expected_status = "completed" if not pending else "pending fields"
    if problem_case.get("status") == expected_status:
        return

    request = ProblemScopeUpdateRequest(updates=[], update_status=expected_status)
    update_problem_scope_tool(request)


def _ultima_pregunta(chat_history: list[dict[str, str]] | None) -> str:
    """El último mensaje del asistente: la pregunta a la que contesta el mensaje actual del usuario."""
    for mensaje in reversed(chat_history or []):
        if mensaje.get("role") == "assistant":
            return mensaje.get("content", "")
    return ""


def _campo_por_decidir(problem_case: dict[str, Any]) -> tuple[str, dict] | None:
    """El campo por el que se preguntó en el turno anterior, si sigue sin valor (o None)."""
    campo = problem_case.get(CAMPO_PREGUNTADO)
    datos = problem_case.get(campo) if campo in TEXT_FIELDS else None
    if not isinstance(datos, dict) or not es_valor_de_relleno(datos.get("value")):
        return None
    return campo, datos


def _pedir_estado(problem_case: dict[str, Any], user_prompt: str, chat_history: list[dict[str, str]] | None):
    """Fallo 68: pide al modelo de decisión el estado de la respuesta en otro hilo, mientras responde el LLM.
    Devuelve el Future (o None si no hay campo por el que se haya preguntado)."""
    por_decidir = _campo_por_decidir(problem_case)
    if not por_decidir:
        return None
    if len(str(user_prompt).strip()) > decisiones.LARGO_MAXIMO_RESPUESTA:  # fallo 76: el turno no lo espera
        return None
    campo, datos = por_decidir
    return sesion.en_hilo(
        _EN_PARALELO,
        decisiones.estado_respuesta,
        campo,
        datos.get("description", ""),
        _ultima_pregunta(chat_history),
        str(user_prompt),
    )


def _resultado(futuro) -> tuple[str, float] | None:
    """Lo que ha decidido el modelo (o None si no hay decisión o ha fallado)."""
    if futuro is None:
        return None
    try:
        return futuro.result(timeout=decisiones.TIEMPO_MAXIMO + 15)
    except Exception as exc:
        logger.warning("[discovery] El modelo de decisión no ha contestado (%s)", type(exc).__name__)
        return None


def _con_respuesta_cerrada(updates: list[dict[str, Any]], problem_case: dict[str, Any], user_prompt: str,
                           decision: tuple[str, float] | None) -> tuple[list[dict[str, Any]], bool]:
    """Fallo 36: si el cliente dice que no sabe o que no aplica lo que se le preguntó, se guarda aunque el LLM no lo haga.
    Fallo 68: si la respuesta es vaga, no se guarda y se vuelve a preguntar (una vez por campo).

    Decide el modelo de decisión (decisiones.py, ya consultado en _pedir_estado); sin él, solo cuentan las frases
    claras («no lo sé», «no aplica»). Devuelve los updates y si hay que volver a preguntar por el campo.
    """
    por_decidir = _campo_por_decidir(problem_case)
    if not por_decidir:
        return updates, False  # no se preguntó por ningún campo, o ya tiene valor
    campo = por_decidir[0]
    estado, confianza = decision if decision else (respuesta_cerrada(user_prompt), 1.0)
    if (estado == "vaga" and confianza >= decisiones.CONFIANZA_MINIMA
            and campo not in (problem_case.get(CAMPOS_REPREGUNTADOS) or [])):
        print(f"[discovery] {campo}: respuesta vaga (modelo de decisión, {confianza:.2f}); se vuelve a preguntar")
        return [upd for upd in updates if upd.get("field_key") != campo], True
    if any(upd.get("field_key") == campo for upd in updates):
        return updates, False  # lo ha guardado el LLM; un «No lo sé» literal lo arregla _normalize_update_value()
    if estado in VALORES_CERRADOS and confianza >= decisiones.CONFIANZA_MINIMA:
        origen = f"modelo de decisión, {confianza:.2f}" if decision else "frase"
        print(f"[discovery] {campo}: {estado} ({origen}); se guarda «{VALORES_CERRADOS[estado]}»")
        return updates + [{"field_key": campo, "value": VALORES_CERRADOS[estado], "operation": "replace"}], False
    if estado == "dato":
        logger.warning("[discovery] %s: el modelo de decisión ve un dato (%.2f) que el LLM no ha guardado", campo, confianza)
    return updates, False


def _repregunta(user_prompt: str, chat_history: list[dict[str, str]] | None) -> str:
    """Fallo 68: la misma pregunta otra vez, con una frase que pide algo concreto, en el idioma del cliente."""
    pregunta = _ultima_pregunta(chat_history)
    palabras = re.findall(r"[a-záéíóúñ']+", f"{user_prompt} {pregunta}".lower())
    idioma = "en" if sum(p in _PALABRAS_EN for p in palabras) > sum(p in _PALABRAS_ES for p in palabras) else "es"
    return REPREGUNTA[idioma] + pregunta.strip()


def _apuntar_repreguntado(campo: str | None) -> None:
    """Apunta el campo como ya repreguntado (con None, borra la lista: al cerrar el caso)."""
    problem_case = load_problem_case()
    repreguntados = list(problem_case.get(CAMPOS_REPREGUNTADOS) or [])
    if campo and campo not in repreguntados:
        problem_case[CAMPOS_REPREGUNTADOS] = repreguntados + [campo]
    elif campo is None and CAMPOS_REPREGUNTADOS in problem_case:
        problem_case.pop(CAMPOS_REPREGUNTADOS)
    else:
        return
    utils.save_problem_case(problem_case)



def _guardar_campo_preguntado(campo: str | None) -> None:
    """Apunta en el caso el campo por el que pregunta el asistente (o lo quita si no pregunta por ninguno)."""
    problem_case = load_problem_case()
    if problem_case.get(CAMPO_PREGUNTADO) == campo:
        return
    if campo:
        problem_case[CAMPO_PREGUNTADO] = campo
    else:
        problem_case.pop(CAMPO_PREGUNTADO, None)
    utils.save_problem_case(problem_case)


def _build_assistant_reply(
    problem_case_before: dict[str, Any],
    problem_case_after: dict[str, Any],
    llm_reply: str = "",
) -> str:
    pending = _get_pending_fields(problem_case_after)
    completed_now = problem_case_after.get("status") == "completed" and not pending

    # Cierre determinista: cuando el caso está completo no dependemos del texto del LLM.
    if completed_now:
        return "Perfecto, ya tengo todo lo que necesitaba. El discovery ha quedado completado. Ahora voy a analizar toda la información para proponerte una estructura de solución."

    if llm_reply.strip():
        return llm_reply.strip()

    # Fallback basado en contenido: si el LLM ha fallado dando una reply, indicamos qué campos han cambiado y qué falta.
    # Este fallback no sirve de mucho, habria que quitarlo
    changed_fields: list[str] = []
    for field_key, field_data in problem_case_after.items():
        if field_key == "status" or not isinstance(field_data, dict):
            continue

        before_value = problem_case_before.get(field_key, {}).get("value")
        after_value = field_data.get("value")
        if before_value != after_value:
            changed_fields.append(field_key)

    if not pending:
        if changed_fields:
            return (
                "Perfecto. He actualizado el contexto del caso y ya tenemos todos los campos "
                "necesarios para pasar a la siguiente fase de análisis."
            )
        return "El contexto ya estaba completo. Si quieres, pasamos al diseño de solución."

    # Fallo 8: sin los nombres internos de los campos. Si no se guardó nada es que el modelo falló, y no se dice que se guardó
    if not changed_fields:
        return "No he podido procesar tu mensaje. ¿Puedes repetirlo, por favor?"

    first_pending, _, descripcion = pending[0].partition(": ")  # «campo: descripción»
    next_question = descripcion or (problem_case_after.get(first_pending) or {}).get("description") or "algún dato más del caso"
    return f"Gracias, lo he guardado. Para avanzar, necesito este dato: {next_question}"


class _DiscoveryNoDisponible(RuntimeError):
    """No se ha podido consultar el servicio de IA."""


MENSAJE_IA_NO_DISPONIBLE = (
    "El servicio de inteligencia artificial no está disponible "
    "en este momento. Los datos anteriores de tu proyecto se "
    "conservan. Intenta enviar tu último mensaje más tarde."
)


def _propose_plan_with_agent(user_prompt: str, chat_history: list[dict[str, str]] | None) -> dict[str, Any]:
    allowed_fields = set(TEXT_FIELDS) | set(LIST_FIELDS)
    model_name = gateway.modelo("discovery")
    if not model_name:
        raise _DiscoveryNoDisponible("Sin modelo configurado")

    problem_case = load_problem_case()
    pending = _get_pending_fields(problem_case)
    print(f"Campos pendientes detectados: {pending}")
    transcript = _recent_chat_transcript(chat_history)
    # fallo 67: la plataforma no es un dato que preguntar; fallo 68: los repreguntados tampoco
    internos = (CAMPO_PREGUNTADO, utils.PLATAFORMA_OBJETIVO, CAMPOS_REPREGUNTADOS)
    current_json = json.dumps({k: v for k, v in problem_case.items() if k not in internos},
                              ensure_ascii=False, indent=2)

    system_prompt = (
        "Eres un agente de discovery para proyectos de Data & AI de Inetum. "
        "Tu objetivo es recoger los datos que da el cliente y guardarlos en el caso, campo a campo.\n\n"
        "REGLAS ESTRICTAS:\n"
        "1. Guarda SOLO lo que el usuario ha dicho explícitamente, en este mensaje o en el historial. "
        "No deduzcas, no estimes ni completes nada por tu cuenta: si un dato no se ha dicho, el campo se queda pendiente. "
        "Nunca escribas cifras (volúmenes, porcentajes, importes, plazos) que el usuario no haya dado.\n"
        "2. Si el usuario da varios datos a la vez, guárdalos todos en este turno, cada uno en su campo, "
        "aunque no sea el campo por el que preguntaste. "
        # Fallo 120: el 21 nov el stack se quedó en «ERP antiguo» y los programas que nombró el cliente, en evidencias
        "Si da más detalle de un campo que ya tiene valor (por ejemplo, nombra los programas de un stack que estaba "
        "como «ERP antiguo»), reescribe ese campo con operation 'replace' y un valor que junte lo que ya tenía y lo "
        "nuevo; no lo dejes solo en evidencias.\n"
        "3. Valores breves y literales: una frase como máximo, con las palabras y cifras del usuario. "
        "Sin markdown (ni ** ni listas) y sin análisis ni recomendaciones: la solución la diseñan otros agentes después.\n"
        "4. En 'evidencias' (lista, operation 'merge') anota frases cortas de lo que ha dicho el usuario, nunca conclusiones tuyas "
        "(nada de «implícito por…» ni «se deduce…»), "
        "y sin cambiarles el sentido. Anota también ahí los detalles que no encajan en ningún campo.\n"
        "5. Campos sin dato: no los incluyas en 'updates' (nada de 'no mencionado', 'desconocido', 'N/A' ni similares). "
        "Una respuesta negativa SÍ es un dato y se guarda tal cual: si dice «no tenemos equipo de datos», escribe "
        "'No tiene equipo de datos'. El prefijo 'Confirmado por el usuario' es solo para dos casos: si dice que el tema "
        "no aplica a su proyecto ('Confirmado por el usuario: no aplica') o que no lo sabe "
        "('Confirmado por el usuario: no lo sabe'). No lo uses en ningún otro caso.\n"
        "6. Haz UNA sola pregunta, clara y breve, sobre el campo pendiente más relevante, y pon su field_key en "
        "'campo_preguntado' (null si no preguntas nada). "
        # Fallo 107 (b): el 19 nov repitió la pregunta del objetivo con las mismas palabras
        "Si el usuario no ha respondido a tu pregunta anterior, no la repitas igual: hazla de otra forma, con un "
        "ejemplo de respuesta, o pregunta por otro campo pendiente.\n"
        "7. Regla de cierre: si tras tus updates no quedan campos pendientes, usa update_status='completed' "
        "y un assistant_reply sin preguntas.\n"
        "8. Devuelve EXCLUSIVAMENTE un JSON válido, sin markdown ni texto extra, con este esquema "
        "(assistant_reply es un texto, no un objeto; un salto de línea dentro de un texto se escribe \\n):\n"
        '{"updates": [{"field_key": "...", "value": "...", "operation": "replace"}], '
        '"assistant_reply": "...", "campo_preguntado": "..." | null, '
        '"update_status": "pending fields" | "completed" | null}\n\n'
        "EJEMPLO. Pregunta: «¿Tenéis equipo de datos?». Respuesta: «No, IT son 5 personas y una sabe Python. "
        "Queremos que lo montéis vosotros y luego nos forméis.» Updates correctos: "
        "tiene_equipo_datos='No tiene equipo de datos'; tamano_equipo_tecnico='5 personas de IT, una sabe Python'; "
        "tipo_de_servicio='Que Inetum lo implemente y después forme al equipo del cliente'. Incorrecto: "
        "tiene_equipo_datos='Confirmado por el usuario: no aplica', o dejar el tipo de servicio solo en evidencias.\n\n"
        f"Campos válidos (únicos permitidos en field_key): {sorted(allowed_fields)}"
    )

    user_message = (
        f"Estado actual del JSON:\n{current_json}\n\n"
        f"Campos pendientes: {pending}\n\n"
        f"Historial reciente:\n{transcript}\n\n"
        f"Mensaje actual del usuario: {user_prompt}\n\n"
        "Devuelve el JSON con las actualizaciones y la siguiente pregunta al usuario."
    )

    print(f"Ejecutando discovery con modelo {model_name}...")
    try:
        response = gateway.completar(  # gateway (2): la llamada queda registrada, con las reservas del perfil
            model=model_name,
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
            temperature=0.1,
            num_retries=3,
        )
    except Exception as exc:
        raise _DiscoveryNoDisponible("Fallo del servicio de IA") from exc

    raw_output = response.choices[0].message.content or ""
    gateway.log_contenido("discovery", f"Raw output del agente:\n{raw_output}")  # fallo 13: lo que dice el cliente
    parsed_output = _parse_plan(raw_output, allowed_fields)
    gateway.log_contenido("discovery", f"Parsed output del agente:\n{parsed_output}")
    # Fallo 13: en el log, solo qué campos cambian y el estado, sin valores
    campos = [str(upd.get("field_key")) for upd in parsed_output.get("updates", [])]
    print(f"[discovery] El modelo actualiza {len(campos)} campos" + (f": {', '.join(campos)}" if campos else "")
          + f" · estado: {parsed_output.get('update_status') or 'sin cambio'}")

    return parsed_output


def run_agent(user_prompt, chat_history: list[dict[str, str]] | None = None):
    problem_case_before = load_problem_case()
    
    if problem_case_before.get("status") == "completed":
        return _build_assistant_reply(problem_case_before, problem_case_before, "")

    plan: dict[str, Any] = {"updates": [], "assistant_reply": "", "update_status": None}
    futuro = _pedir_estado(problem_case_before, user_prompt, chat_history)  # fallo 68: a la vez que el LLM
    try:
        plan = _propose_plan_with_agent(user_prompt, chat_history)
    except _DiscoveryNoDisponible as exc:
        cancelar = getattr(futuro, "cancel", None)
        if callable(cancelar):
            cancelar()

        logger.warning(
            "[discovery] Servicio de IA no disponible: %s",
            type(exc.__cause__ or exc).__name__,
        )
        return MENSAJE_IA_NO_DISPONIBLE
    except Exception as exc:
       # Falló la llamada al LLM (o leer su respuesta): se sigue con el plan vacío, pero queda registrado.
        logger.error("Falló la llamada al LLM del discovery: %s", exc)

     # Red de seguridad del prompt: un valor con cifras que el usuario no ha dicho es una estimación del modelo.
    textos_usuario = " ".join(
        m.get("content", "") for m in (chat_history or []) if m.get("role") == "user"
    ) + " " + str(user_prompt)
    plan["updates"] = _sin_cifras_inventadas(plan.get("updates", []), textos_usuario)
    plan["updates"] = _sin_notas_de_ausencia(plan["updates"])  # fallo 107 (a)
    plan["updates"] = _sin_deducciones(plan["updates"])  # fallo 120
    plan["updates"], repreguntar = _con_respuesta_cerrada(plan["updates"], problem_case_before, user_prompt,
                                                          _resultado(futuro))
    if repreguntar:
        plan["update_status"] = None  # el campo vago sigue pendiente: el caso no se puede cerrar en este turno

    if plan.get("updates") or plan.get("update_status") is not None:
        try:
            _apply_plan(plan)
        except Exception as exc:
            # Los cambios inválidos ya se descartan uno a uno; aquí solo llega un fallo inesperado
            # (p. ej. no se puede leer o escribir problem_case.json). Se registra en vez de ocultarlo.
            logger.error("No se pudo aplicar el plan del discovery: %s", exc)

    # Actualiza el status del caso según los campos pendientes, para mantener consistencia aunque el LLM no lo haya hecho bien.
    _sync_status_with_content()
    problem_case_after = load_problem_case()
    
    just_completed = (
        problem_case_before.get("status") != "completed"
        and problem_case_after.get("status") == "completed"
    )
    llm_reply = "" if just_completed else plan.get("assistant_reply", "")
    campo_preguntado = plan.get("campo_preguntado")

    # Si el LLM da el caso por cerrado pero quedan campos sin dato real, su despedida no vale: se pregunta por lo que falta.
    # Fallo 107 (c): también si lo dice solo en el texto. El 17 nov, con el caso vacío, «El discovery se considera
    # completado…»; si no marca update_status='completed', el texto pasaba tal cual
    pending = _get_pending_fields(problem_case_after)
    if pending and problem_case_after.get("status") != "completed" and (
            plan.get("update_status") == "completed" or _DICE_COMPLETADO.search(utils._normalize_text(llm_reply or ""))):
        campo_preguntado, _, primero = pending[0].partition(": ")
        llm_reply = f"Aún me faltan {len(pending)} datos para cerrar el caso. Empecemos por este: {primero or campo_preguntado}"
    elif not repreguntar:  # fallo 107 (d): no se pregunta por lo que ya está dicho
        llm_reply, campo_preguntado = _sin_preguntar_lo_dicho(llm_reply, campo_preguntado, problem_case_after,
                                                              user_prompt, chat_history)

    if repreguntar:  # fallo 68: la misma pregunta otra vez, en vez de la que traía el LLM
        campo_preguntado = problem_case_before[CAMPO_PREGUNTADO]
        llm_reply = _repregunta(user_prompt, chat_history)
        _apuntar_repreguntado(campo_preguntado)
    completado = problem_case_after.get("status") == "completed"
    if not repreguntar and not completado:  # fallo 107 (b): sin repetir la misma pregunta
        llm_reply, campo_preguntado = _sin_repetir(llm_reply, campo_preguntado, problem_case_before,
                                                   problem_case_after, user_prompt, chat_history)
    _guardar_campo_preguntado(None if completado else campo_preguntado)
    if completado:
        _apuntar_repreguntado(None)
    return _build_assistant_reply(problem_case_before, problem_case_after, llm_reply)