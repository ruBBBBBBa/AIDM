-- Registrar el tiempo de espera del limitador de peticiones.
ALTER TABLE llamadas
    ADD COLUMN IF NOT EXISTS segundos_espera DOUBLE PRECISION
    CHECK (segundos_espera >= 0);