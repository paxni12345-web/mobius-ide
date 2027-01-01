CREATE TABLE ledger (
  id bigserial PRIMARY KEY,
  user_id uuid NOT NULL REFERENCES users(id),
  delta bigint NOT NULL,
  kind text NOT NULL,
  ref text NOT NULL UNIQUE,
  ts timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX ledger_user_ts ON ledger (user_id, ts DESC);

CREATE TABLE balances (
  user_id uuid PRIMARY KEY REFERENCES users(id),
  credits bigint NOT NULL CHECK (credits >= 0)
);

-- Per spec 22: reservations track user_id, credits bigint, and settled_at for atomic settle.
ALTER TABLE reservations
  ADD COLUMN user_id uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  ADD COLUMN credits bigint NOT NULL DEFAULT 0 CHECK (credits >= 0),
  ADD COLUMN settled_at timestamptz;

CREATE INDEX reservations_unsettled_user ON reservations (user_id)
  WHERE settled_at IS NULL;
CREATE INDEX reservations_unsettled_root ON reservations (root_id)
  WHERE settled_at IS NULL;

CREATE OR REPLACE FUNCTION mobius_current_user_id() RETURNS uuid AS $$
  SELECT NULLIF(current_setting('app.user_id', true), '')::uuid;
$$ LANGUAGE sql STABLE;

-- Enable AND FORCE ROW LEVEL SECURITY on all 9 tenant tables (spec 22).
ALTER TABLE tasks ENABLE ROW LEVEL SECURITY;
ALTER TABLE tasks FORCE ROW LEVEL SECURITY;
CREATE POLICY tasks_tenant_isolation ON tasks
  USING (user_id = mobius_current_user_id())
  WITH CHECK (user_id = mobius_current_user_id());

ALTER TABLE events ENABLE ROW LEVEL SECURITY;
ALTER TABLE events FORCE ROW LEVEL SECURITY;
CREATE POLICY events_tenant_isolation ON events
  USING (EXISTS (
    SELECT 1 FROM tasks t WHERE t.id = events.task_id AND t.user_id = mobius_current_user_id()
  ))
  WITH CHECK (EXISTS (
    SELECT 1 FROM tasks t WHERE t.id = events.task_id AND t.user_id = mobius_current_user_id()
  ));

ALTER TABLE tool_calls ENABLE ROW LEVEL SECURITY;
ALTER TABLE tool_calls FORCE ROW LEVEL SECURITY;
CREATE POLICY tool_calls_tenant_isolation ON tool_calls
  USING (EXISTS (
    SELECT 1 FROM tasks t WHERE t.id = tool_calls.task_id AND t.user_id = mobius_current_user_id()
  ))
  WITH CHECK (EXISTS (
    SELECT 1 FROM tasks t WHERE t.id = tool_calls.task_id AND t.user_id = mobius_current_user_id()
  ));

ALTER TABLE artifacts ENABLE ROW LEVEL SECURITY;
ALTER TABLE artifacts FORCE ROW LEVEL SECURITY;
CREATE POLICY artifacts_tenant_isolation ON artifacts
  USING (EXISTS (
    SELECT 1 FROM tasks t WHERE t.id = artifacts.task_id AND t.user_id = mobius_current_user_id()
  ))
  WITH CHECK (EXISTS (
    SELECT 1 FROM tasks t WHERE t.id = artifacts.task_id AND t.user_id = mobius_current_user_id()
  ));

ALTER TABLE memories ENABLE ROW LEVEL SECURITY;
ALTER TABLE memories FORCE ROW LEVEL SECURITY;
CREATE POLICY memories_tenant_isolation ON memories
  USING (user_id = mobius_current_user_id())
  WITH CHECK (user_id = mobius_current_user_id());

ALTER TABLE sessions ENABLE ROW LEVEL SECURITY;
ALTER TABLE sessions FORCE ROW LEVEL SECURITY;
CREATE POLICY sessions_tenant_isolation ON sessions
  USING (
    user_id = mobius_current_user_id()
    OR token_hash = NULLIF(current_setting('app.session_token_hash', true), '')
  )
  WITH CHECK (user_id = mobius_current_user_id());

ALTER TABLE ledger ENABLE ROW LEVEL SECURITY;
ALTER TABLE ledger FORCE ROW LEVEL SECURITY;
CREATE POLICY ledger_tenant_isolation ON ledger
  USING (user_id = mobius_current_user_id())
  WITH CHECK (user_id = mobius_current_user_id());

ALTER TABLE balances ENABLE ROW LEVEL SECURITY;
ALTER TABLE balances FORCE ROW LEVEL SECURITY;
CREATE POLICY balances_tenant_isolation ON balances
  USING (user_id = mobius_current_user_id())
  WITH CHECK (user_id = mobius_current_user_id());

ALTER TABLE reservations ENABLE ROW LEVEL SECURITY;
ALTER TABLE reservations FORCE ROW LEVEL SECURITY;
CREATE POLICY reservations_tenant_isolation ON reservations
  USING (user_id = mobius_current_user_id())
  WITH CHECK (user_id = mobius_current_user_id());
