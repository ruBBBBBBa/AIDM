
import os
import uuid

import pytest


@pytest.fixture(autouse=True)
def aislar_gateway(monkeypatch, tmp_path):
    """Aisla cuotas y evita llamadas reales durante las pruebas."""
    import gateway

    monkeypatch.setattr(
        gateway, "CUPOS_PATH", tmp_path / "cupos_gemini.json"
    )
    monkeypatch.setattr(
        gateway, "CUPOS_CLOUDFLARE_PATH",
        tmp_path / "cupo_cloudflare.json"
    )
    monkeypatch.setattr(gateway, "_dia_cloudflare_agotado", None)
    monkeypatch.setattr(gateway, "_saltados", {})
    monkeypatch.setattr(gateway, "_apartados", {})
    monkeypatch.setattr(gateway, "_avisados_agotados", set())

    original_sync = gateway._completion_registrada.original
    original_async = gateway._acompletion_con_turno.original

    def llamada_sync(*args, **kwargs):
        assert kwargs.get("mock_response") is not None, (
            "Llamada real a IA no permitida durante las pruebas"
        )
        return original_sync(*args, **kwargs)

    async def llamada_async(*args, **kwargs):
        assert kwargs.get("mock_response") is not None, (
            "Llamada real a IA no permitida durante las pruebas"
        )
        return await original_async(*args, **kwargs)

    monkeypatch.setattr(
        gateway._completion_registrada, "original", llamada_sync
    )
    monkeypatch.setattr(
        gateway._acompletion_con_turno, "original", llamada_async
    )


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
        (
            "cloudflare/@cf/mistralai/mistral-small-3.1-24b-instruct",
            "0.0568675353",
        ),
        (
            "cloudflare/@cf/meta/llama-4-scout-17b-16e-instruct",
            "0.0628845458",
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

@pytest.mark.parametrize("espera", [0.0, 1.25])
def test_gateway_espera_sincrona(monkeypatch, espera):
    from types import SimpleNamespace
    from unittest.mock import Mock

    import almacen
    import gateway
    import sesion

    if not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    reloj = [0.0]

    def dormir(segundos):
        reloj[0] += segundos

    tiempo = Mock(wraps=gateway.time)
    tiempo.monotonic.side_effect = lambda: reloj[0]
    tiempo.sleep.side_effect = dormir

    respuesta = SimpleNamespace(
        usage={"prompt_tokens": 10, "completion_tokens": 20},
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="Respuesta de prueba"),
                finish_reason="stop",
            )
        ],
    )

    monkeypatch.setattr(gateway, "time", tiempo)
    monkeypatch.setattr(gateway, "_esperar_turno", lambda _: espera)
    monkeypatch.setattr(gateway, "_sin_saltados", lambda x: x)
    monkeypatch.setattr(gateway, "_anotar_gemini", lambda *a, **k: None)
    monkeypatch.setattr(gateway, "motivo_degenerada", lambda _: "")
    monkeypatch.setattr(
        gateway, "_modelo_usado",
        lambda respuesta, kwargs: kwargs["model"],
    )
    monkeypatch.setattr(
        gateway._completion_registrada,
        "original",
        lambda *a, **k: respuesta,
    )

    sesion_id = almacen.crear_sesion()
    token = sesion.SESION.set(sesion_id)

    try:
        gateway._completion_registrada(
            model="gemini/gemini-3.6-flash",
            messages=[],
            metadata={"aidm_tarea": "test_espera_sincrona"},
        )

        with almacen._conexion() as con:
            fila = con.execute(
                """
                SELECT segundos_espera
                FROM llamadas
                WHERE sesion_id = %s
                """,
                (sesion_id,),
            ).fetchone()

        assert fila == (espera,)
        assert gateway._esperas_llamada.get() is None

    finally:
        sesion.SESION.reset(token)

        with almacen._conexion() as con:
            con.execute(
                "DELETE FROM sesiones WHERE id = %s",
                (sesion_id,),
            )

