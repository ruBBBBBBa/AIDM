"""Comprueba el arreglo del fallo 37: perfiles de la tabla de tarifas y aviso de lo que no se suma.

En la prueba del 19 de octubre (Llama 4 Scout), el agente usó «Business Intelligence Developer»,
«Project Manager» e «IT Support Specialist», que no están en costes_perfil.csv, y el total solo
contaba 2 de los 5 perfiles sin avisar de ello.

No llama a ningún LLM: se sustituye Crew.kickoff por una versión simulada. Tampoco usa Infracost.

Uso (desde la carpeta del proyecto, con el venv activado):
    python tests/test_costes_perfiles.py
"""
import os
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent  # la carpeta del proyecto (este archivo está en tests/)
sys.path.insert(0, str(RAIZ))  # para importar utils, agents, graph… desde aquí
os.chdir(RAIZ)                 # para que las rutas relativas (data_structures/…) apunten al proyecto

from types import SimpleNamespace

from crewai import Crew

import agents.estimation_crew as ec
from agents.estimation_crew import (
    PERFILES_CON_TARIFA, CostEstimationReport, EquipoEstimado, PerfilEquipo,
    _calcular_equipo, _cargar_tarifas, _format_cost_report,
)


def informe() -> CostEstimationReport:
    """Un informe de costes con 20.000 € sin el equipo y los 90.000 € de presupuesto del 19 de octubre."""
    return CostEstimationReport(
        componentes=[{"componente": "Azure Synapse Analytics", "categoria": "infraestructura",
                      "precio_unitario_eur": 20_000, "unidades": 1, "unidad": "proyecto",
                      "periodicidad": "unico", "referencia": "Referencia de Azure"}],
        resumen_ejecutivo={
            "meses_proyecto": 4, "presupuesto_cliente_max_eur": 90_000,
            "justificacion": "Precios de referencia de Azure.",
        },
        supuestos=["Se asume acceso a los datos del TMS."],
    )


tarifas = _cargar_tarifas()

# 1) La lista cerrada sale del CSV y va en el esquema que ve el modelo
assert len(PERFILES_CON_TARIFA) == 14 and PERFILES_CON_TARIFA[1] == "Data Analyst/BI"
esquema = EquipoEstimado.model_json_schema()
assert esquema["$defs"]["PerfilEquipo"]["properties"]["perfil"]["enum"] == PERFILES_CON_TARIFA
assert "funciones_sin_tarifa" in esquema["properties"]
assert "funciones_sin_tarifa" not in esquema.get("required", []), "debe poder quedar vacía"
print("OK 1: el esquema del equipo solo ofrece los 14 perfiles de bd/costes_perfil.csv")

# 2) Un perfil de la tabla escrito de otra forma sí se suma
variantes = EquipoEstimado(
    perfiles=[
        PerfilEquipo(perfil="data analyst / BI", nivel="Middle", horas_mes=100),  # 100 × 28 = 2.800
        PerfilEquipo(perfil="  MLOps/AIOps  engineer ", nivel="Junior", horas_mes=10),  # 10 × 26 = 260
    ],
    meses_min=1, meses_max=1,
)
calculo = _calcular_equipo(variantes, tarifas)
assert calculo["mensual"] == 3_060 and calculo["no_sumados"] == []
print("OK 2: «data analyst / BI» y «MLOps/AIOps  engineer» encuentran su tarifa")

# 3) El caso del 19 de octubre: los 3 perfiles sin tarifa quedan apuntados
equipo_llama = EquipoEstimado(
    perfiles=[
        PerfilEquipo(perfil="Data Engineer", nivel="Senior", horas_mes=160),                    # 7.200
        PerfilEquipo(perfil="Data Scientist", nivel="Senior", horas_mes=160),                   # 8.800
        PerfilEquipo(perfil="Business Intelligence Developer", nivel="Middle", horas_mes=80),
        PerfilEquipo(perfil="Scrum Master", nivel="Middle", horas_mes=40),  # fallo 118: Project Manager ya tiene tarifa
        PerfilEquipo(perfil="IT Support Specialist", nivel="Junior", horas_mes=20),
    ],
    meses_min=4, meses_max=4,
)
calculo = _calcular_equipo(equipo_llama, tarifas)
assert calculo["mensual"] == 16_000 and calculo["total_min"] == 64_000
assert calculo["no_sumados"] == [
    "Business Intelligence Developer (Middle, 80 h/mes)",
    "Scrum Master (Middle, 40 h/mes)",
    "IT Support Specialist (Junior, 20 h/mes)",
]
assert "Sin presupuestar, porque no tienen tarifa en la tabla: Business Intelligence Developer" in calculo["texto"]
print("OK 3: equipo del 19 oct = 16.000 €/mes y los 3 perfiles sin tarifa quedan apuntados")

