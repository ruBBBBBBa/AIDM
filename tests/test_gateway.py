"""Comprueba el gateway de modelos (gateway.py y data_structures/modelos.yaml).

Cada tarea tiene un perfil, y cada perfil una lista de modelos: el primero se usa y los demás son sus reservas. Con
MODELO_<TAREA> en el .env se pone otro modelo delante en una sola tarea. Cada llamada queda en el log y, con
GRABAR_LLAMADAS=1, en un archivo para comparar modelos.

No llama a ningún LLM: se sustituyen Crew.kickoff y litellm.completion por versiones simuladas, y donde hace falta
una llamada de verdad de CrewAI se usa la respuesta simulada de LiteLLM (mock_response), que no sale a la red.
No toca tu informe ni tu problem_case.json.

Uso (desde la carpeta del proyecto, con el venv activado):
    python tests/test_gateway.py
"""
import os
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent  # la carpeta del proyecto (este archivo está en tests/)
sys.path.insert(0, str(RAIZ))  # para importar utils, agents, graph… desde aquí
os.chdir(RAIZ)                 # para que las rutas relativas (data_structures/…) apunten al proyecto

import contextlib
import io
import json
import re
import shutil
import tempfile
from types import SimpleNamespace

import yaml
from crewai import Crew
from crewai.events import crewai_event_bus

import gateway
from datetime import datetime as _datetime
from datetime import datetime, timezone

class _Mediodia(_datetime):
    """Fallo 135: el reloj del gateway marca siempre las 12:00 de hoy. El cupo de Gemini vuelve a empezar a las 00:00 PT,
    y el resultado no puede depender de la hora a la que se lanza el test."""

    @classmethod
    def now(cls, tz=None):
        return _datetime.now(tz).replace(hour=12, minute=0, second=0, microsecond=0)


gateway.datetime = _Mediodia
gateway.CUPOS_PATH = Path(tempfile.mkdtemp()) / "cupos_gemini.json"  # antes de importar los agentes: nunca el tuyo
import utils
import agents.discovery_agent_logic as discovery
import agents.estimation_crew as ec
import agents.proposal_crew as pc
import agents.roadmap_builder as rb
import agents.structure_proposal_agent_logic as sp

# El .env de quien ejecuta el test no cuenta: sin MODELO_* ni grabación
for clave in [c for c in os.environ if c.startswith("MODELO_")] + ["GRABAR_LLAMADAS"]:
    os.environ.pop(clave, None)
# Fallo 92: el contador de Gemini del test va aparte; el tuyo (data_structures/cupos_gemini.json) no se toca
gateway.CUPOS_PATH = Path(tempfile.mkdtemp()) / "cupos_gemini.json"

config = yaml.safe_load(Path("data_structures/modelos.yaml").read_text(encoding="utf-8"))
PERFILES, TAREAS = config["perfiles"], config["tareas"]
PROVEEDORES = ("groq/", "gemini/", "mistral/", "sambanova/", "nvidia_nim/", "cloudflare/")

# 1) El yaml: cada tarea tiene un perfil que existe, las tareas son justo las que piden los agentes, y cada modelo
#    lleva uno de los seis proveedores
codigo = "".join(p.read_text(encoding="utf-8") for p in Path("agents").glob("*.py"))
pedidas = set(re.findall(r'gateway\.modelo\("(\w+)"\)', codigo))
assert set(TAREAS) == pedidas, set(TAREAS) ^ pedidas
assert all(perfil in PERFILES for perfil in TAREAS.values()), "una tarea apunta a un perfil que no existe"
assert config["por_defecto"] in PERFILES
for perfil, lista in PERFILES.items():
    assert lista and all(m.startswith(PROVEEDORES) for m in lista), (perfil, lista)
modelos_configurados = {
    modelo
    for lista in PERFILES.values()
    for modelo in lista
}

modelos_sin_precio = modelos_configurados - set(config["precios"])

assert not modelos_sin_precio, (
    f"Modelos sin tarifa: {sorted(modelos_sin_precio)}"
)
print(f"OK 1: las {len(TAREAS)} tareas tienen perfil, y los {len(PERFILES)} perfiles usan los seis proveedores")

# 2) modelo(): el primero del perfil, con las demás como reservas; MODELO_<TAREA> va delante; sin tarea, el perfil
#    por defecto
log = io.StringIO()
with contextlib.redirect_stdout(log):
    costes = gateway.modelo("costes")
assert costes == PERFILES["calculo"][0] and costes.tarea == "costes"
assert list(costes.reservas) == PERFILES["calculo"][1:]
assert f"[gateway] costes: {PERFILES['calculo'][0]} (perfil calculo; reservas: " in log.getvalue(), log.getvalue()
os.environ["MODELO_COSTES"] = "groq/openai/gpt-oss-120b"
with contextlib.redirect_stdout(io.StringIO()):
    propio = gateway.modelo("costes")
    nueva = gateway.modelo("tarea_nueva")
assert propio == "groq/openai/gpt-oss-120b" and list(propio.reservas) == PERFILES["calculo"]
del os.environ["MODELO_COSTES"]
assert nueva == PERFILES[config["por_defecto"]][0]
print("OK 2: cada tarea usa el primero de su perfil con el resto de reserva; MODELO_COSTES va delante")

# 3) build_llm(): las reservas van con sus reglas, la tarea va en la etiqueta y Gemini pasa por LiteLLM; un modelo
#    pasado a mano (los tests) no lleva reservas
with contextlib.redirect_stdout(io.StringIO()):
    llm = gateway.build_llm(gateway.modelo("costes"))
assert llm.model == PERFILES["calculo"][0] and llm.is_litellm
assert llm.additional_params["metadata"] == {"aidm_tarea": "costes"}
reservas = llm.additional_params["fallbacks"]
assert [r["model"] for r in reservas] == PERFILES["calculo"][1:]
assert {"model": "cloudflare/@cf/openai/gpt-oss-120b", "num_retries": 2, "timeout": 300, "max_tokens": 8192} in reservas  # las reglas de la reserva
assert llm.timeout == 300  # sin tope, el 3 nov el equipo esperó 2 × 600 s a Gemini
assert gateway.parametros("cloudflare/@cf/openai/gpt-oss-120b") == {"num_retries": 2, "timeout": 300, "max_tokens": 8192}
assert gateway.build_llm("gemini/gemini-3.6-flash").is_litellm
assert gateway.parametros("groq/openai/gpt-oss-20b") == {"num_retries": 0, "timeout": 300, "max_tokens": 4096}
# Las reglas del proveedor valen para cualquier modelo suyo, aunque no esté en el yaml, y las del modelo mandan
assert gateway.parametros("nvidia_nim/otro/modelo") == {"num_retries": 0, "timeout": 100}
reglas = {"proveedores": {"sambanova": {"num_retries": 0, "timeout": 100}}, "modelos": {"sambanova/x": {"timeout": 50}}}
assert gateway._reglas("sambanova/x", reglas) == {"num_retries": 0, "timeout": 50}
assert gateway._reglas("sambanova/y", reglas) == {"num_retries": 0, "timeout": 100}
assert utils.build_llm is gateway.build_llm
print("OK 3: cada modelo y sus reservas llevan sus reglas, con 5 minutos como máximo por intento, y Gemini va por LiteLLM")

