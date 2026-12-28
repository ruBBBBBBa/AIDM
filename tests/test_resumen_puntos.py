import json

from agents import resumen_secciones as rs


def _soup(textos):
    return rs.parse_html("".join(
        f'<div id="{div_id}">{textos[clave]}</div>'
        for clave, _, div_id, _ in rs.SECCIONES
        if clave in textos
    ))


def test_recuperar_puntos_clave(monkeypatch):
    textos = {
        "plataforma": "La solución centraliza los datos.",
        "arquitectura": "La arquitectura facilita el crecimiento.",
        "gobernanza": "Se mejora la seguridad de la información.",
        "datos_ia": "Se mejora la previsión de demanda.",
        "visualizacion": "Se automatizan los informes.",
    }

    propuesta = {
        clave: {"para_todos": texto}
        for clave, texto in textos.items()
    }

    llamadas = []

    def simular_llamada(*args):
        llamadas.append(args)
        return json.dumps({
            "puntos_clave": [
                {
                    "texto": textos["plataforma"],
                    "seccion": "plataforma",
                },
                {
                    "texto": "Se utilizará Azure Databricks.",
                    "seccion": "arquitectura",
                },
            ],
            "fases": {},
            "crisp": {},
        })

    monkeypatch.setattr(rs, "_llamar", simular_llamada)

    resultado = rs._resumir_proyecto(
        _soup(textos),
        propuesta,
        {},
        {},
        [{"servicio": "Azure Databricks", "capa": "Procesamiento"}],
    )

    assert len(resultado["puntos"]) == 4
    assert resultado["puntos"][0] == (
        textos["plataforma"], "plataforma"
    )
    assert all(
        "Databricks" not in texto
        for texto, _ in resultado["puntos"]
    )
    assert len({s for _, s in resultado["puntos"]}) == 4
    assert len(llamadas) == 1


def test_respaldo_respeta_validaciones(monkeypatch):
    textos = {
        "plataforma": "Se centralizan los datos.",
        "arquitectura": "Se centralizan los datos.",
        "gobernanza": "Se utilizará Azure Databricks.",
        "datos_ia": "Se reduce el error un 25 %.",
    }

    propuesta = {
        clave: {"para_todos": texto}
        for clave, texto in textos.items()
    }

    caso = {
        "kpis_de_exito": {
            "value": "Se reduce el error un 25 %."
        }
    }

    monkeypatch.setattr(
        rs,
        "_llamar",
        lambda *args: json.dumps({
            "puntos_clave": [
                {
                    "texto": textos["plataforma"],
                    "seccion": "plataforma",
                }
            ],
            "fases": {},
            "crisp": {},
        }),
    )

    resultado = rs._resumir_proyecto(
        _soup(textos),
        propuesta,
        {},
        caso,
        [{"servicio": "Azure Databricks", "capa": "Procesamiento"}],
    )

    assert resultado["puntos"] == [
        ("Se centralizan los datos.", "plataforma")
    ]
    assert "25 %" in resultado["kpis_cliente"]