import threading
from contextvars import copy_context
from concurrent.futures import ThreadPoolExecutor

import progreso
import sesion


def test_progreso_dos_ejecuciones_simultaneas():
    barrera = threading.Barrier(2)

    def ejecutar(nombre):
        avances = []
        propietario = threading.get_ident()

        def pintar(fraccion, texto):
            avances.append(
                (fraccion, texto, threading.get_ident())
            )

        progreso.empezar(pintar, 2)

        try:
            barrera.wait(timeout=10)

            with ThreadPoolExecutor(max_workers=1) as pool:
                futuro = sesion.en_hilo(
                    pool, progreso.avanzar, f"{nombre} - fase 1"
                )
                futuro.result(timeout=10)

            assert not avances

            progreso.pintar_pendiente()
            progreso.avanzar(f"{nombre} - fase 2")

            assert [a[0] for a in avances] == [0.5, 1.0]
            assert all(nombre in a[1] for a in avances)
            assert all(a[2] == propietario for a in avances)

            return avances

        finally:
            progreso.terminar()

    with ThreadPoolExecutor(max_workers=2) as pool:
        a = pool.submit(ejecutar, "Cliente A")
        b = pool.submit(ejecutar, "Cliente B")

        assert len(a.result(timeout=20)) == 2
        assert len(b.result(timeout=20)) == 2


def test_progreso_contexto_antiguo_no_interfiere():
    anteriores = []
    nuevos = []

    progreso.empezar(
        lambda f, t: anteriores.append((f, t)), 2
    )

    contexto_antiguo = copy_context()
    progreso.avanzar("Primera ejecucion")
    progreso.terminar()

    progreso.empezar(
        lambda f, t: nuevos.append((f, t)), 1
    )

    try:
        contexto_antiguo.run(progreso.avanzar, "Avance tardio")

        assert len(anteriores) == 1
        assert not nuevos

        progreso.avanzar("Nueva ejecucion")

        assert len(nuevos) == 1
        assert nuevos[0][0] == 1.0
        assert "Nueva ejecucion" in nuevos[0][1]
    finally:
        progreso.terminar()