# 4) El aviso sale junto al total y al encaje, antes del motivo. Con 84.000 € y 90.000 € de presupuesto,
#    el encaje habría sido «Alto» aunque falten tres perfiles; desde el fallo 42 cuenta un mínimo por ellos
html = _format_cost_report(informe(), equipo=calculo)
aviso = "Ojo: el total no incluye las horas de Business Intelligence Developer (Middle, 80 h/mes); Scrum Master"
assert aviso in html, "falta el aviso de los perfiles que no se suman"
assert ">84.000 €</div>" in html and ">Bajo (provisional)<" in html
assert html.index("Encaje con el presupuesto") < html.index(aviso) < html.index("Contando al menos")
assert "El coste real será mayor" in html
print("OK 4: «Ojo: el total no incluye las horas de…» aparece debajo del encaje")

# 5) Una función sin perfil en la tabla también se avisa
con_funcion = EquipoEstimado(
    perfiles=[PerfilEquipo(perfil="Data Engineer", nivel="Middle", horas_mes=160)],
    meses_min=4, meses_max=4,
    funciones_sin_tarifa=["Soporte funcional del ERP"],
)
calculo = _calcular_equipo(con_funcion, tarifas)
assert calculo["no_sumados"] == ["Soporte funcional del ERP"]
assert "no incluye las horas de Soporte funcional del ERP" in _format_cost_report(informe(), equipo=calculo)
print("OK 5: las funciones sin perfil en la tabla también se avisan")

# 6) Si todo tiene tarifa, no hay aviso
calculo = _calcular_equipo(EquipoEstimado(perfiles=con_funcion.perfiles, meses_min=4, meses_max=4), tarifas)
assert "Ojo: el total no incluye las horas" not in _format_cost_report(informe(), equipo=calculo)
assert "Sin presupuestar" not in calculo["texto"]
print("OK 6: sin perfiles fuera de la tabla, no sale ningún aviso")

# 7) Los prompts: perfiles con los nombres de la tabla y funciones aparte
os.environ.pop("INFRACOST_API_KEY", None)
ec._resolve_infracost_binary = lambda: None
prompts: list[str] = []

def kickoff_simulado(self, *args, **kwargs):
    for task in self.tasks:
        prompts.append(task.description)
        if task.name == "costes":
            task.output = SimpleNamespace(pydantic=informe(), raw="")
        elif task.name == "equipo":
            task.output = SimpleNamespace(pydantic=equipo_llama, raw="")
        else:
            task.output = SimpleNamespace(pydantic=None, raw="## Perfiles\n\nData Engineer y Data Scientist.")
    return SimpleNamespace(raw="")

Crew.kickoff = kickoff_simulado
resultado = ec.run_estimation_crew("PROPUESTA SIMULADA", "groq/openai/gpt-oss-20b",
                                   problem_case={"restriccion_presupuestaria": {"description": "", "value": "90.000 €"}})
_, perfiles, equipo = prompts
assert ", ".join(PERFILES_CON_TARIFA) in perfiles, "la tarea de perfiles debe recibir los nombres de la tabla"
assert "no una lista que haya que cubrir" in perfiles and "no inventes un perfil" in perfiles
assert "Considera roles como" not in perfiles, "la lista no debe empujar a equipos grandes (fallo 24)"
assert "los mismos perfiles, sin añadir otros" in equipo and "funciones_sin_tarifa" in equipo
assert "Ojo: el total no incluye las horas de Business Intelligence Developer" in resultado.cost_estimation
assert "Sin presupuestar, porque no tienen tarifa" in resultado.team_profiles
print("OK 7: la tarea de perfiles usa el catálogo de la tabla y el informe completo avisa de lo que no se suma")

