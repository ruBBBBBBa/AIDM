
"""Almacenamiento de AIDM: PostgreSQL o archivos locales."""

import json
import os
import threading
import uuid
from datetime import date
from contextlib import contextmanager
from contextvars import ContextVar

from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

URL = os.getenv("AIDM_DB_URL", "").strip()
_pool = None
_pool_lock = threading.Lock()


def _conexion():
    """Obtiene una conexión del pool PostgreSQL."""
    global _pool

    if not URL:
        raise RuntimeError("AIDM_DB_URL no está configurada")

    # La inicialización debe ser única aunque lleguen varias peticiones a la vez.
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                _pool = ConnectionPool(
                    URL,
                    min_size=1,
                    max_size=10,
                    open=True,
                )

    return _pool.connection()


_SESION_CON_BLOQUEO: ContextVar[str | None] = ContextVar(
    "aidm_sesion_con_bloqueo", default=None
)

_CLAVE_BLOQUEO = "hashtextextended(%s::uuid::text, 70)"


def _recuperar_protegidos(con, sesion):
    """Marca como interrumpidos los informes protegidos de una sesion."""
    resultado = con.execute(
        """
        UPDATE informes
        SET estado = 'error',
            error = 'GeneracionInterrumpida',
            terminado = now()
        WHERE sesion_id = %s
          AND recuperacion_protegida
          AND estado IN ('en_cola', 'generando')
        """,
        (sesion,),
    )
    return resultado.rowcount


@contextmanager
def bloqueo_generacion(sesion: str):
    """Mantiene un bloqueo PostgreSQL durante la solicitud."""
    if not URL:
        yield True
        return

    from psycopg import connect

    sesion = str(uuid.UUID(str(sesion)))

    with connect(URL, autocommit=True, connect_timeout=5) as con:
        adquirido = con.execute(
            f"SELECT pg_try_advisory_lock({_CLAVE_BLOQUEO})",
            (sesion,),
        ).fetchone()[0]

        if not adquirido:
            yield False
            return

        token = _SESION_CON_BLOQUEO.set(sesion)

        try:
            _recuperar_protegidos(con, sesion)

            antiguo = con.execute(
                """
                SELECT EXISTS (
                    SELECT 1 FROM informes
                    WHERE sesion_id = %s
                      AND NOT recuperacion_protegida
                      AND estado IN ('en_cola', 'generando')
                )
                """,
                (sesion,),
            ).fetchone()[0]

            if antiguo:
                yield False
                return

            yield True
        finally:
            _SESION_CON_BLOQUEO.reset(token)


def recuperar_informes_interrumpidos() -> int:
    """Recupera solo informes protegidos cuya sesion no este bloqueada."""
    if not URL:
        return 0

    with _conexion() as con:
        sesiones = con.execute(
            """
            SELECT DISTINCT sesion_id
            FROM informes
            WHERE recuperacion_protegida
              AND estado IN ('en_cola', 'generando')
            """
        ).fetchall()

    recuperados = 0

    for (sesion,) in sesiones:
        with _conexion() as con:
            adquirido = con.execute(
                f"SELECT pg_try_advisory_xact_lock({_CLAVE_BLOQUEO})",
                (sesion,),
            ).fetchone()[0]

            if adquirido:
                recuperados += _recuperar_protegidos(con, sesion)

    return recuperados


def leer_caso(sesion: str | None) -> dict:
    """Recupera los datos del Discovery de una sesión."""
    if not URL:
        import utils
        return json.loads(
            utils.PROBLEM_CASE_PATH.read_text(encoding="utf-8")
        )

    with _conexion() as con:
        fila = con.execute(
            "SELECT datos FROM casos WHERE sesion_id = %s",
            (sesion,),
        ).fetchone()

    return fila[0] if fila else {}


