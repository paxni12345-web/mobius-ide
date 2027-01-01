CREATE TABLE users (
  id uuid PRIMARY KEY,
  google_sub text UNIQUE NOT NULL,
  email text NOT NULL,
  role text NOT NULL DEFAULT 'user' CHECK (role IN ('user','admin')),
  disabled boolean NOT NULL DEFAULT false,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE sessions (
  token_hash text PRIMARY KEY,
  user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  expires_at timestamptz NOT NULL
);

CREATE INDEX sessions_user_id ON sessions (user_id);

-- Per spec 18: remove pre-multi-user test rows before enforcing NOT NULL user_id.
DELETE FROM memories;
DELETE FROM tasks;

ALTER TABLE tasks
  ADD COLUMN user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE;

ALTER TABLE memories
  ADD COLUMN user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE;

CREATE INDEX tasks_user_created ON tasks (user_id, created_at DESC);
CREATE INDEX memories_user_created ON memories (user_id, created_at DESC);