# 4) Cada agente usa el modelo de su tarea: se le da uno distinto a cada una
for tarea in TAREAS:
    os.environ[f"MODELO_{tarea.upper()}"] = f"groq/prueba-{tarea}"
roles = {datos["role"].strip(): clave for clave, datos in utils.load_agents_config().items()}
usados: dict[str, dict[str, str]] = {}
fase = ""


def kickoff_simulado(self, *args, **kwargs):
    for task in self.tasks:
        clave = task.name or roles[task.agent.role.strip()]  # perfiles y equipo comparten rol: van por su nombre
        usados.setdefault(fase, {})[clave] = task.agent.llm.model
        task.output = SimpleNamespace(raw="texto", pydantic=None)
        if getattr(self, "task_callback", None):
            self.task_callback(SimpleNamespace(raw="texto"))
    return SimpleNamespace(raw="texto")


def completion_simulada(**kwargs):
    usados.setdefault(fase, {})["litellm"] = kwargs["model"]
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
        content=json.dumps({"updates": [], "assistant_reply": "¿Cuál es el sector?", "update_status": None})))])


completion_real = discovery.litellm.completion
Crew.kickoff = kickoff_simulado
discovery.litellm.completion = completion_simulada
os.environ["INFRACOST_API_KEY"] = "prueba"  # para que se pida el modelo de Terraform; no se llama a Infracost
ec._resolve_infracost_binary = lambda: "infracost"
ec._generate_terraform_from_proposal = lambda propuesta, modelo: usados.setdefault(fase, {}).update(terraform=modelo) or ""
copia = Path(tempfile.mkdtemp()) / "informe.html"
shutil.copy("data_structures/solution_builder_report.html", copia)
rb.REPORT_PATH = copia
CASO = {"cloud_provider": {"description": "", "value": "Azure"}, "status": "completed"}

with contextlib.redirect_stdout(io.StringIO()):
    fase = "discovery"; discovery._propose_plan_with_agent("Somos una distribuidora", [])
    fase = "estructura"; sp.build_structure_proposal(CASO, chat_history=[])
    fase = "propuesta"; pc.run_proposal_crew("ESTRUCTURA", CASO, chat_history=[])
    fase = "costes"; ec.run_estimation_crew("PROPUESTA", problem_case=CASO)
    fase = "roadmap"; rb.roadmap_builder("PROPUESTA", problem_case=CASO)

p = lambda tarea: f"groq/prueba-{tarea}"
assert usados["discovery"] == {"litellm": p("discovery")}, usados["discovery"]
assert usados["estructura"] == {"structure_proposal_agent": p("estructura")}, usados["estructura"]
assert usados["propuesta"] == {"structure_proposal_agent": p("arquitectura"), "data_governance_agent": p("gobernanza"),
                               "data_ai_strategist": p("estrategia"),
                               "bi_visualization_specialist": p("visualizacion")}, usados["propuesta"]
assert usados["costes"] == {"terraform": p("terraform"), "costes": p("costes"), "perfiles": p("perfiles"),
                            "equipo": p("equipo")}, usados["costes"]
assert usados["roadmap"] == {"resume_agent": p("resumen"), "data_sources_agent": p("roadmap_fuentes"),
                             "ingestion_agent": p("roadmap_ingesta"), "storage_agent": p("roadmap_almacenamiento"),
                             "etl_processing_agent": p("roadmap_etl"), "modeling_serving_agent": p("roadmap_modelado"),
                             "ml_mlops_agent": p("roadmap_ml"), "bi_visualization_agent": p("roadmap_bi")}, usados["roadmap"]
for tarea in TAREAS:
    del os.environ[f"MODELO_{tarea.upper()}"]
print("OK 4: cada tarea usa su modelo; los perfiles del equipo ya no comparten modelo con el JSON del equipo")

# 5) Si un test pasa el modelo a la crew, vale para todos sus agentes, sin reservas (como antes)
usados.clear()
with contextlib.redirect_stdout(io.StringIO()):
    fase = "costes"; ec.run_estimation_crew("PROPUESTA", "groq/fijo", problem_case=CASO)
assert set(usados["costes"].values()) == {"groq/fijo"}, usados
print("OK 5: con el modelo pasado a mano, toda la crew usa ese")

# 6) Registro: cada llamada deja su línea en el log y, con GRABAR_LLAMADAS=1, se guarda para comparar modelos
discovery.litellm.completion = completion_real
grabaciones = Path(tempfile.mkdtemp()) / "grabaciones"
gateway.GRABACIONES, gateway._archivo = grabaciones, None
os.environ["GRABAR_LLAMADAS"] = "1"
log = io.StringIO()
with contextlib.redirect_stdout(log):
    llm = gateway.build_llm(gateway.modelo("costes"))
    llm.additional_params["mock_response"] = '{"componentes": []}'  # LiteLLM responde esto sin salir a la red
    llm.call([{"role": "user", "content": "Valora los componentes"}])
    gateway.completar(gateway.modelo("discovery"), [{"role": "user", "content": "Somos una distribuidora"}],
                      mock_response='{"updates": []}')
    crewai_event_bus.flush()
del os.environ["GRABAR_LLAMADAS"]
lineas = log.getvalue()
assert re.search(rf"\[gateway\] costes · {re.escape(PERFILES['calculo'][0])} · \d+ tokens de entrada y \d+ de salida · \d+,\d s", lineas), lineas
assert re.search(rf"\[gateway\] discovery · {re.escape(PERFILES['extraccion'][0])} · \d+ tokens de entrada", lineas), lineas
grabadas = [json.loads(l) for f in grabaciones.glob("*.jsonl") for l in f.read_text(encoding="utf-8").splitlines()]
por_tarea = {g["tarea"]: g for g in grabadas}
assert set(por_tarea) == {"costes", "discovery"}, grabadas
assert por_tarea["costes"]["respuesta"] == '{"componentes": []}'
assert por_tarea["costes"]["mensajes"][-1]["content"] == "Valora los componentes"
assert por_tarea["discovery"]["mensajes"] == [{"role": "user", "content": "Somos una distribuidora"}]
print("OK 6: cada llamada sale en el log con sus tokens y segundos, y con GRABAR_LLAMADAS=1 se guarda su prompt")

# 7) Si responde una reserva, el log lo dice (el 3 nov decía Gemini 3.8 Flash en el roadmap y respondieron las reservas)
import litellm
log = io.StringIO()
with contextlib.redirect_stdout(log):
    llm = gateway.build_llm(gateway.modelo("arquitectura"))
    llm.additional_params["num_retries"] = 0
    llm.additional_params["mock_response"] = litellm.RateLimitError("Rate limit exceeded", llm_provider="mistral",
                                                                    model=PERFILES["redaccion"][0])
    llm.additional_params["fallbacks"][0]["mock_response"] = "Respuesta de la reserva"
    assert llm.call([{"role": "user", "content": "Escribe la arquitectura"}]) == "Respuesta de la reserva"
