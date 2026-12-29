ALTER TABLE informes
    ADD COLUMN recuperacion_protegida boolean NOT NULL DEFAULT false;

CREATE INDEX informes_recuperacion_idx
    ON informes (sesion_id)
    WHERE recuperacion_protegida
      AND estado IN ('en_cola', 'generando');
