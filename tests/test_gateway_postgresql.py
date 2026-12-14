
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


def test_gateway_dos_sesiones_simultaneas():
    import concurrent.futures

    import almacen
    import gateway
    import sesion

    if not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    sesion_a = almacen.crear_sesion()
    sesion_b = almacen.crear_sesion()

    def ejecutar(sesion_id):
        token = sesion.SESION.set(sesion_id)
        try:
            gateway.completar(
                gateway.modelo("arquitectura"),
                [{"role": "user", "content": "Prueba de concurrencia"}],
                mock_response="ok",
            )
        finally:
            sesion.SESION.reset(token)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futuros = [
            pool.submit(ejecutar, sesion_a),
            pool.submit(ejecutar, sesion_b),
        ]
        for futuro in futuros:
            futuro.result()

    with almacen._conexion() as con:
        resultados = con.execute(
            """
            SELECT sesion_id, COUNT(*)
            FROM llamadas
            WHERE sesion_id IN (%s, %s)
            GROUP BY sesion_id
            """,
            (sesion_a, sesion_b),
        ).fetchall()

    conteos = {str(sid): cantidad for sid, cantidad in resultados}

    assert sesion_a != sesion_b
    assert conteos.get(sesion_a) == 1
    assert conteos.get(sesion_b) == 1
