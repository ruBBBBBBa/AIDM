-- Aumentar la precision del coste estimado de las llamadas.
ALTER TABLE llamadas
    ALTER COLUMN coste_eur TYPE NUMERIC(15,10);