def guardar_caso(sesion: str | None, datos: dict) -> None:
    """Guarda las respuestas del Discovery de una sesión."""
    if not URL:
        import utils
        utils.PROBLEM_CASE_PATH.write_text(
            json.dumps(datos, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return

    with _conexion() as con:
        con.execute(
            """
            UPDATE casos
            SET datos = %s, actualizado = now()
            WHERE sesion_id = %s
            """,
            (Jsonb(datos), sesion),
        )


def crear_sesion() -> str:
    """Crea una sesión nueva con un caso inicial independiente."""
    from pathlib import Path

    plantilla = (
        Path(__file__).resolve().parent
        / "data_structures"
        / "problem_case_recovery.json"
    )

    datos = json.loads(plantilla.read_text(encoding="utf-8"))
    nueva_sesion = str(uuid.uuid4())

    if not URL:
        # En modo archivos, AIDM conserva su comportamiento actual.
        # La independencia real de sesiones requiere PostgreSQL.
        return nueva_sesion

    with _conexion() as con:
        con.execute(
            "INSERT INTO sesiones (id) VALUES (%s)",
            (nueva_sesion,),
        )
        con.execute(
            "INSERT INTO casos (sesion_id, datos) VALUES (%s, %s)",
            (nueva_sesion, Jsonb(datos)),
        )

    return nueva_sesion


def existe_sesion(sesion: str) -> bool:
    """Comprueba si una sesión existe en PostgreSQL."""
    if not URL:
        # En modo archivos no existe un registro de sesiones persistidas.
        return bool(sesion)

    try:
        uuid.UUID(str(sesion))
    except (ValueError, TypeError, AttributeError):
        # Una cookie manipulada no debe provocar un error SQL por UUID inválido.
        return False

    with _conexion() as con:
        fila = con.execute(
            "SELECT 1 FROM sesiones WHERE id = %s",
            (sesion,),
        ).fetchone()

    return fila is not None


def anadir_mensaje(sesion: str, rol: str, texto: str) -> None:
    """Guarda un mensaje del chat asociado a una sesión."""
    if rol not in ("user", "assistant"):
        raise ValueError("El rol debe ser 'user' o 'assistant'")

    if not URL:
        # El historial sigue gestionándose como hasta ahora.
        return

    with _conexion() as con:
        # Bloquea la fila de la sesión durante el cálculo del siguiente orden.
        # Evita que dos peticiones simultáneas asignen el mismo orden.
        fila = con.execute(
            "SELECT id FROM sesiones WHERE id = %s FOR UPDATE",
            (sesion,),
        ).fetchone()
        if fila is None:
            raise ValueError(f"La sesión {sesion!r} no existe")

        con.execute(
            """
            INSERT INTO mensajes (sesion_id, orden, rol, texto)
            SELECT %s, COALESCE(MAX(orden), 0) + 1, %s, %s
            FROM mensajes
            WHERE sesion_id = %s
            """,
            (sesion, rol, texto, sesion),
        )


def leer_mensajes(sesion: str) -> list[dict]:
    """Recupera los mensajes de una sesión en orden."""
    if not URL:
        return []

    with _conexion() as con:
        filas = con.execute(
            """
            SELECT rol, texto
            FROM mensajes
            WHERE sesion_id = %s
            ORDER BY orden
            """,
            (sesion,),
        ).fetchall()

    return [
        {"role": rol, "content": texto}
        for rol, texto in filas
    ]



def empezar_informe(sesion: str) -> str | None:
    """Crea un informe en cola para una sesión."""
    if not URL:
        return None

    with _conexion() as con:
        fila = con.execute(
            """
            INSERT INTO informes
                (sesion_id, estado, recuperacion_protegida)
            VALUES (%s, 'en_cola', %s)
            RETURNING id
            """,
            (
                sesion,
                _SESION_CON_BLOQUEO.get() == str(uuid.UUID(str(sesion))),
            ),
        ).fetchone()

    return str(fila[0])


def ultimo_informe(sesion: str) -> dict | None:
    """Obtiene el último informe de una sesión."""
    if not URL:
        return None

    with _conexion() as con:
        fila = con.execute(
            """
            SELECT id, estado, fraccion, texto_progreso,
                   avisos, posicionamiento, html,
                   nombre_archivo, error, empezado, terminado
            FROM informes
            WHERE sesion_id = %s
            ORDER BY empezado DESC, id DESC
            LIMIT 1
            """,
            (sesion,),
        ).fetchone()

    if fila is None:
        return None

    columnas = [
        "id", "estado", "fraccion", "texto_progreso",
        "avisos", "posicionamiento", "html",
        "nombre_archivo", "error", "empezado", "terminado"
    ]

    return dict(zip(columnas, fila))


def marcar_informe(
    sesion: str,
    estado: str,
    error: str | None = None,
) -> None:
    """Actualiza el estado del último informe."""
    estados_validos = {"en_cola", "generando", "hecho", "error"}

    if estado not in estados_validos:
        raise ValueError(f"Estado no válido: {estado}")

    if not URL:
        return

    with _conexion() as con:
        con.execute(
            """
            UPDATE informes
            SET estado = %s,
                error = %s,
                terminado = CASE
                    WHEN %s IN ('hecho', 'error') THEN now()
                    ELSE NULL
                END
            WHERE id = (
                SELECT id
                FROM informes
                WHERE sesion_id = %s
                ORDER BY empezado DESC, id DESC
                LIMIT 1
            )
            """,
            (estado, error, estado, sesion),
        )



def leer_html(sesion: str | None) -> str:
    """Recupera el HTML del informe de una sesión."""
    if not URL:
        from pathlib import Path

        ruta = (
            Path(__file__).resolve().parent
            / "data_structures"
            / "informe_generado.html"
        )

        if ruta.exists():
            return ruta.read_text(encoding="utf-8")
        return ""

    informe = ultimo_informe(sesion)
    return (informe or {}).get("html") or ""




def guardar_html(sesion: str | None, html: str) -> None:
    """Guarda el HTML del último informe."""
    if not URL:
        from pathlib import Path

        ruta = (
            Path(__file__).resolve().parent
            / "data_structures"
            / "informe_generado.html"
        )

        ruta.write_text(html, encoding="utf-8")
        return

    with _conexion() as con:
        con.execute(
            """
            UPDATE informes
            SET html = %s
            WHERE id = (
                SELECT id
                FROM informes
                WHERE sesion_id = %s
                ORDER BY empezado DESC, id DESC
                LIMIT 1
            )
            """,
            (html, sesion),
        )


def progreso_informe(
    sesion: str,
    fraccion: float,
    texto: str,
) -> None:
    """Actualiza el progreso del último informe."""
    if not 0 <= fraccion <= 1:
        raise ValueError("La fracción debe estar entre 0 y 1")

    if not URL:
        return

    with _conexion() as con:
        con.execute(
            """
            UPDATE informes
            SET fraccion = %s,
                texto_progreso = %s
            WHERE id = (
                SELECT id
                FROM informes
                WHERE sesion_id = %s
                ORDER BY empezado DESC, id DESC
                LIMIT 1
            )
            """,
            (fraccion, texto, sesion),
        )


def aviso_informe(sesion: str, texto: str) -> None:
    """Añade un aviso al último informe."""
    if not URL:
        return

    with _conexion() as con:
        con.execute(
            """
            UPDATE informes
            SET avisos = avisos || %s::jsonb
            WHERE id = (
                SELECT id
                FROM informes
                WHERE sesion_id = %s
                ORDER BY empezado DESC, id DESC
                LIMIT 1
            )
            """,
            (json.dumps([texto]), sesion),
        )



def guardar_posicionamiento(sesion: str, datos: dict) -> None:
    """Guarda el posicionamiento del último informe."""
    if not URL:
        return

    with _conexion() as con:
        con.execute(
            """
            UPDATE informes
            SET posicionamiento = %s
            WHERE id = (
                SELECT id
                FROM informes
                WHERE sesion_id = %s
                ORDER BY empezado DESC, id DESC
                LIMIT 1
            )
            """,
            (Jsonb(datos), sesion),
        )


def leer_posicionamiento(sesion: str) -> dict | None:
    """Recupera el posicionamiento del último informe."""
    if not URL:
        return None

    informe = ultimo_informe(sesion)
    return (informe or {}).get("posicionamiento")




def registrar_llamada(
    sesion: str | None,
    informe_id: str | None,
    tarea: str,
    modelo: str,
    tokens_entrada: int | None = None,
    tokens_salida: int | None = None,
    segundos: float | None = None,
    coste_eur=None,
    pedido: str | None = None,
    tokens_cache: int | None = None,
    tokens_cache_escritura: int | None = None,
    segundos_espera: float | None = None,
) -> None:
    """Registra el consumo de una llamada a un modelo de IA."""

    if not URL:
        return

    with _conexion() as con:
        con.execute(
            """
            INSERT INTO llamadas (
                sesion_id,
                informe_id,
                tarea,
                modelo,
                pedido,
                tokens_entrada,
                tokens_salida,
                segundos,
                coste_eur,
                tokens_cache,
                tokens_cache_escritura,
                segundos_espera
            )
            VALUES (%s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s)
            """,
            (
                sesion,
                informe_id,
                tarea,
                modelo,
                pedido,
                tokens_entrada,
                tokens_salida,
                segundos,
                coste_eur,
                tokens_cache,
                tokens_cache_escritura,
                segundos_espera,
            ),
        )


def sumar_cupo(
    modelo: str,
    dia: date,
    agotado: bool = False,
) -> None:
    """Registra una petición y actualiza el cupo del modelo."""
    if not URL:
        return

    with _conexion() as con:
        con.execute(
            """
            INSERT INTO cupos_modelo (modelo, dia, peticiones, agotado)
            VALUES (%s, %s, 1, %s)
            ON CONFLICT (modelo, dia)
            DO UPDATE SET
                peticiones = cupos_modelo.peticiones + 1,
                agotado = cupos_modelo.agotado OR EXCLUDED.agotado
            """,
            (modelo, dia, agotado),
        )


def leer_cupos(dia: date) -> dict:
    """Consulta los cupos de los modelos en una fecha."""
    if not URL:
        return {}

    with _conexion() as con:
        filas = con.execute(
            """
            SELECT modelo, peticiones, agotado
            FROM cupos_modelo
            WHERE dia = %s
            """,
            (dia,),
        ).fetchall()

    return {
        modelo: {
            "peticiones": peticiones,
            "agotado": agotado,
        }
        for modelo, peticiones, agotado in filas
    }



def guardar_informe_completo(
    sesion_id: str,
    html: str,
    nombre_archivo: str,
) -> str:
    """Finaliza el informe en curso o crea uno terminado."""
    if not URL:
        raise RuntimeError("PostgreSQL no está configurado")

    if not html or not html.strip():
        raise ValueError("No se puede guardar un informe vacío")

    with _conexion() as con:
        fila = con.execute(
            """
            SELECT id
            FROM informes
            WHERE sesion_id = %s
              AND estado IN ('en_cola', 'generando')
            ORDER BY empezado DESC, id DESC
            LIMIT 1
            FOR UPDATE
            """,
            (sesion_id,),
        ).fetchone()

        if fila:
            informe_id = fila[0]
            con.execute(
                """
                UPDATE informes
                SET estado = 'hecho',
                    fraccion = 1,
                    html = %s,
                    nombre_archivo = %s,
                    terminado = now()
                WHERE id = %s
                """,
                (html, nombre_archivo, informe_id),
            )
        else:
            informe_id = con.execute(
                """
                INSERT INTO informes (
                    sesion_id, estado, fraccion,
                    html, nombre_archivo, terminado
                )
                VALUES (%s, 'hecho', 1, %s, %s, now())
                RETURNING id
                """,
                (sesion_id, html, nombre_archivo),
            ).fetchone()[0]

    return str(informe_id)

def leer_metricas_informe(
    sesion: str,
    informe_id: str,
) -> dict | None:
    """Consulta las métricas registradas de un informe."""

    if not URL:
        return None

    with _conexion() as con:
        fila = con.execute(
            """
            SELECT
                COUNT(l.id),
                SUM(l.tokens_entrada),
                SUM(l.tokens_salida),
                SUM(l.tokens_cache),
                SUM(l.tokens_cache_escritura),
                SUM(l.segundos::double precision),
                SUM(l.segundos_espera),
                COUNT(l.segundos_espera),
                SUM(l.coste_eur),
                COUNT(l.coste_eur)
            FROM informes i
            LEFT JOIN llamadas l
                ON l.informe_id = i.id
                AND l.sesion_id = i.sesion_id
            WHERE i.id = %s
              AND i.sesion_id = %s
            GROUP BY i.id
            """,
            (informe_id, sesion),
        ).fetchone()

    if fila is None:
        return None

    claves = (
        "llamadas",
        "tokens_entrada",
        "tokens_salida",
        "tokens_cache",
        "tokens_cache_escritura",
        "segundos_acumulados",
        "segundos_espera_acumulados",
        "llamadas_con_espera_medida",
        "coste_eur",
        "llamadas_con_coste",
    )

    return dict(zip(claves, fila))

def leer_metricas_modelos_informe(
    sesion: str,
    informe_id: str,
) -> list[dict] | None:
    """Consulta el consumo agrupado por modelo de un informe."""

    if not URL:
        return None

    with _conexion() as con:
        filas = con.execute(
            """
            SELECT
                l.modelo,
                COUNT(l.id),
                SUM(l.tokens_entrada),
                SUM(l.tokens_salida),
                SUM(l.tokens_cache),
                SUM(l.tokens_cache_escritura),
                SUM(l.segundos::double precision),
                SUM(l.segundos_espera),
                COUNT(l.segundos_espera),
                SUM(l.coste_eur),
                COUNT(l.coste_eur)
            FROM informes i
            LEFT JOIN llamadas l
                ON l.informe_id = i.id
                AND l.sesion_id = i.sesion_id
            WHERE i.id = %s
              AND i.sesion_id = %s
            GROUP BY l.modelo
            ORDER BY l.modelo
            """,
            (informe_id, sesion),
        ).fetchall()

    if not filas:
        return None

    claves = (
        "modelo",
        "llamadas",
        "tokens_entrada",
        "tokens_salida",
        "tokens_cache",
        "tokens_cache_escritura",
        "segundos_acumulados",
        "segundos_espera_acumulados",
        "llamadas_con_espera_medida",
        "coste_eur",
        "llamadas_con_coste",
    )

    return [
        dict(zip(claves, fila))
        for fila in filas
        if fila[0] is not None
    ]

def leer_metricas_sesion(sesion: str) -> dict | None:
    """Consulta el consumo acumulado de una sesión."""

    if not URL:
        return None

    with _conexion() as con:
        fila = con.execute(
            """
            SELECT
                COUNT(l.id),
                SUM(l.tokens_entrada),
                SUM(l.tokens_salida),
                SUM(l.tokens_cache),
                SUM(l.tokens_cache_escritura),
                SUM(l.segundos::double precision),
                SUM(l.segundos_espera),
                COUNT(l.segundos_espera),
                SUM(l.coste_eur),
                COUNT(l.coste_eur),
                COUNT(DISTINCT l.informe_id),
                COUNT(l.id) FILTER (
                    WHERE l.informe_id IS NULL
                )
            FROM sesiones s
            LEFT JOIN llamadas l
                ON l.sesion_id = s.id
            WHERE s.id = %s
            GROUP BY s.id
            """,
            (sesion,),
        ).fetchone()

    if fila is None:
        return None

    claves = (
        "llamadas",
        "tokens_entrada",
        "tokens_salida",
        "tokens_cache",
        "tokens_cache_escritura",
        "segundos_acumulados",
        "segundos_espera_acumulados",
        "llamadas_con_espera_medida",
        "coste_eur",
        "llamadas_con_coste",
        "informes_con_llamadas",
        "llamadas_sin_informe",
    )

    return dict(zip(claves, fila))

def leer_metricas_informe_completas(
    sesion: str,
    informe_id: str,
) -> dict | None:
    """Recupera totales y modelos de una misma consulta."""

    modelos = leer_metricas_modelos_informe(
        sesion, informe_id
    )

    if modelos is None:
        return None

    totales = {
        "llamadas": sum(m["llamadas"] for m in modelos),
        "llamadas_con_coste": sum(
            m["llamadas_con_coste"] for m in modelos
        ),
        "llamadas_con_espera_medida": sum(
            m["llamadas_con_espera_medida"] for m in modelos
        ),
    }

    campos = (
        "tokens_entrada",
        "tokens_salida",
        "tokens_cache",
        "tokens_cache_escritura",
        "segundos_acumulados",
        "segundos_espera_acumulados",
        "coste_eur",
    )

    for campo in campos:
        valores = [
            m[campo]
            for m in modelos
            if m[campo] is not None
        ]

        totales[campo] = sum(valores) if valores else None

    return {
        "totales": totales,
        "modelos": modelos,
    }