assert f"[gateway] arquitectura · {PERFILES['redaccion'][0]} → reserva {PERFILES['redaccion'][1]} · " in log.getvalue(), log.getvalue()
print("OK 7: si el primer modelo falla y responde una reserva, la línea del log lo dice")

# 8) Una respuesta que llega al límite de tokens sale como «cortada» en el log y en la grabación (el 5 nov, la
#    gobernanza de Gemma 4 en SambaNova acabó a media palabra al llenar su ventana de 8.192 tokens)
def completion_cortada(*args, **kwargs):
    return SimpleNamespace(model="gemma-4-31B-it", _hidden_params={"custom_llm_provider": "sambanova"},
                           choices=[SimpleNamespace(message=SimpleNamespace(content="…que el técnico de Iber"),
                                                    finish_reason="length")],
                           usage=SimpleNamespace(prompt_tokens=7154, completion_tokens=1038))


original, gateway._completion_registrada.original = gateway._completion_registrada.original, completion_cortada
gateway._archivo = None
os.environ["GRABAR_LLAMADAS"] = "1"
log = io.StringIO()
try:
    with contextlib.redirect_stdout(log):
        litellm.completion(model="sambanova/gemma-4-31B-it", messages=[{"role": "user", "content": "Gobernanza"}],
                           metadata={"aidm_tarea": "gobernanza"})
finally:
    gateway._completion_registrada.original = original
    del os.environ["GRABAR_LLAMADAS"]
assert "[gateway] gobernanza · sambanova/gemma-4-31B-it · 7.154 tokens de entrada y 1.038 de salida · " in log.getvalue()
assert log.getvalue().rstrip().endswith("· cortada: ha llegado al límite de tokens"), log.getvalue()
grabada = json.loads(gateway._archivo.read_text(encoding="utf-8").splitlines()[-1])
assert grabada["tarea"] == "gobernanza" and grabada["cortada"] is True
print("OK 8: una respuesta cortada por el límite de tokens lo dice en el log y en la grabación")

# 9) Fallo 82: el detector de respuestas degeneradas. El 12 nov la fase de BI fueron 8.192 «!»; las tablas markdown,
#    los separadores y las listas largas no son degenerados
parrafo = ("La capa de ingesta recoge los pedidos del ERP cada noche y los deja en la zona de datos sin procesar; "
           "después se limpian, se deduplican y se cruzan con el inventario para los cuadros de mando de ventas. ")
tabla = ("| Servicio | Uso | Justificación |\n|" + "-" * 40 + "|" + "-" * 40 + "|" + "-" * 60 + "|\n"
         + "".join(f"| Servicio {i} | Ingesta del sistema {i} | Se elige por coste y porque el equipo lo conoce ({i}) |\n"
                   for i in range(200)))
normales = {
    "párrafos": parrafo * 40,
    "tabla markdown con separadores largos": parrafo + tabla,
    "separador de 2.000 guiones": parrafo + "\n" + "-" * 2000 + "\n" + parrafo,
    "fila de separación de 150 columnas": "|" + "---|" * 150 + "\n" + parrafo * 3,
    "lista larga": "".join(f"- Paso {i}: revisar la tabla de pedidos del día {i} y avisar si faltan filas.\n"
                           for i in range(300)),
    "texto corto repetido": "ok " * 30,
    "JSON": json.dumps({"componentes": [{"componente": f"Servicio {i}", "unidades": i, "precio_unitario_eur": 0.5}
                                        for i in range(100)]}, ensure_ascii=False),
}
for nombre, texto in normales.items():
    assert gateway.motivo_degenerada(texto) == "", (nombre, gateway.motivo_degenerada(texto))
assert gateway.motivo_degenerada("!" * 8192) == "«!» repetido 8.192 veces seguidas"
assert gateway.motivo_degenerada(parrafo + "!" * 500) != ""            # basura detrás de un texto bueno
assert gateway.motivo_degenerada("datos " * 500) != ""                  # una palabra en bucle
assert gateway.motivo_degenerada("ab" * 1000 + parrafo) != ""
assert gateway.motivo_degenerada(("!?" * 7 + " ") * 200) != ""          # pocos caracteres distintos, sin trozo repetido largo
print("OK 9: el detector marca los 8.192 «!» y las repeticiones, y no las tablas, los separadores ni las listas")


# 10) Fallo 82: una respuesta degenerada pasa a la siguiente reserva, con sus reglas; si ninguna da una buena, la
#     sección lleva un aviso, nunca la basura. El log dice qué modelo la dio y a qué reserva pasa
def respuesta_de(modelo: str, texto: str):
    proveedor, _, nombre = modelo.partition("/")
    return SimpleNamespace(model=nombre, _hidden_params={"custom_llm_provider": proveedor},
                           choices=[SimpleNamespace(message=SimpleNamespace(content=texto), finish_reason="length")],
                           usage=SimpleNamespace(prompt_tokens=5000, completion_tokens=8192))


llamadas = []


def completion_degenerada(*args, **kwargs):
    llamadas.append(kwargs)
    return respuesta_de(kwargs["model"], textos.get(kwargs["model"], "!" * 8192))


async def acompletion_degenerada(*args, **kwargs):  # fallo 147: con reservas la llamada entra por acompletion
    return completion_degenerada(*args, **kwargs)


tecnico = PERFILES["tecnico"]
original, gateway._completion_registrada.original = gateway._completion_registrada.original, completion_degenerada
original_a, gateway._acompletion_con_turno.original = gateway._acompletion_con_turno.original, acompletion_degenerada
try:
    textos = {tecnico[1]: parrafo * 10}  # el primero da basura y la primera reserva da un texto bueno
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        r = litellm.completion(model=str(bi := gateway.modelo("roadmap_bi")), **gateway.parametros(bi),
                               messages=[{"role": "user", "content": "Fase de BI"}])
    assert r.choices[0].message.content == parrafo * 10
    assert [k["model"] for k in llamadas] == tecnico[:2], llamadas
    assert llamadas[1]["metadata"] == {"aidm_tarea": "roadmap_bi"}
    reglas_reserva = gateway._reglas(tecnico[1])  # las reglas de la reserva, y no las del primero
    assert all(llamadas[1][k] == v for k, v in reglas_reserva.items()), llamadas[1]
    assert ("max_tokens" in llamadas[1]) == ("max_tokens" in reglas_reserva), llamadas[1]
    assert [f["model"] for f in llamadas[1]["fallbacks"]] == tecnico[2:]  # las que quedan detrás
    assert (f"[gateway] roadmap_bi · {tecnico[0]} ha dado una respuesta degenerada (" in log.getvalue()
            and f"pasa a la reserva {tecnico[1]}" in log.getvalue()), log.getvalue()

    llamadas.clear(); textos = {}  # ninguna da un texto bueno: aviso, y se han probado todas una vez
    log = io.StringIO()
    with contextlib.redirect_stdout(log):
        r = litellm.completion(model=str(bi := gateway.modelo("roadmap_bi")), **gateway.parametros(bi),
                               messages=[{"role": "user", "content": "Fase de BI"}])
    assert r.choices[0].message.content == gateway.AVISO_DEGENERADA and "!!!" not in r.choices[0].message.content
    assert [k["model"] for k in llamadas] == tecnico, llamadas
    assert f"[gateway] roadmap_bi · {tecnico[-1]} ha dado una respuesta degenerada" in log.getvalue()
    assert "no quedan reservas: la sección sale vacía, con un aviso" in log.getvalue(), log.getvalue()

    llamadas.clear(); textos = {tecnico[0]: parrafo * 10}  # una respuesta buena no se toca
    with contextlib.redirect_stdout(io.StringIO()):
        r = litellm.completion(model=str(bi := gateway.modelo("roadmap_bi")), **gateway.parametros(bi), messages=[])
    assert r.choices[0].message.content == parrafo * 10 and len(llamadas) == 1
