-- AIDM — Migración inicial de PostgreSQL
-- Esquema acordado el 2 de diciembre de 2026.
-- Ejecutar sobre PostgreSQL 17 con la extensión pgvector disponible.
-- Las tablas de RAG (documentos, fragmentos) se incorporarán en 002_rag.sql.

CREATE EXTENSION IF NOT EXISTS vector;

CREATE TABLE sesiones (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    creada       timestamptz NOT NULL DEFAULT now(),
    actualizada  timestamptz NOT NULL DEFAULT now(),
    usuario      text
);

CREATE TABLE casos (
    sesion_id    uuid PRIMARY KEY REFERENCES sesiones(id) ON DELETE CASCADE,
    datos        jsonb NOT NULL,
    estado       text GENERATED ALWAYS AS (datos->>'status') STORED,
    actualizado  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE mensajes (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sesion_id  uuid NOT NULL REFERENCES sesiones(id) ON DELETE CASCADE,
    orden      int NOT NULL,
    rol        text NOT NULL CHECK (rol IN ('user', 'assistant')),
    texto      text NOT NULL,
    creado     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (sesion_id, orden)
);

CREATE TABLE informes (
    id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    sesion_id        uuid NOT NULL REFERENCES sesiones(id) ON DELETE CASCADE,
    estado           text NOT NULL DEFAULT 'en_cola'
                     CHECK (estado IN ('en_cola', 'generando', 'hecho', 'error')),
    fraccion         real NOT NULL DEFAULT 0,
    texto_progreso   text NOT NULL DEFAULT '',
    avisos           jsonb NOT NULL DEFAULT '[]',
    posicionamiento  jsonb,
    html             text,
    nombre_archivo   text,
    error            text,
    empezado         timestamptz NOT NULL DEFAULT now(),
    terminado        timestamptz
);

CREATE INDEX ON informes (sesion_id, empezado DESC);

CREATE TABLE llamadas (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    sesion_id       uuid REFERENCES sesiones(id) ON DELETE CASCADE,
    informe_id      uuid REFERENCES informes(id) ON DELETE CASCADE,
    tarea           text NOT NULL,
    modelo          text NOT NULL,
    pedido          text,
    tokens_entrada  int,
    tokens_salida   int,
    segundos        real,
    coste_eur       numeric(10, 5),
    creada          timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX ON llamadas (informe_id);

CREATE TABLE cupos_modelo (
    modelo      text NOT NULL,
    dia         date NOT NULL,
    peticiones  int NOT NULL DEFAULT 0,
    agotado     boolean NOT NULL DEFAULT false,
    PRIMARY KEY (modelo, dia)
);
