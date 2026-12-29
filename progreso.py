import threading
from contextvars import ContextVar
from concurrent.futures import FIRST_COMPLETED, wait


class _EstadoProgreso:
    def __init__(self, pintar, total, texto):
        self.bloqueo = threading.Lock()
        self.pintar = pintar
        self.hilo = threading.get_ident()
        self.total = max(total, 1)
        self.hechos = 0
        self.texto = texto
        self.pintado = None


_estado = ContextVar("aidm_progreso", default=None)


def empezar(pintar, total: int, texto: str = "Preparando el informe…") -> None:
    """Crea un estado de progreso independiente para la ejecucion."""
    _estado.set(_EstadoProgreso(pintar, total, texto))


def terminar() -> None:
    estado = _estado.get()

    if estado is not None:
        with estado.bloqueo:
            estado.pintar = None
            estado.hilo = None
            estado.pintado = None

    _estado.set(None)


def avanzar(hecho: str) -> None:
    """Registra el avance desde el contexto de la ejecucion activa."""
    estado = _estado.get()

    if estado is None:
        return

    with estado.bloqueo:
        if estado.pintar is None:
            return

        estado.hechos = min(estado.hechos + 1, estado.total)
        estado.texto = (
            f"{hecho} · {estado.hechos} de {estado.total} pasos"
        )

    pintar_pendiente()


def pintar_pendiente() -> None:
    """Solo el hilo propietario puede pintar el progreso."""
    estado = _estado.get()

    if estado is None:
        return

    with estado.bloqueo:
        pintar = estado.pintar

        if pintar is None or threading.get_ident() != estado.hilo:
            return

        ahora = (estado.hechos, estado.texto)

        if ahora == estado.pintado:
            return

        estado.pintado = ahora
        fraccion = estado.hechos / estado.total

    try:
        pintar(fraccion, ahora[1])
    except Exception:
        pass


def esperar(futuros, cada: float = 0.5) -> None:
    """Espera a los hilos y actualiza el progreso de su ejecucion."""
    pendientes = set(futuros)

    while pendientes:
        _, pendientes = wait(
            pendientes,
            timeout=cada,
            return_when=FIRST_COMPLETED,
        )
        pintar_pendiente()

    for futuro in futuros:
        futuro.result()