finally:
    gateway._completion_registrada.original = original
    gateway._acompletion_con_turno.original = original_a
print("OK 10: una respuesta degenerada pasa a la siguiente reserva y, si ninguna vale, la sección lleva un aviso")

# 11) Fallo 92: las peticiones de hoy a cada modelo de Gemini se guardan entre ejecuciones y vuelven a cero a las 00:00 PT;
#     un «sin cupo» de Google lo deja agotado hasta el reinicio. El log lo dice al empezar el informe y al final
import logging
from datetime import datetime

flash, lite = "gemini/gemini-3.6-flash", "gemini/gemini-3.5-flash-lite"
gateway.CUPOS_PATH = Path(tempfile.mkdtemp()) / "cupos_gemini.json"
# Horario de invierno: medianoche del Pacífico = 08:00 UTC.
assert gateway._dia_de_cupo(
    "00:00",
    datetime(2026, 12, 22, 7, 59, tzinfo=timezone.utc),
) == "2026-12-21"

assert gateway._dia_de_cupo(
    "00:00",
    datetime(2026, 12, 22, 8, 0, tzinfo=timezone.utc),
) == "2026-12-22"

# Horario de verano: medianoche del Pacífico = 07:00 UTC.
assert gateway._dia_de_cupo(
    "00:00",
    datetime(2026, 7, 15, 6, 59, tzinfo=timezone.utc),
) == "2026-07-14"

assert gateway._dia_de_cupo(
    "00:00",
    datetime(2026, 7, 15, 7, 0, tzinfo=timezone.utc),
) == "2026-07-15"

ayer = datetime(2026, 11, 12, 23, 30)
hoy = datetime(2026, 11, 13, 0, 30)
for _ in range(15):
    gateway._anotar_gemini(flash, ahora=ayer)
gateway._anotar_gemini("mistral/mistral-large-4", ahora=hoy)  # solo cuenta Gemini
estado = {m: (n, agotado) for m, n, _, agotado in gateway.cupos_gemini(ahora=ayer)}
assert estado[flash] == (15, False) and estado[lite] == (0, False), estado
assert {m: n for m, n, _, _ in gateway.cupos_gemini(ahora=hoy)}[flash] == 0  # a las 00:00 PT vuelve a empezar
for _ in range(3):
    gateway._anotar_gemini(flash, ahora=hoy)
assert json.loads(gateway.CUPOS_PATH.read_text(encoding="utf-8"))["modelos"][flash]["peticiones"] == 3

# Las respuestas de verdad de Gemini cuentan (la que responde, aunque sea una reserva); las simuladas, no
gateway.CUPOS_PATH = Path(tempfile.mkdtemp()) / "cupos_gemini.json"

original = gateway._completion_registrada.original
original_a = gateway._acompletion_con_turno.original

gateway._completion_registrada.original = completion_degenerada
gateway._acompletion_con_turno.original = acompletion_degenerada

try:
    textos = {tecnico[0]: parrafo * 10}

    with contextlib.redirect_stdout(io.StringIO()):
        litellm.completion(
            model=str(bi),
            **gateway.parametros(bi),
            messages=[],
        )
        litellm.completion(
            model=str(bi),
            **gateway.parametros(bi),
            messages=[],
            mock_response="simulada",
        )
finally:
    gateway._completion_registrada.original = original
    gateway._acompletion_con_turno.original = original_a

assert {m: n for m, n, _, _ in gateway.cupos_gemini()}[flash] == 1
# Un «sin cupo» del día en la lista de reservas (lo escribe LiteLLM) o sin reservas (la excepción) lo deja agotado.
# Fallo 92 (16 nov): el de por minuto, no (el 14 nov dejó Gemini «agotado» con 15 de 20). Los textos son los de Google
DIARIO = ('litellm.RateLimitError: geminiException - {"error": {"code": 429, "message": "You exceeded your current quota'
          '. Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: '
          '20, model: gemini-3.6-flash, description: Generate content requests per day limit exceeded on Free Tier.", '
          '"status": "RESOURCE_EXHAUSTED", "details": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"'
          ', "quotaValue": "20"}]}}')
POR_MINUTO = ('litellm.RateLimitError: geminiException - {"error": {"code": 429, "message": "You exceeded your current '
              'quota. Quota exceeded for metric: generativelanguage.googleapis.com/generate_content_free_tier_requests'
              ', limit: 5, model: gemini-3.6-flash", "status": "RESOURCE_EXHAUSTED", "details": [{"quotaId": '
              '"GenerateRequestsPerMinutePerProjectPerModel-FreeTier", "quotaValue": "5"}]}}')
assert gateway.sin_cupo_diario(DIARIO) and not gateway.sin_cupo_diario(POR_MINUTO)
assert not gateway.sin_cupo_diario("503 UNAVAILABLE This model is currently experiencing high demand")
logging.getLogger("LiteLLM").error("Fallback attempt failed for model %s: %s", lite, POR_MINUTO)
logging.getLogger("LiteLLM").error("Fallback attempt failed for model %s: %s", lite, "503 UNAVAILABLE high demand")
estado = {m: (n, agotado) for m, n, _, agotado in gateway.cupos_gemini()}
assert estado[lite] == (0, False), estado  # ni el de por minuto ni un 503 agotan el cupo del día
logging.getLogger("LiteLLM").error("Fallback attempt failed for model %s: %s", flash, DIARIO)
estado = {m: (n, agotado) for m, n, _, agotado in gateway.cupos_gemini()}
assert estado[flash] == (1, True), estado


def sin_cupo(*args, **kwargs):
    raise litellm.RateLimitError(DIARIO, llm_provider="gemini", model=kwargs["model"])


original, gateway._completion_registrada.original = gateway._completion_registrada.original, sin_cupo
try:
    with contextlib.redirect_stdout(io.StringIO()):
        litellm.completion(model=lite, messages=[], metadata={"aidm_tarea": "resumen"})