def test_gateway_espera_reservas(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    import gateway

    principal = "gemini/gemini-3.6-flash"
    reserva = "cloudflare/@cf/openai/gpt-oss-120b"

    reloj = [0.0]

    async def dormir(segundos):
        reloj[0] += segundos

    tiempo = Mock(wraps=gateway.time)
    tiempo.monotonic.side_effect = lambda: reloj[0]

    asyncio_simulado = SimpleNamespace(**vars(gateway.asyncio))
    asyncio_simulado.sleep = dormir

    respuesta = SimpleNamespace(
        usage={"prompt_tokens": 10, "completion_tokens": 20},
        choices=[
            SimpleNamespace(
                message=SimpleNamespace(content="Respuesta de prueba"),
                finish_reason="stop",
            )
        ],
    )

    async def proveedor(*args, **kwargs):
        if kwargs.get("fallbacks"):
            try:
                await gateway._acompletion_con_turno(model=principal)
            except RuntimeError:
                return await gateway._acompletion_con_turno(model=reserva)

        if kwargs["model"] == principal:
            raise RuntimeError("Fallo simulado")

        return respuesta

    registrar = Mock()

    monkeypatch.setattr(gateway, "time", tiempo)
    monkeypatch.setattr(gateway, "asyncio", asyncio_simulado)
    monkeypatch.setattr(
        gateway, "_esperar_turno",
        lambda kwargs: 1.25 if kwargs["model"] == principal else 2.5,
    )
    monkeypatch.setattr(gateway, "_sin_saltados", lambda x: x)
    monkeypatch.setattr(gateway, "_anotar_gemini", lambda *a, **k: None)
    monkeypatch.setattr(gateway, "motivo_degenerada", lambda _: "")
    monkeypatch.setattr(
        gateway, "_modelo_usado",
        lambda *a: f"{principal} → reserva {reserva}",
    )
    monkeypatch.setattr(
        gateway._acompletion_con_turno, "original", proveedor
    )
    monkeypatch.setattr(gateway, "_registrar", registrar)

    gateway._completion_registrada(
        model=principal,
        fallbacks=[{"model": reserva}],
        messages=[],
        metadata={"aidm_tarea": "test_espera_reservas"},
    )

    registrar.assert_called_once()

    assert registrar.call_args.kwargs["segundos_espera"] == 3.75
    assert gateway._esperas_llamada.get() is None

def test_gateway_espera_aislamiento(monkeypatch):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from types import SimpleNamespace

    import almacen
    import gateway
    import sesion

    if not os.getenv("AIDM_DB_URL_TEST"):
        pytest.skip("PostgreSQL de pruebas no configurado")

    with almacen._conexion() as con:
        assert con.execute(
            "SELECT current_database()"
        ).fetchone()[0] == "aidm_test"

    esperas = {"tarea_a": 1.25, "tarea_b": 2.5}
    iniciadas = 0
    ambas = None

    async def proveedor(*args, **kwargs):
        nonlocal iniciadas, ambas

        if ambas is None:
            ambas = asyncio.Event()

        tarea = kwargs["metadata"]["aidm_tarea"]
        gateway._anotar_espera(esperas[tarea])

        iniciadas += 1
        if iniciadas == 2:
            ambas.set()

        await asyncio.wait_for(ambas.wait(), timeout=10)

        return SimpleNamespace(
            usage={"prompt_tokens": 10, "completion_tokens": 20},
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content="Respuesta de prueba"),
                    finish_reason="stop",
                )
            ],
        )

    monkeypatch.setattr(gateway, "_sin_saltados", lambda x: x)
    monkeypatch.setattr(gateway, "_anotar_gemini", lambda *a, **k: None)
    monkeypatch.setattr(gateway, "motivo_degenerada", lambda _: "")
    monkeypatch.setattr(
        gateway, "_modelo_usado",
        lambda respuesta, kwargs: kwargs["model"],
    )
    monkeypatch.setattr(
        gateway._acompletion_con_turno, "original", proveedor
    )

    sesiones = {
        tarea: almacen.crear_sesion()
        for tarea in esperas
    }

    def ejecutar(tarea):
        token = sesion.SESION.set(sesiones[tarea])

        try:
            gateway._completion_registrada(
                model="gemini/gemini-3.6-flash",
                fallbacks=[
                    {"model": "cloudflare/@cf/openai/gpt-oss-120b"}
                ],
                messages=[],
                metadata={"aidm_tarea": tarea},
            )
            assert gateway._esperas_llamada.get() is None
        finally:
            sesion.SESION.reset(token)

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(ejecutar, esperas))

        with almacen._conexion() as con:
            for tarea, identificador in sesiones.items():
                fila = con.execute(
                    """
                    SELECT tarea, segundos_espera
                    FROM llamadas
                    WHERE sesion_id = %s
                    """,
                    (identificador,),
                ).fetchone()

                assert fila == (tarea, esperas[tarea])

    finally:
        with almacen._conexion() as con:
            for identificador in sesiones.values():
                con.execute(
                    "DELETE FROM sesiones WHERE id = %s",
                    (identificador,),
                )
@pytest.mark.parametrize(
    "tipo_error, espera_esperada",
    [
        (RuntimeError, 1.25),
        (TimeoutError, None),
    ],
)
def test_gateway_espera_error(
    monkeypatch, tipo_error, espera_esperada
):
    from unittest.mock import Mock

    import gateway

    def fallar(*args, **kwargs):
        gateway._anotar_espera(1.25)
        raise tipo_error("Fallo simulado")

    registrar = Mock()

    monkeypatch.setattr(gateway, "_llamar", fallar)
    monkeypatch.setattr(gateway, "_sin_saltados", lambda x: x)
    monkeypatch.setattr(gateway, "fuera_del_plan", lambda _: False)
    monkeypatch.setattr(gateway, "sin_cupo_diario", lambda _: False)
    monkeypatch.setattr(gateway, "_registrar", registrar)

    with pytest.raises(tipo_error):
        gateway._completion_registrada(
            model="gemini/gemini-3.6-flash",
            messages=[],
            metadata={"aidm_tarea": "test_espera_error"},
        )

    registrar.assert_called_once()

    assert (
        registrar.call_args.kwargs["segundos_espera"]
        == espera_esperada
    )

    assert gateway._esperas_llamada.get() is None