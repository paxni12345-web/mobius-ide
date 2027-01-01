CREATE TABLE tasks (
  id uuid PRIMARY KEY,
  goal text NOT NULL,
  status text NOT NULL CHECK (status IN
    ('QUEUED','RUNNING','WAITING_USER','PAUSED','DONE','FAILED','CANCELLED')),
  last_seq bigint NOT NULL DEFAULT 0,
  lease_owner text,
  lease_until timestamptz,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX tasks_claim ON tasks (status, created_at);

CREATE TABLE events (
  task_id uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  seq bigint NOT NULL,
  type text NOT NULL,
  payload jsonb NOT NULL,
  ts timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (task_id, seq)
);

CREATE TABLE tool_calls (
  task_id uuid NOT NULL REFERENCES tasks(id) ON DELETE CASCADE,
  call_id text NOT NULL,
  name text NOT NULL,
  status text NOT NULL CHECK (status IN ('STARTED','FINISHED')),
  result jsonb,
  PRIMARY KEY (task_id, call_id)
);