except litellm.RateLimitError:
    pass
finally:
    gateway._completion_registrada.original = original
assert {m: agotado for m, _, _, agotado in gateway.cupos_gemini()}[lite] is True

log = io.StringIO()
with contextlib.redirect_stdout(log):
    gateway.escribir_cupos("Al empezar el informe")
    gateway._consumo.clear()
    gateway._sumar(flash, 1000, 500)
    gateway.resumen_consumo()
assert "[gateway] Al empezar el informe, cupo de Gemini (vuelve a empezar a las 00:00 PT): " in log.getvalue()
assert f"{flash}: agotado hasta las 00:00 PT (1 de 20 peticiones hoy)" in log.getvalue(), log.getvalue()
assert f"  {flash}, cupo de hoy: agotado hasta las 00:00 PT (1 de 20 peticiones hoy)" in log.getvalue(), log.getvalue()
gateway.CUPOS_PATH = Path(tempfile.mkdtemp()) / "cupos_gemini.json"
for _ in range(9):
    gateway._anotar_gemini(flash)
log = io.StringIO()
with contextlib.redirect_stdout(log):
    gateway.escribir_cupos()
assert f"{flash}: quedan 11 de 20 peticiones hoy" in log.getvalue(), log.getvalue()
assert f"{lite}: quedan 20 de 20 peticiones hoy" in log.getvalue(), log.getvalue()
print("OK 11: el cupo de Gemini se cuenta entre ejecuciones, vuelve a empezar a las 00:00 PT y un «sin cupo» lo agota")

# 12) Fallo 95: un 403 de plan (tier_not_allowed) no se reintenta, el modelo se salta durante el resto del proceso y el
#     log lo dice una sola vez. El 14 nov, Mistral Large 4 lo dio en las 7 llamadas de redacción, con 2 reintentos cada una
TIER = ('{"object":"error","message":"This model is not available in your subscription tier","type":"tier_not_allowed",'
        '"param":null,"code":"1910","raw_status_code":403}')
redaccion = PERFILES["redaccion"]
gateway._saltados.clear()
decididos = []
original_reintentos = gateway._num_reintentos.original
gateway._num_reintentos.original = lambda **k: decididos.append(k["exception"]) or original_reintentos(**k)
log = io.StringIO()
try:
    with contextlib.redirect_stdout(log):
        llm = gateway.build_llm(gateway.modelo("arquitectura"))
        llm.additional_params["mock_response"] = litellm.APIError(status_code=403, message=TIER, llm_provider="mistral",
                                                                  model=redaccion[0])
        llm.additional_params["fallbacks"][0]["mock_response"] = "Arquitectura de la reserva"
        assert llm.call([{"role": "user", "content": "Escribe la arquitectura"}]) == "Arquitectura de la reserva"
        gobernanza = gateway.modelo("gobernanza")  # la tarea siguiente ya no lo lleva
        llm = gateway.build_llm(gateway.modelo("estrategia"))
finally:
    gateway._num_reintentos.original = original_reintentos
assert not decididos, "un error de plan no pasa por los reintentos de LiteLLM"
assert list(gateway._saltados) == [redaccion[0]], gateway._saltados
assert gobernanza == redaccion[1] and redaccion[0] not in gobernanza.reservas, (gobernanza, gobernanza.reservas)
assert log.getvalue().count("no está en el plan de su proveedor") == 1, log.getvalue()
assert f"[gateway] gobernanza: {redaccion[1]} (perfil redaccion; reservas: {', '.join(redaccion[2:])}; se salta " \
       f"{redaccion[0]} (fuera del plan))" in log.getvalue(), log.getvalue()
# Un LLM creado antes de saberlo (los 4 de la propuesta se crean a la vez) tampoco lo llama
llamados = []
original, gateway._completion_registrada.original = (gateway._completion_registrada.original,
                                                      lambda *a, **k: llamados.append(k["model"]) or respuesta_de(
                                                          k["model"], parrafo * 3))
original_a = gateway._acompletion_con_turno.original  # fallo 147: con reservas entra por acompletion
async def acompletion_vigilada(*a, **k):
    return gateway._completion_registrada.original(*a, **k)
gateway._acompletion_con_turno.original = acompletion_vigilada
try:
    with contextlib.redirect_stdout(io.StringIO()):
        litellm.completion(model=redaccion[0], **gateway.parametros(gateway.ModeloDeTarea(
            redaccion[0], "visualizacion", tuple(redaccion[1:]))), messages=[])
finally:
    gateway._completion_registrada.original = original
    gateway._acompletion_con_turno.original = original_a
assert llamados == [redaccion[1]], llamados
# Sin reservas, el primer intento va sin reintentos: un error de plan se queda en uno; otro error, en los de siempre
intentos = []


def falla(error):
    def completion(*a, **k):
        intentos.append(k.get("num_retries"))
        raise error
    return completion


for error, esperados in ((litellm.APIError(status_code=403, message=TIER, llm_provider="mistral", model="x"), [0]),
                         (litellm.APIError(status_code=500, message="Internal error", llm_provider="mistral",
                                           model="x"), [0, 1])):
    intentos.clear()
    original, gateway._completion_registrada.original = gateway._completion_registrada.original, falla(error)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            litellm.completion(model="mistral/otro", messages=[], num_retries=2, metadata={"aidm_tarea": "discovery"})
    except litellm.APIError:
        pass
    finally:
        gateway._completion_registrada.original = original
    assert intentos == esperados, (error, intentos)
assert "mistral/otro" in gateway._saltados
gateway._saltados.clear()
print("OK 12: un 403 de plan no se reintenta, el modelo se salta en las tareas siguientes y el log lo dice una vez")

# 13) Fallo 96: como mucho N peticiones por minuto móvil a cada modelo (5 en los Gemini gratis); la que llegaría al límite
#     espera su turno en vez de recibir el 429, también entre hilos. El 14 nov, la 6.ª fase del roadmap a la vez dio 429
import asyncio
import threading
import time

assert gateway._limite_por_minuto("gemini/gemini-3.6-flash") == 5 and gateway._limite_por_minuto(lite) == 5
assert gateway._limite_por_minuto("cloudflare/@cf/openai/gpt-oss-120b") == 0
assert "peticiones_por_minuto" not in gateway.parametros("gemini/gemini-3.6-flash")  # no va a LiteLLM
assert litellm.acompletion is gateway._acompletion_con_turno  # cada modelo de la lista de reservas pasa por aquí
gateway._reservas_por_minuto.clear()
esperas = [gateway._reservar_hueco("gemini/x", 5, ahora=100.0) for _ in range(7)]
assert esperas[:5] == [0.0] * 5 and esperas[5:] == [61.0, 61.0], esperas  # las dos últimas, al minuto (más el margen)
assert gateway._reservar_hueco("gemini/x", 5, ahora=130.0) == 31.0  # a los 30 s, la 8.ª va en el hueco del minuto
assert gateway._reservar_hueco("gemini/x", 5, ahora=200.0) == 0.0   # pasado el minuto, sin esperar
assert gateway._reservar_hueco("cloudflare/y", 0, ahora=100.0) == 0.0  # sin límite en el yaml, nunca espera

