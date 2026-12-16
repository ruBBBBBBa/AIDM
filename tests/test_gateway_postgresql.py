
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

@pytest.mark.parametrize(
    "modelo, coste_esperado",
    [
        (
            "gemini/gemini-3.6-flash",
            "0.2375135722",
        ),
        (
            "gemini/gemini-3.6-flash"
            " \u2192 reserva cloudflare/@cf/openai/gpt-oss-120b",
            "0.0407166124",
        ),
    ],
)
def test_gateway_coste_euros(modelo, coste_esperado):
    from decimal import Decimal

    import almacen
    import gateway
    import sesion

    if not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    sesion_id = almacen.crear_sesion()
    token_sesion = sesion.SESION.set(sesion_id)

    try:
        informe_id = almacen.empezar_informe(sesion_id)
        almacen.marcar_informe(sesion_id, "generando")

        token_informe = sesion.INFORME.set(str(informe_id))

        try:
            gateway._registrar(
                tarea="test_coste_euros",
                modelo_usado=modelo,
                mensajes=[],
                respuesta="ok",
                uso={
                    "prompt_tokens": 100000,
                    "completion_tokens": 50000,
                },
                segundos=1.5,
            )
        finally:
            sesion.INFORME.reset(token_informe)

        with almacen._conexion() as con:
            filas = con.execute(
                """
                SELECT coste_eur, informe_id,
                       tokens_entrada, tokens_salida,
                       segundos
                FROM llamadas
                WHERE sesion_id = %s
                """,
                (sesion_id,),
            ).fetchall()

        assert len(filas) == 1

        coste, iid, entrada, salida, segundos = filas[0]

        assert coste == Decimal(coste_esperado)
        assert str(iid) == str(informe_id)
        assert entrada == 100000
        assert salida == 50000
        assert float(segundos) == pytest.approx(1.5)

    finally:
        sesion.SESION.reset(token_sesion)

        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id = %s",
                (sesion_id,),
            )

@pytest.mark.parametrize(
    "detalles, cache_esperada, escritura_esperada",
    [
        ({"cached_tokens": 40000}, 40000, None),
        ({"cached_tokens": 0}, 0, None),
        ({}, None, None),
        (
            {
                "cached_tokens": 10000,
                "cache_write_tokens": 5000,
            },
            10000,
            5000,
        ),
        (
            {"cache_creation_tokens": 3000},
            None,
            3000,
        ),
        (
            {
                "cache_write_tokens": 5000,
                "cache_creation_tokens": 5000,
            },
            None,
            5000,
        ),
    ],
)
def test_gateway_tokens_cache(
    detalles,
    cache_esperada,
    escritura_esperada,
):
    import almacen
    import gateway
    import sesion

    if not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    sesion_id = almacen.crear_sesion()
    token_sesion = sesion.SESION.set(sesion_id)

    try:
        informe_id = almacen.empezar_informe(sesion_id)
        almacen.marcar_informe(sesion_id, "generando")

        token_informe = sesion.INFORME.set(str(informe_id))

        try:
            gateway._registrar(
                tarea="test_tokens_cache",
                modelo_usado="gemini/gemini-3.6-flash",
                mensajes=[],
                respuesta="ok",
                uso={
                    "prompt_tokens": 100000,
                    "completion_tokens": 20000,
                    "prompt_tokens_details": detalles,
                },
                segundos=1.5,
            )
        finally:
            sesion.INFORME.reset(token_informe)

        with almacen._conexion() as con:
            filas = con.execute(
                """
                SELECT tokens_entrada,
                       tokens_salida,
                       tokens_cache,
                       tokens_cache_escritura,
                       informe_id,
                       coste_eur
                FROM llamadas
                WHERE sesion_id = %s
                """,
                (sesion_id,),
            ).fetchall()

        assert len(filas) == 1

        entrada, salida, cache, escritura, iid, coste = filas[0]

        assert entrada == 100000
        assert salida == 20000
        assert entrada + salida == 120000
        assert cache == cache_esperada
        assert escritura == escritura_esperada
        assert str(iid) == str(informe_id)
        assert coste is not None

    finally:
        sesion.SESION.reset(token_sesion)

        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id = %s",
                (sesion_id,),
            )

def test_gateway_reintentos_aislamiento():
    from contextvars import copy_context
    from concurrent.futures import ThreadPoolExecutor

    import almacen
    import gateway
    import sesion

    if not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    def registrar(tarea):
        gateway._registrar(
            tarea=tarea,
            modelo_usado="gemini/gemini-3.6-flash",
            mensajes=[],
            respuesta="ok",
            uso={
                "prompt_tokens": 1000,
                "completion_tokens": 500,
            },
            segundos=1.5,
        )

    sesion_id = almacen.crear_sesion()
    token_sesion = sesion.SESION.set(sesion_id)

    try:
        # Primer intento: informe A.
        informe_a = almacen.empezar_informe(sesion_id)
        almacen.marcar_informe(sesion_id, "generando")

        token_a = sesion.INFORME.set(str(informe_a))

        try:
            registrar("llamada_informe_A")
            contexto_a = copy_context()
        finally:
            sesion.INFORME.reset(token_a)

        almacen.marcar_informe(sesion_id, "error")

        # Segundo intento: informe B.
        informe_b = almacen.empezar_informe(sesion_id)
        almacen.marcar_informe(sesion_id, "generando")

        assert str(informe_a) != str(informe_b)

        token_b = sesion.INFORME.set(str(informe_b))

        try:
            registrar("llamada_informe_B")

            # Escritura tardía del primer intento.
            with ThreadPoolExecutor(max_workers=1) as executor:
                futuro = executor.submit(
                    contexto_a.run,
                    registrar,
                    "llamada_tardia_A",
                )
                futuro.result(timeout=30)

            assert sesion.INFORME.get() == str(informe_b)

        finally:
            sesion.INFORME.reset(token_b)

        with almacen._conexion() as con:
            filas = con.execute(
                """
                SELECT tarea, informe_id
                FROM llamadas
                WHERE sesion_id = %s
                """,
                (sesion_id,),
            ).fetchall()

        assert len(filas) == 3

        llamadas = {
            tarea: str(iid)
            for tarea, iid in filas
        }

        assert llamadas == {
            "llamada_informe_A": str(informe_a),
            "llamada_tardia_A": str(informe_a),
            "llamada_informe_B": str(informe_b),
        }

    finally:
        sesion.SESION.reset(token_sesion)

        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id = %s",
                (sesion_id,),
            )