import json
import os

from crewai import Agent, Crew, Process, Task
from dotenv import load_dotenv
import gateway
from agents.roadmap_builder import FASES_TITULO, INSTRUCCION_FASES

from utils import IDIOMA_DEL_CLIENTE, load_agents_config, _recent_chat_transcript, build_llm, contexto_cliente

load_dotenv(".env")
os.environ["OTEL_SDK_DISABLED"] = "true"
os.environ["CREWAI_TELEMETRY_OPT_OUT"] = "true"

def build_structure_proposal(problem_case, chat_history: list[dict[str, str]] | None):
    transcript = _recent_chat_transcript(chat_history)
    
    model_name = gateway.modelo("estructura")
    if not model_name:
        return "No hay modelo para la estructura: revisa data_structures/modelos.yaml y BIG_MODEL en el .env."

    agents_config = load_agents_config()

    agent_data = agents_config.get("structure_proposal_agent", {})

    structure_proposal_agent = Agent(
        role = agent_data.get("role"),
        goal = agent_data.get("goal"),
        backstory = agent_data.get("backstory"),
        llm = build_llm(model_name),
        verbose=False,
        allow_delegation=False,
    )

    structure_proposal_task = Task(
        description=(
            "A partir de los datos del cliente, analiza el caso, detecta restricciones y objetivos, y propon una arquitectura coherente. "
            "Recomienda plataformas/servicios, justifica cada decisión y explicita supuestos cuando falten datos. "
            "Tambien dispones de el historial de el chat para que tengas contexto\n"
            f"{contexto_cliente(problem_case)}\n"
            f"Historial reciente:\n{transcript}\n"
            "La respuesta tiene que ser una estructura fija como 1- Texto con introducción inicial a la propuesta \n 2- Propuesta de Servicios y paltaformas \n 3- Propuesta de arquitectura\n"
            "Procura redactar la respuesta de una forma legible y bien redactada, sin dibujar ningún diagrama, usando tabulados y de mas cuando sea propio para dar una respuesta facil de leer.\n"
            f"{IDIOMA_DEL_CLIENTE}\n"  # fallo 19
            f"{INSTRUCCION_FASES}"  # fallo 131: qué fases del roadmap pide el objetivo
        ),
        expected_output="Una propuesta de estructura de solución clara y justificada, proporcionada al tamaño del cliente, siguiendo el formato indicado, "
                        f"y al final el bloque {FASES_TITULO}.",
        agent=structure_proposal_agent
    )

    crew = Crew(
        agents=[structure_proposal_agent],
        tasks=[structure_proposal_task],
        process=Process.sequential,
        cache=False,
    )
    
    result = crew.kickoff()

    propuesta = getattr(result, "raw", str(result))
    print(f"[estructura] Propuesta generada: {len(propuesta)} caracteres")  # fallo 13: el texto, solo con AIDM_LOG_CONTENIDO=1
    gateway.log_contenido("estructura", propuesta)
    return propuesta