import importlib.util
from pathlib import Path

import pytest


RUTA = Path(__file__).with_name("ejecutar_pruebas.py")
spec = importlib.util.spec_from_file_location("ejecutor_aidm", RUTA)
ejecutor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ejecutor)


@pytest.mark.parametrize(
    "script,codigo,esperado",
    [
        (True, 'assert __name__ == "__main__"', "OK_SCRIPT"),
        (True, "assert False", "ERROR"),
        (True, "raise SystemExit(5)", "ERROR"),
        (False, "def test_ok():\n    assert True", "OK"),
        (False, "def test_error():\n    assert False", "ERROR"),
        (False, "valor = 1", "SIN_TESTS"),
    ],
)
def test_ejecutor(tmp_path, monkeypatch, script, codigo, esperado):
    archivo = tmp_path / "test_simulado.py"
    archivo.write_text(codigo, encoding="utf-8")

    monkeypatch.setattr(
        ejecutor,
        "TESTS_SCRIPTS",
        {archivo.name} if script else set(),
    )

    entorno = ejecutor.preparar_entorno("local")
    salida, segundos = ejecutor.ejecutar_test(archivo, entorno)

    assert ejecutor.clasificar_resultado(salida, archivo) == esperado
    assert segundos >= 0