# 8) Fallo 141: un perfil o una función que no está en la tabla pasa al perfil con el que encajan sus palabras (columna
#    Cubre de bd/costes_perfil.csv), con la tarifa del perfil base, su etiqueta y una fila cada uno; si encajan varios, o
#    ninguno, se queda sin tarifa (y el aviso dice los candidatos)
INVENTADOS = EquipoEstimado(
    perfiles=[PerfilEquipo(perfil="Especialista en integración de sensores IoT (configuración de gateways, protocolos MQTT/HTTPS…)",
                           nivel="Senior", horas_mes=80),
              PerfilEquipo(perfil="Cloud Security Specialist", nivel="Middle", horas_mes=40),
              PerfilEquipo(perfil="Consultor de cumplimiento y seguridad", nivel="Middle", horas_mes=20)],
    meses_min=4, meses_max=4,
    funciones_sin_tarifa=[{"funcion": "Consultor de cumplimiento GDP: revisión de la normativa", "horas_mes": 30, "nivel": "senior"},
                          {"funcion": "Ingeniero de API para la pasarela del cliente", "horas_mes": 50},
                          {"funcion": "Soporte funcional del ERP", "horas_mes": 10},
                          {"funcion": "Experto en cumplimiento (equipo del cliente)", "horas_mes": 8}])
assert [(p.perfil, p._funcion) for p in INVENTADOS.perfiles] == [
    ("Data Engineer", "Especialista en integración de sensores IoT"),
    ("Data Security Specialist", "Cloud Security Specialist"),
    ("Consultor de cumplimiento y seguridad", ""),                 # encaja con dos perfiles: no se toca
    ("Data Governance Specialist", "Consultor de cumplimiento GDP"),   # la etiqueta, hasta el «:»
    ("Data Engineer", "Ingeniero de API para la pasarela del cliente")], INVENTADOS.perfiles
assert [p.nivel for p in INVENTADOS.perfiles] == ["Senior", "Middle", "Middle", "Senior", "Middle"], \
    "el perfil, con el nivel del modelo; la función, con el suyo («senior») o Middle si no dio ninguno"
assert [f.funcion for f in INVENTADOS.funciones_sin_tarifa] == ["Soporte funcional del ERP",
                                                                 "Experto en cumplimiento (equipo del cliente)"]
calculo = _calcular_equipo(INVENTADOS, tarifas)
assert "| Data Engineer (Especialista en integración de sensores IoT) | Senior | 80 | 45 €/h | 3.600 € |" in calculo["texto"], calculo["texto"]
assert "| Data Engineer (Ingeniero de API para la pasarela del cliente) | Middle | 50 | 30 €/h | 1.500 € |" in calculo["texto"]
assert "(configuración" not in calculo["texto"] and "| Data Governance Specialist (Consultor de cumplimiento GDP) | Senior | 30 | 55 €/h |" in calculo["texto"], \
    "la etiqueta se corta en el primer «(» o «:»: sin paréntesis anidados"
assert calculo["texto"].count("Data Engineer (") == 2, "dos funciones en el mismo perfil: dos filas, sin sumar horas"
assert "Consultor de cumplimiento y seguridad (Middle, 20 h/mes) (encaja con varios perfiles de la tabla: " \
       "Data Governance Specialist, Data Security Specialist)" in calculo["texto"], calculo["texto"]
assert calculo["horas_sin_tarifa"] == 20 + 10, "solo el de dos candidatos y el soporte del ERP quedan sin tarifa"
assert ec.perfiles_que_encajan("Experto funcional en Mecalux Easy WMS y pasarelas Webfleet") == []
assert ec.perfiles_que_encajan("Ingeniero de sensores") == ["Data Engineer"], "los plurales valen: sensor → sensores"
assert ec.perfiles_que_encajan("Analista de KPIs y APIs") == ["Data Engineer", "Data Analyst/BI"], "palabras cortas, con «s» final"
assert ec.perfiles_que_encajan("Ingeniero cloud") == ["Platform Engineer"] == ec.perfiles_que_encajan("FinOps y redes")
assert ec.perfiles_que_encajan("Arquitecto de datos") == ["Data Architect"] and ec.perfiles_que_encajan("Data quality") == ["Data Quality Analyst"]
assert ec.perfiles_que_encajan("Generative AI") == ["Gen-AI Specialist"] and ec.perfiles_que_encajan("Apiary") == []
assert ec.perfiles_que_encajan("Rapidez") == [] and ec.perfiles_que_encajan("Gestión de la API") == ["Data Engineer"]
assert "Data Engineer: integración" in perfiles and "usa el perfil más cercano" in perfiles
print("OK 8: integración de sensores → Data Engineer, GDP → Data Governance, «Cloud Security» → Data Security; con dos candidatos o ninguno, sin tarifa")

print("\nTodo bien: el fallo 37 está arreglado (en la parte que se puede comprobar sin el LLM real).")
