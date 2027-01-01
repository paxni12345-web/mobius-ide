ALTER TABLE tasks
  ADD COLUMN parent_id uuid REFERENCES tasks(id) ON DELETE CASCADE,
  ADD COLUMN parent_call_id text,
  ADD COLUMN role text NOT NULL DEFAULT 'main';

ALTER TABLE tasks DROP CONSTRAINT tasks_status_check;

ALTER TABLE tasks
  ADD CONSTRAINT tasks_status_check CHECK (status IN
    ('QUEUED','RUNNING','WAITING_USER','PAUSED','DONE','FAILED','CANCELLED','WAITING_CHILDREN'));

CREATE INDEX tasks_parent_call ON tasks (parent_id, parent_call_id)
  WHERE parent_id IS NOT NULL;
