import threading
from concurrent.futures import ThreadPoolExecutor

import pytest
from langgraph.graph import StateGraph, START, END

import graph


def test_avisos_langgraph_simultaneos(monkeypatch):
    barrera = threading.Barrier(2)

    monkeypatch.setattr(graph.almacen, "URL", "")
    monkeypatch.setattr(graph, "load_problem_case", lambda: {})
    monkeypatch.setattr(
        graph.posicionamiento, "lanzar", lambda *args: None
    )
    monkeypatch.setattr(
        graph.gateway, "escribir_cupos", lambda *args: None
    )

    def elegir(caso):
        return {
            graph.PLATAFORMA_OBJETIVO: {
                "mensaje": caso["cliente"]
            }
        }

    monkeypatch.setattr(graph, "elegir_plataforma", elegir)

    def nodo(estado):
        barrera.wait(timeout=10)

        return graph.plataforma_node({
            **estado,
            "problem_case": {
                "cliente": estado["user_prompt"]
            },
        })

    builder = StateGraph(graph.AgentState)
    builder.add_node("plataforma", nodo)
    builder.add_edge(START, "plataforma")
    builder.add_edge("plataforma", END)

    monkeypatch.setattr(graph, "aidm_graph", builder.compile())

    def ejecutar(cliente):
        avisos = []
        graph.run_graph(cliente, avisar=avisos.append)

        assert graph._avisar.get() is None
        return avisos

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(ejecutar, "Cliente A")
        b = pool.submit(ejecutar, "Cliente B")

        assert a.result(timeout=20) == ["Cliente A"]
        assert b.result(timeout=20) == ["Cliente B"]


def test_avisar_se_restaura_tras_error(monkeypatch):
    def fallo():
        raise RuntimeError("Fallo simulado")

    monkeypatch.setattr(graph, "load_problem_case", fallo)

    with pytest.raises(RuntimeError, match="Fallo simulado"):
        graph.run_graph("Prueba", avisar=lambda mensaje: None)

    assert graph._avisar.get() is None
