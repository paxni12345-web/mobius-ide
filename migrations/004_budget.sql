ALTER TABLE tasks
  ADD COLUMN root_id uuid,
  ADD COLUMN token_budget bigint,
  ADD COLUMN tokens_used bigint NOT NULL DEFAULT 0;

UPDATE tasks SET root_id = id WHERE root_id IS NULL;

CREATE TABLE reservations (
  id uuid PRIMARY KEY,
  root_id uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  tokens bigint NOT NULL CHECK (tokens >= 0),
  expires_at timestamptz NOT NULL
);

CREATE INDEX reservations_root_expires ON reservations (root_id, expires_at);