# Siete hilos a la vez, como las fases del roadmap, con una ventana de 1 s para que el test no tarde un minuto
gateway._reservas_por_minuto.clear()
ventana, margen = gateway.VENTANA, gateway.MARGEN
gateway.VENTANA, gateway.MARGEN = 1.0, 0.05
horas_de_llamada = []


async def acompletion_simulada(*args, **kwargs):
    horas_de_llamada.append(time.monotonic())
    return "respuesta"


original_a, gateway._acompletion_con_turno.original = gateway._acompletion_con_turno.original, acompletion_simulada
log = io.StringIO()
try:
    with contextlib.redirect_stdout(log):
        hilos = [threading.Thread(target=lambda: asyncio.run(gateway._acompletion_con_turno(
            model="gemini/gemini-3.6-flash", messages=[], metadata={"aidm_tarea": "roadmap_bi"}))) for _ in range(7)]
        for h in hilos:
            h.start()
        for h in hilos:
            h.join()
finally:
    gateway._acompletion_con_turno.original = original_a
    gateway.VENTANA, gateway.MARGEN = ventana, margen
horas_de_llamada.sort()
assert len(horas_de_llamada) == 7
for n in range(len(horas_de_llamada) - 5):  # en ningún segundo hay más de 5
    assert horas_de_llamada[n + 5] - horas_de_llamada[n] >= 1.0, horas_de_llamada
assert log.getvalue().count("[gateway] roadmap_bi · gemini/gemini-3.6-flash espera ") == 2, log.getvalue()
assert "s para no pasar de 5 peticiones por minuto" in log.getvalue()
# Las respuestas simuladas de los tests no esperan
gateway._reservas_por_minuto.clear()
assert all(gateway._esperar_turno({"model": "gemini/x", "mock_response": "ok"}) == 0 for _ in range(10))
print("OK 13: como mucho 5 peticiones por minuto a cada Gemini; las demás esperan su turno, también entre hilos")

# 14) Fallo 99: un Gemini con el cupo del día agotado se salta hasta las 00:00 PT, como uno fuera del plan, y no reserva
#     hueco en el limitador. Al empezar el informe, si le quedan menos de las que gasta una ejecución, el log avisa. El
#     16 nov, con gemini-3.6-flash agotado, las fases del roadmap esperaron hasta 90 s por un hueco suyo
gateway._saltados.clear()
gateway._avisados_agotados.clear()
gateway._reservas_por_minuto.clear()
gateway.CUPOS_PATH = Path(tempfile.mkdtemp()) / "cupos_gemini.json"
for _ in range(16):
    gateway._anotar_gemini(flash)
log = io.StringIO()
with contextlib.redirect_stdout(log):
    gateway.escribir_cupos("Al empezar el informe")
assert f"[gateway] Ojo: a {flash} le quedan 4 peticiones hoy y una ejecución gasta unas 15" in log.getvalue(), log.getvalue()
assert "Ojo: a gemini/gemini-3.5-flash-lite" not in log.getvalue()  # le quedan 20
gateway._anotar_gemini(flash, agotado=True)  # el 429 del cupo diario
log = io.StringIO()
with contextlib.redirect_stdout(log):
    bi = gateway.modelo("roadmap_bi")
    otra = gateway.modelo("roadmap_ml")
    espera = gateway._esperar_turno({"model": flash, "metadata": {"aidm_tarea": "roadmap_etl"}})
    nuevos = gateway._sin_saltados(gateway.parametros(gateway.ModeloDeTarea(flash, "roadmap_etl", tuple(tecnico[1:])),
                                                      model=flash))
assert bi == tecnico[1] and flash not in bi.reservas, (bi, bi.reservas)
assert f"se salta {flash} (sin cupo hoy)" in log.getvalue(), log.getvalue()
assert log.getvalue().count(f"{flash} ha agotado el cupo del día: se salta hasta las 00:00 PT") == 1, log.getvalue()
assert espera == 0 and flash not in gateway._reservas_por_minuto  # no reserva hueco
assert nuevos["model"] == tecnico[1] and all(f["model"] != flash for f in nuevos.get("fallbacks", []))
log = io.StringIO()
with contextlib.redirect_stdout(log):
    gateway.escribir_cupos()
assert f"Ojo: a {flash} le quedan 0 peticiones hoy" in log.getvalue()
gateway.CUPOS_PATH = Path(tempfile.mkdtemp()) / "cupos_gemini.json"  # el resto del test, con el cupo entero
print("OK 14: un Gemini sin cupo del día se salta hasta las 00:00 PT sin esperar turno, y el log avisa si queda poco")

# 15) Fallo 100: el 503 («high demand») y el 429 por minuto de Gemini no se reintentan en el mismo modelo, y el 503
#     aparta el modelo unos minutos. El 17 nov, cada 503 de 3.6 Flash se reintentó 2 veces y el cupo del día se acabó
#     sin una respuesta buena
SOBRECARGA = "503 UNAVAILABLE This model is currently experiencing high demand. Please try again later."
assert gateway.motivo_sin_reintento(flash, SOBRECARGA) == "503 (alta demanda)"
assert gateway.motivo_sin_reintento(flash, POR_MINUTO) == "429 por minuto"
assert gateway.motivo_sin_reintento(flash, DIARIO) == ""  # el del cupo diario lo trata el fallo 92
assert gateway.motivo_sin_reintento("mistral/otro", SOBRECARGA) == ""  # fuera de Gemini, los reintentos de siempre
assert gateway._minutos_apartado(flash, {"proveedores": {"gemini": {"apartar_minutos": 3}}}) == 3
assert gateway._minutos_apartado(flash, {"proveedores": {"gemini": {"apartar_minutos": 3}},
                                         "modelos": {flash: {"apartar_minutos": 1}}}) == 1
assert gateway._minutos_apartado(flash, {}) == gateway.APARTAR_MINUTOS
# En la lista de reservas, LiteLLM no reintenta: ni el 503 ni el 429 por minuto pasan por sus reintentos
gateway._apartados.clear()
decididos = []
original_reintentos = gateway._num_reintentos.original
gateway._num_reintentos.original = lambda **k: decididos.append(k["exception"]) or (2, k["kwargs"])
try:
    with contextlib.redirect_stdout(io.StringIO()):
        assert gateway._num_reintentos(kwargs={"model": lite}, exception=Exception(POR_MINUTO))[0] == 0
        assert gateway._num_reintentos(kwargs={"model": lite}, exception=Exception(SOBRECARGA))[0] == 0
        assert gateway._num_reintentos(kwargs={"model": "mistral/otro"}, exception=Exception(SOBRECARGA))[0] == 2
finally:
    gateway._num_reintentos.original = original_reintentos
