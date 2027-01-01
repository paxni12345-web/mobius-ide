CREATE EXTENSION IF NOT EXISTS pg_trgm;

CREATE TABLE memories (
  id uuid PRIMARY KEY,
  text text NOT NULL CHECK (char_length(text) <= 2000),
  source_task_id uuid REFERENCES tasks(id) ON DELETE SET NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX memories_text_trgm ON memories USING gin (text gin_trgm_ops);
