-- Registrar los tokens de lectura y escritura de cache.
ALTER TABLE llamadas
    ADD COLUMN IF NOT EXISTS tokens_cache BIGINT,
    ADD COLUMN IF NOT EXISTS tokens_cache_escritura BIGINT;
