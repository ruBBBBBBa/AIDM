
"""Gestiona la sesión activa de AIDM y su propagación a otros hilos."""

import contextvars
import threading

SESION = contextvars.ContextVar("aidm_sesion", default=None)
INFORME = contextvars.ContextVar("aidm_informe", default=None)

def actual() -> str | None:
    """Devuelve el identificador de la sesión actual."""
    return SESION.get()

def informe_actual() -> str | None:
    """Devuelve el identificador del informe activo."""
    return INFORME.get()

def en_hilo(pool, funcion, *args, **kwargs):
    """Ejecuta una función en un pool conservando su sesión."""
    contexto = contextvars.copy_context()
    return pool.submit(contexto.run, funcion, *args, **kwargs)


def hilo(funcion, *args, name=None, **kwargs) -> threading.Thread:
    """Crea un hilo que conserva la sesión activa."""
    contexto = contextvars.copy_context()
    return threading.Thread(
        target=contexto.run,
        args=(funcion, *args),
        kwargs=kwargs,
        name=name,
        daemon=True,
    )