assert len(decididos) == 1, decididos
# El 503 aparta el modelo: las tareas siguientes lo saltan, el log lo dice una vez, y a los minutos vuelve
gateway._apartados.clear()
log = io.StringIO()
with contextlib.redirect_stdout(log):
    assert gateway.sin_reintentar(flash, SOBRECARGA) and gateway.sin_reintentar(flash, SOBRECARGA)
    bi = gateway.modelo("roadmap_bi")
assert log.getvalue().count(f"[gateway] {flash} dio 503 (alta demanda): no se reintenta en el mismo modelo; se aparta") \
       == 1, log.getvalue()
assert bi == tecnico[1] and flash not in bi.reservas, (bi, bi.reservas)
assert f"se salta {flash} (apartado por 503)" in log.getvalue(), log.getvalue()
assert flash not in gateway._apartados_vigentes(time.monotonic() + gateway._minutos_apartado(flash) * 60 + 1)
gateway._apartados.clear()
with contextlib.redirect_stdout(io.StringIO()):  # el 429 por minuto no aparta
    assert gateway.sin_reintentar(lite, POR_MINUTO)
assert not gateway._apartados
# Sin reservas, el primer intento va sin reintentos: un 503 de Gemini se queda en uno; un 500, en los de siempre
gateway._reservas_por_minuto.clear()
for error, esperados in ((litellm.ServiceUnavailableError(message=SOBRECARGA, llm_provider="gemini", model=lite), [0]),
                         (litellm.APIError(status_code=500, message="Internal error", llm_provider="gemini", model=lite),
                          [0, 1])):
    intentos.clear()
    original, gateway._completion_registrada.original = gateway._completion_registrada.original, falla(error)
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            litellm.completion(model=lite, messages=[], num_retries=2, metadata={"aidm_tarea": "discovery"})
    except (litellm.APIError, litellm.ServiceUnavailableError):
        pass
    finally:
        gateway._completion_registrada.original = original
    assert intentos == esperados, (error, intentos)
gateway._apartados.clear()
gateway._reservas_por_minuto.clear()
print("OK 15: Gemini no reintenta el 503 ni el 429 por minuto en el mismo modelo, y el 503 lo aparta unos minutos")

# Fallo 112: un 429 de Mistral no se reintenta; otro error suyo, sí. Y el 503 de Gemini no se reintenta (fallo 100)
import gateway

llamadas = []


def original_que_falla(error):
    def original(*args, **kwargs):
        llamadas.append(kwargs.get("num_retries"))
        raise Exception(error)
    return original


for error, esperadas in [("litellm.RateLimitError: MistralException - 429 Too Many Requests", [0]),
                         ("litellm.InternalServerError: MistralException - 500", [0, 2])]:
    llamadas.clear()
    try:
        gateway._llamar(original_que_falla(error), (),
                        {"model": "mistral/ministral-14b-2512", "messages": [], "num_retries": 3})
    except Exception:
        pass
    assert llamadas == esperadas, (error, llamadas)
assert gateway._num_reintentos(kwargs={"model": "mistral/ministral-14b-2512"},
                               exception=Exception("429 Too Many Requests"))[0] == 0
assert gateway._num_reintentos(kwargs={"model": "gemini/gemini-3.6-flash"},
                               exception=Exception("503 UNAVAILABLE: high demand"))[0] == 0
assert gateway.motivo_sin_reintento("groq/openai/gpt-oss-20b", Exception("429 Too Many Requests")) == ""
# Fallo 100 (parte 3): los kwargs que devuelve llevan num_retries 0, para que LiteLLM no ponga «Retried: 2 times»
for error in ("503 UNAVAILABLE: high demand", "429 Too Many Requests"):
    modelo = "gemini/gemini-3.6-flash" if error.startswith("503") else "mistral/ministral-14b-2512"
    n, devueltos = gateway._num_reintentos(kwargs={"model": modelo, "num_retries": 2}, exception=Exception(error))
    assert n == 0 and devueltos["num_retries"] == 0 and devueltos["model"] == modelo, (error, devueltos)
print("OK 16: Mistral con 429 y Gemini con 503 pasan a la reserva sin reintentar; los demás errores siguen reintentándose")

# 17) Fallo 137: con reservas, cada llamada deja UNA línea (litellm 1.112 la registraba dos veces y el consumo y el cupo
# de Gemini contaban el doble; requirements.txt fija la versión)
log = io.StringIO()
with contextlib.redirect_stdout(log):
    gateway.completar(gateway.modelo("arquitectura"), [{"role": "user", "content": "hola"}], mock_response="ok")
lineas = [l for l in log.getvalue().splitlines() if l.startswith("[gateway] arquitectura · ")]
assert len(lineas) == 1 and "→ reserva" not in lineas[0], log.getvalue()
print("OK 17: una llamada con reservas deja una sola línea en el log, sin reserva inventada")

# 18) Fallo 13: lo que dice el cliente solo va al log con AIDM_LOG_CONTENIDO=1 (apagada por defecto)
SECRETO = "El cliente dice: Aguas de Prueba, 15 TB"
previa = os.environ.pop("AIDM_LOG_CONTENIDO", None)
try:
    for valor, debe_salir in [(None, False), ("", False), ("0", False), ("1", True), ("true", True)]:
        if valor is None:
            os.environ.pop("AIDM_LOG_CONTENIDO", None)
        else:
            os.environ["AIDM_LOG_CONTENIDO"] = valor
        log = io.StringIO()
        with contextlib.redirect_stdout(log):
            gateway.log_contenido("discovery", SECRETO)
        assert (SECRETO in log.getvalue()) == debe_salir, (valor, log.getvalue())
        assert gateway.contenido_activo() == debe_salir
        assert debe_salir or log.getvalue() == "", "sin la variable no se escribe nada"
finally:
    os.environ.pop("AIDM_LOG_CONTENIDO", None)
    if previa is not None:
        os.environ["AIDM_LOG_CONTENIDO"] = previa
print("OK 18: log_contenido no escribe nada sin AIDM_LOG_CONTENIDO y escribe el texto con =1")

print("\nTodo bien: el gateway de modelos funciona (en la parte que se puede comprobar sin el LLM real).")

# 19) Fallo 148: cuando un modelo falla y pasa a su reserva, el log dice el tipo y el código del error, no el texto del
#     proveedor (que puede repetir lo que dice el cliente); un error que no es de LiteLLM pasa entero; con
#     AIDM_LOG_CONTENIDO=1 no se toca nada; y el cupo diario del fallo 92 se sigue detectando con el filtro puesto
import litellm
import traceback


class Captura(logging.Handler):
    """Lo que escribiría el log: el mensaje y, si lo hay, su traceback (el filtro del logger actúa antes que esto)."""
    def __init__(self):
        super().__init__()
        self.textos = []

    def emit(self, record):
        self.textos.append(self.format(record))


TEXTO_DEL_PROVEEDOR = "Se ha rechazado: Aguas de Prueba, 15 TB de histórico"
captura = Captura()
litellm_log = logging.getLogger("LiteLLM")
litellm_log.addHandler(captura)
previa = os.environ.pop("AIDM_LOG_CONTENIDO", None)


