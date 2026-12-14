
import os
import uuid

import pytest


def test_gateway_registra_sesion_postgresql():
    if not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    import almacen
    import gateway
    import sesion

    sesion_id = almacen.crear_sesion()
    identificador = str(uuid.uuid4())

    token = sesion.SESION.set(sesion_id)

    try:
        modelo = gateway.modelo("arquitectura")

        gateway.completar(
            modelo,
            [{"role": "user", "content": "Prueba de persistencia"}],
            mock_response="ok",
        )
    finally:
        sesion.SESION.reset(token)

    with almacen._conexion() as con:
        fila = con.execute(
            """
            SELECT sesion_id, tarea, modelo
            FROM llamadas
            WHERE sesion_id = %s
            ORDER BY creada DESC, id DESC
            LIMIT 1
            """,
            (sesion_id,),
        ).fetchone()

    assert fila is not None, (
        f"No se ha registrado ninguna llamada para {sesion_id}"
    )
    assert str(fila[0]) == sesion_id
    assert fila[1]
    assert fila[2]
