"""Comprueba el arreglo del fallo 51: justificación en markdown, precios de céntimos y el umbral de «revisar unidad».

En la ejecución sin discovery del 28 de octubre (Iberdrola, ministral-14b-2512):
- La justificación salía con los «**» y los guiones a la vista (C12), y con la sangría del JSON.
- Azure Monitor salía a «0, €/log»: un precio de 0,00001 € se escribía mal.
- Event Hubs salía a 45.000 €/mes (0,0001 €/mensaje × 450 millones; el precio de Azure es por millón), el 7,5 % del
  presupuesto cada mes, y no se marcaba «revisar unidad» porque el umbral era el 10 %.

No llama a ningún LLM.

Uso (desde la carpeta del proyecto, con el venv activado):
    python tests/test_costes_justificacion.py
"""
import os
import sys
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent  # la carpeta del proyecto (este archivo está en tests/)
sys.path.insert(0, str(RAIZ))  # para importar utils, agents, graph… desde aquí
os.chdir(RAIZ)                 # para que las rutas relativas (data_structures/…) apunten al proyecto

from agents.estimation_crew import CostEstimationReport, _cifra, _format_cost_report


def componente(nombre, precio, unidades, unidad):
    return {"componente": nombre, "categoria": "infraestructura", "precio_unitario_eur": precio, "unidades": unidades,
            "unidad": unidad, "periodicidad": "mensual", "referencia": "Precio público de Azure"}


# La justificación del 28 oct, con la sangría con la que llegó dentro del JSON
JUSTIFICACION = """
      **Estimación de costes para el piloto (6 meses) en Azure**:
      - **Infraestructura principal**: Event Hubs, IoT Hub, ADLS, Databricks Serverless y Azure ML.
      - **Procesamiento y ETL**: ADF con 3 pipelines mensuales.

      **Variaciones clave**:
      - **Volumen de datos**: si el piloto supera los 20 GB/día, el almacenamiento cambia."""

INFORME = CostEstimationReport(
    componentes=[componente("Azure Event Hubs (15M mensajes/día en piloto)", 0.0001, 450_000_000, "mensaje"),
                 componente("Azure Databricks Serverless (procesamiento streaming + batch)", 0.0001, 150_000_000, "ejecución"),
                 componente("Azure Monitor (logs y alertas)", 0.00001, 100_000_000, "log")],
    resumen_ejecutivo={"meses_proyecto": 6, "presupuesto_cliente_max_eur": 600_000, "justificacion": JUSTIFICACION},
    supuestos=["Se asume un piloto de 50.000 dispositivos."],
)
html = _format_cost_report(INFORME)

# 1) La justificación se ve con formato: negritas y lista, sin «**» ni sangría de código
assert "**" not in html, "siguen los ** a la vista"
assert "<strong>Estimación de costes para el piloto (6 meses) en Azure</strong>" in html
assert "<li><strong>Infraestructura principal</strong>" in html and "<pre>" not in html
print("OK 1: la justificación sale con negritas y lista, sin los «**» ni la sangría")

# 2) Los precios de céntimos se escriben enteros
assert [_cifra(v) for v in (0.00001, 0.000016, 0.025, 32.5, 1250)] == ["0,00001", "0,000016", "0,025", "32,50", "1.250"]
assert "0,00001 €/log" in html and "0, €" not in html
print("OK 2: 0,00001 € se escribe «0,00001», no «0,»")

# 3) Event Hubs (45.000 €/mes, un 7,5 % de 600.000 € al mes) se marca; Databricks (15.000 €/mes, 2,5 %) no
assert "Ojo: revisa la unidad de Azure Event Hubs (15M mensajes/día en piloto) (45.000 €/mes): cuesta al mes más de un 5 %" in html
assert html.count("(revisar unidad)") == 1
print("OK 3: Event Hubs a 45.000 €/mes sale «revisar unidad» con 600.000 € de presupuesto; Databricks, no")

# 4) Fallo 138: GB o TB que pasan de 20 veces el volumen mensual del caso (1,2–1,5 TB) se avisan con las dos cifras;
#    la unidad puede llevar el GB o el TB en cualquier parte, y GB-segundo, una carga única y lo que cabe no se avisan
CASO = {"volumen_de_datos": {"description": "", "value": "1,2 TB a 1,5 TB mensuales, sobre todo de sensores IoT"}}
volumen = CostEstimationReport(
    componentes=[componente("Pub/Sub", 0.04, 450_000, "GB"),
                 componente("BigQuery", 6.25, 1_400, "TB analizado"),
                 componente("Dataplex", 0.001, 1_400_000, "GB gestionados en catalogación"),
                 componente("Cloud Storage", 0.02, 1_500, "GB"),                      # el volumen del caso: no se avisa
                 componente("Cloud Functions", 0.0000025, 90_000_000, "GB-segundo"),   # no es un volumen de datos
                 {**componente("Carga inicial", 0.01, 50_000, "GB"), "periodicidad": "unico"},
                 {**componente("Log Analytics", 0, 450_000, "GB"), "tarifa": "azure-log-analytics-ingesta"}],  # de la tabla
    resumen_ejecutivo={"meses_proyecto": 6, "presupuesto_cliente_max_eur": 9_000_000_000, "justificacion": ""},
    supuestos=[],
)
html = _format_cost_report(volumen, problem_case=CASO)
assert "Pub/Sub (450.000 GB al mes frente a los 1.500 GB que dijo el cliente)" in html, html
assert "BigQuery (1.400 TB al mes frente a los 1,50 TB que dijo el cliente)" in html
assert "Dataplex (1.400.000 GB al mes frente a los 1.500 GB que dijo el cliente)" in html
assert "Log Analytics (450.000 GB al mes frente a los 1.500 GB que dijo el cliente)" in html  # con fila de la tabla también
assert "pasa de 20 veces el volumen mensual del caso" in html
assert "Cloud Storage (1.500" not in html and "Cloud Functions (" not in html and "Carga inicial (" not in html
assert "frente a los" not in _format_cost_report(volumen, problem_case={}), "sin volumen en el caso no hay con qué comparar"
print("OK 4: 450.000 GB, 1.400 TB y 1.400.000 GB con 1,2–1,5 TB al mes salen con las dos cifras; GB-segundo, una carga única y lo que cabe, no")

print("\nTodo bien: el fallo 51 está arreglado.")