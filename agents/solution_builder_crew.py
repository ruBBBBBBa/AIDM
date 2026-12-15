import logging
import os

from dotenv import load_dotenv
from pydantic import BaseModel

import progreso
from agents import inventario
from agents.estimation_crew import run_estimation_crew
from agents.proposal_crew import run_proposal_crew
import re

from utils import INFORME_GENERADO, html_del_informe, md_to_html, nota_servicios, parse_html, revisar_servicios, sin_importes, guardar_html_del_informe

load_dotenv(".env")

SOLUTION_REPORT_PATH = INFORME_GENERADO  # fallo 116: el informe de la ejecución, no la plantilla
logger = logging.getLogger("aidm")
_SECTION_IDS = {
    "architecture":    "content-architecture",
    "governance":      "content-governance",
    "data_ai":         "content-data-ai",
    "bi":              "content-bi",
    "cost_estimation": "content-cost-estimation",
    "team_profiles":   "content-team-profiles",
}


class SolutionResult(BaseModel):
    architecture: str
    governance: str
    data_ai_strategy: str
    bi_visualization: str
    cost_estimation: str
    team_profiles: str
    inventario: list[dict] = []  # fallo 88: lo lee el roadmap
    cifras_costes: dict = {}  # fallo 132: las del «Resumen ejecutivo» de costes, para la pestaña Resumen


def _inject_into_html(
    architecture_output: str,
    governance_output: str,
    data_ai_output: str,
    bi_visualization_output: str,
    cost_estimation_output: str,
    team_profiles_output: str,
) -> None:
    """
    Lee el informe en curso (fallo 116: si aún no hay, la plantilla) y reemplaza el contenido de cada
    <div id="..."> con el output renderizado del agente correspondiente.
    """
    html = html_del_informe(SOLUTION_REPORT_PATH)
    soup = parse_html(html)

    replacements = {
        _SECTION_IDS["architecture"]:    md_to_html(architecture_output),
        _SECTION_IDS["governance"]:      md_to_html(governance_output),
        _SECTION_IDS["data_ai"]:         md_to_html(data_ai_output),
        _SECTION_IDS["bi"]:              md_to_html(bi_visualization_output),
        _SECTION_IDS["cost_estimation"]: cost_estimation_output,
        _SECTION_IDS["team_profiles"]:   md_to_html(team_profiles_output),
    }

    for div_id, new_html in replacements.items():
        target = soup.find("div", id=div_id)
        if target is None:
            continue
        target.clear()
        fragment = parse_html(new_html)
        # lxml wraps content in <html><body> — grab only the body children
        body = fragment.find("body") or fragment
        for child in list(body.children):
            target.append(child.__copy__())

    guardar_html_del_informe(SOLUTION_REPORT_PATH, str(soup))


def propose_solution(
    structure_proposal: str,
    problem_case: dict,
    chat_history: list[dict[str, str]] | None,
) -> dict:

    # Refuerzo del 44: la estructura llega como contexto a los agentes de la propuesta; sin sus importes, no los copian
    structure_proposal = sin_importes(structure_proposal, problem_case, "estructura")

    try:
        # Gateway de modelos: cada agente pide su modelo (data_structures/modelos.yaml); aquí ya no se elige
        proposal = run_proposal_crew(structure_proposal, problem_case, chat_history)
        progreso.avanzar("Propuesta: arquitectura, gobernanza, estrategia y visualización")  # fallo 94
        # Fallo 88: el inventario de servicios del final de la arquitectura; en el informe va como tabla
        arquitectura, filas = inventario.leer(proposal.architecture)
        inventario.comprobar(filas, problem_case)
        filas, nota_puerta = inventario.con_puerta_de_enlace(filas, problem_case, arquitectura)  # fallo 90
        filas, nota_runtime = inventario.con_integration_runtime(filas, problem_case)  # fallo 105
        if filas:
            nota = (inventario.nota_sin_decidir(inventario.sin_decidir(arquitectura, filas))  # fallo 89
                    + nota_puerta + nota_runtime)
            proposal = proposal.model_copy(update={
                "architecture": f"{nota}{arquitectura}\n\n{inventario.tabla(filas)}"})
        # Fallo 46: la tarea de costes solo necesita los componentes y sus volúmenes, que están en la arquitectura
        estimation = run_estimation_crew(proposal.as_combined_context(), problem_case=problem_case,
                                         componentes=proposal.architecture, inventario=filas)
    except RuntimeError as e:
        # Fallo 117: el informe se queda sin propuesta; que el log diga por qué
        logger.error("[propuesta] La propuesta no se ha podido generar: %s", str(e) or type(e).__name__)
        return str(e)

    # Fallo 44: los importes salen solo en la sección de costes, donde se suman en Python
    proposal = proposal.model_copy(update={
        campo: sin_importes(getattr(proposal, campo), problem_case, campo)
        for campo in ("architecture", "governance", "data_ai_strategy", "bi_visualization")
    })
    for campo in ("governance", "data_ai_strategy", "bi_visualization"):  # fallo 125: solo en el log
        inventario.fases_que_no_cuadran(getattr(proposal, campo), filas, campo)
    # Fallo 83: si una sección nombra un servicio que no está en la región o está retirado, lo dice el log y la sección
    # lleva una nota visible al principio. La columna «Alternativa descartada» del inventario no cuenta: nombra justo lo
    # que no se usa (el 20 nov marcaba seis servicios que el texto no proponía)
    tabla_inv = inventario.tabla(filas) if filas else ""
    tabla_sin_alternativas = inventario.tabla([{**f, "alternativa": ""} for f in filas]) if filas else ""

    def _revisable(campo: str, texto: str) -> str:
        return texto.replace(tabla_inv, tabla_sin_alternativas) if campo == "architecture" and tabla_inv else texto

    proposal = proposal.model_copy(update={
        campo: nota_servicios(revisar_servicios(_revisable(campo, getattr(proposal, campo)), problem_case, campo))
        + getattr(proposal, campo)
        for campo in ("architecture", "governance", "data_ai_strategy", "bi_visualization")
    })
    hallados = revisar_servicios(re.sub(r"<[^>]+>", " ", estimation.cost_estimation or ""), problem_case, "costes")
    if hallados:
        estimation = estimation.model_copy(update={
            "cost_estimation": md_to_html(nota_servicios(hallados)) + estimation.cost_estimation})

    _inject_into_html(
        proposal.architecture,
        proposal.governance,
        proposal.data_ai_strategy,
        proposal.bi_visualization,
        estimation.cost_estimation,
        estimation.team_profiles,
    )

    return SolutionResult(
        **proposal.model_dump(),
        **estimation.model_dump(),
        inventario=filas,  # fallo 88
    ).model_dump()