def paso_a_reserva() -> str:
    """Groq falla con un 503 simulado: LiteLLM lo anota y prueba la reserva (que falla igual: es lo que hay)."""
    captura.textos.clear()
    error = litellm.ServiceUnavailableError(message=TEXTO_DEL_PROVEEDOR, model="openai/gpt-oss-20b", llm_provider="groq")
    try:
        gateway.completar("groq/openai/gpt-oss-20b", [{"role": "user", "content": "hola"}], mock_response=error,
                          num_retries=0, fallbacks=[{"model": "groq/openai/gpt-oss-120b"}])
    except Exception:
        pass
    return "\n".join(captura.textos)


try:
    salida = paso_a_reserva()
    assert "Fallback attempt failed for model groq/openai/gpt-oss-20b: ServiceUnavailableError 503" in salida, salida
    assert TEXTO_DEL_PROVEEDOR not in salida and "Traceback" not in salida, salida
    os.environ["AIDM_LOG_CONTENIDO"] = "1"
    salida = paso_a_reserva()
    assert TEXTO_DEL_PROVEEDOR in salida and "Traceback" in salida, "con la variable no se recorta nada"
    os.environ.pop("AIDM_LOG_CONTENIDO")
    # Un error nuestro dentro de la llamada (no de LiteLLM) sale entero, con su traceback
    captura.textos.clear()
    try:
        raise ValueError("fallo propio en el turno")
    except ValueError as nuestro:
        litellm_log.error("Fallback attempt failed for model %s: %s", "groq/openai/gpt-oss-20b", nuestro,
                          exc_info=(type(nuestro), nuestro, nuestro.__traceback__))
    assert "fallo propio en el turno" in captura.textos[0] and "Traceback" in captura.textos[0], captura.textos
    # La línea de la llamada que falla del todo (_registrar) también lleva solo el motivo
    assert gateway.motivo_de_error(litellm.RateLimitError(message=TEXTO_DEL_PROVEEDOR, model="m", llm_provider="groq")) \
        == "RateLimitError 429"
    assert TEXTO_DEL_PROVEEDOR not in gateway.motivo_de_error(Exception(TEXTO_DEL_PROVEEDOR))
finally:
    litellm_log.removeHandler(captura)
    os.environ.pop("AIDM_LOG_CONTENIDO", None)
    if previa is not None:
        os.environ["AIDM_LOG_CONTENIDO"] = previa
# El cupo diario del 92 sigue funcionando con el filtro (el caso 11 ya lo recorre; aquí, con el error de LiteLLM)
assert any(isinstance(f, gateway._FiltroDeLiteLLM) for f in litellm_log.filters)
print("OK 19: el paso a reserva dice tipo y código sin el texto del proveedor; con AIDM_LOG_CONTENIDO=1 sale entero y un error propio no se recorta")

# 20) Fallo 147: las llamadas con reservas van por un solo event loop (el del gateway). La cola del LoggingWorker de LiteLLM
#     no crece, el contexto de quien llama llega a la corrutina, varios hilos a la vez vuelven cada uno con lo suyo, la
#     espera tiene límite y llamar a la versión síncrona desde el propio loop da un error claro
import contextvars
import threading
import time as _time
from litellm.litellm_core_utils.logging_worker import GLOBAL_LOGGING_WORKER

avisos_worker = []


class CapturaWorker(logging.Handler):
    def emit(self, record):
        if "event loop changed" in record.getMessage():
            avisos_worker.append(record.getMessage())


captura_worker = CapturaWorker()
logging.getLogger("LiteLLM").addHandler(captura_worker)
modelo_con_reservas = gateway.modelo("arquitectura")
mensajes = [{"role": "user", "content": "hola"}]
for _ in range(30):
    gateway.completar(modelo_con_reservas, mensajes, mock_response="ok")
for _ in range(50):  # el worker procesa lo encolado en el loop del gateway: se espera a que vacíe
    if GLOBAL_LOGGING_WORKER._queue is None or GLOBAL_LOGGING_WORKER._queue.qsize() == 0:
        break
    _time.sleep(0.1)
cola = 0 if GLOBAL_LOGGING_WORKER._queue is None else GLOBAL_LOGGING_WORKER._queue.qsize()
assert cola == 0, f"la cola del LoggingWorker no vacía: {cola} tras 30 llamadas"
assert not avisos_worker, avisos_worker
logging.getLogger("LiteLLM").removeHandler(captura_worker)

# Una ContextVar puesta antes de llamar se lee dentro de la llamada (la sesión de la base de datos irá en una)
SESION = contextvars.ContextVar("sesion_de_prueba", default="sin sesión")
vistos = []
real = gateway._acompletion_con_turno.original


async def espia(*a, **k):
    vistos.append(SESION.get())
    return await real(*a, **k)


gateway._acompletion_con_turno.original = espia
try:
    SESION.set("sesión de Ana")
    gateway.completar(modelo_con_reservas, mensajes, mock_response="ok")
finally:
    gateway._acompletion_con_turno.original = real
assert vistos and set(vistos) == {"sesión de Ana"}, vistos

# Varias llamadas a la vez desde hilos distintos (como con dos informes): cada una vuelve con su respuesta y su contexto
resultados, errores = {}, []


def llamada(i):
    try:
        SESION.set(f"sesión {i}")
        r = gateway.completar(modelo_con_reservas, mensajes, mock_response=f"respuesta {i}")
        resultados[i] = (r.choices[0].message.content, SESION.get())
    except Exception as exc:
        errores.append(exc)


hilos = [threading.Thread(target=llamada, args=(i,)) for i in range(6)]
[h.start() for h in hilos]
[h.join(60) for h in hilos]
assert not errores, errores
assert resultados == {i: (f"respuesta {i}", f"sesión {i}") for i in range(6)}, resultados

# Desde el propio hilo del loop no se puede esperar: error claro, no un bloqueo
async def desde_dentro():
    return gateway.en_el_loop(asyncio.sleep, 0)


try:
    gateway.en_el_loop(desde_dentro)
    raise AssertionError("debía fallar")
except RuntimeError as exc:
    assert "propio event loop" in str(exc), exc

# La espera tiene límite y la tarea se cancela
cancelada = threading.Event()


async def lenta():
    try:
        await asyncio.sleep(30)
    except asyncio.CancelledError:
        cancelada.set()
        raise


limite = gateway.ESPERA_MAXIMA_LLAMADA
gateway.ESPERA_MAXIMA_LLAMADA = 0.3
try:
    inicio = _time.monotonic()
    try:
        gateway.en_el_loop(lenta)
        raise AssertionError("debía agotar la espera")
    except TimeoutError as exc:
        assert "se cancela" in str(exc), exc
    assert _time.monotonic() - inicio < 5
finally:
    gateway.ESPERA_MAXIMA_LLAMADA = limite
assert cancelada.wait(5), "la tarea no se canceló"
print("OK 20: las llamadas con reservas van por un solo loop: cola a 0 tras 30, el contexto llega, 6 hilos a la vez, límite de espera y error claro desde el loop")
