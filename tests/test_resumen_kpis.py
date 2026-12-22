import json

import pytest

import agents.resumen_secciones as rs


KPIS = (
    "Reducir el error de prevision de demanda un 25 %, "
    "disminuir los costes de inventario un 15 % "
    "y reducir los informes manuales un 50 %"
)

CASO = {
    "kpis_de_exito": {
        "value": KPIS,
        "description": "Objetivos de exito",
    }
}


def test_kpis_porcentuales():
    assert rs._kpis_porcentuales_del_caso(CASO) == KPIS
    assert rs._kpis_porcentuales_del_caso(None) == ""

    mixto = {
        "kpis_de_exito": {
            "value": "Reducir un 25 % y ahorrar 1000 euros"
        }
    }

    assert rs._kpis_porcentuales_del_caso(mixto) == ""


def test_resumen_no_confunde_kpis(monkeypatch):
    respuesta = {
        "resumen_general": (
            "Se propone una plataforma de datos. "
            "Reducir el error de demanda un 15 %."
        ),
        "puntos_clave": [
            {
                "texto": "Reducir el error de demanda un 15 %.",
                "seccion": None,
            },
            {
                "texto": "Automatizar los informes manuales.",
                "seccion": None,
            },
        ],
    }

    monkeypatch.setattr(
        rs, "_llamar",
        lambda *args: json.dumps(respuesta),
    )

    proyecto = rs._resumir_proyecto(
        rs.parse_html("<html><body></body></html>"),
        {}, {}, CASO, [],
    )

    assert proyecto["kpis_cliente"] == KPIS
    assert proyecto["general"] == "Se propone una plataforma de datos."
    assert proyecto["puntos"] == [
        ("Automatizar los informes manuales.", None)
    ]


@pytest.mark.parametrize("fallo", ["excepcion", "json_vacio"])
def test_kpis_con_fallo_del_modelo(monkeypatch, fallo):
    def llamar(*args):
        if fallo == "excepcion":
            raise RuntimeError("Fallo simulado")
        return "{}"

    monkeypatch.setattr(rs, "_llamar", llamar)

    proyecto = rs._resumir_proyecto(
        rs.parse_html("<html><body></body></html>"),
        {}, {}, CASO, [],
    )

    assert proyecto == {"kpis_cliente": KPIS}


def test_kpis_en_resumen_html():
    soup = rs.parse_html(
        '<html><body><div id="tab-resumen">'
        '<p id="resumen-general"></p>'
        '</div></body></html>'
    )

    proyecto = {
        "general": "Se propone una plataforma de datos.",
        "kpis_cliente": KPIS,
    }

    rs.montar_resumen(soup, {}, proyecto, {}, {})

    texto = soup.find(id="resumen-general").get_text(
        " ", strip=True
    )

    assert KPIS in texto
    assert "Se propone una plataforma de datos." in texto
