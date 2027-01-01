ALTER TABLE users
  ADD COLUMN deleted_at timestamptz;

CREATE TABLE audit_log (
  id bigserial PRIMARY KEY,
  actor text NOT NULL,
  action text NOT NULL,
  target text NOT NULL,
  ts timestamptz NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION mobius_audit_log_immutable() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION 'audit_log is append-only';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER audit_log_no_update
  BEFORE UPDATE OR DELETE ON audit_log
  FOR EACH ROW
  EXECUTE FUNCTION mobius_audit_log_immutable();

CREATE TABLE system_flags (
  key text PRIMARY KEY,
  value text NOT NULL,
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- Narrow SECURITY DEFINER helpers so NOBYPASSRLS api role can authenticate and handle webhooks
-- without ever gaining cross-tenant read access to other users' rows.

CREATE OR REPLACE FUNCTION auth_lookup_session(p_token_hash text)
RETURNS TABLE (
  id uuid,
  google_sub text,
  email text,
  role text,
  disabled boolean,
  created_at timestamptz,
  expires_at timestamptz
) AS $$
BEGIN
  PERFORM set_config('app.session_token_hash', p_token_hash, true);
  RETURN QUERY
    SELECT u.id, u.google_sub, u.email, u.role, u.disabled, u.created_at, s.expires_at
    FROM sessions s
    JOIN users u ON u.id = s.user_id
    WHERE s.token_hash = p_token_hash
      AND s.expires_at > now()
      AND u.deleted_at IS NULL;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;

CREATE OR REPLACE FUNCTION auth_upsert_google_user(p_id uuid, p_google_sub text, p_email text)
RETURNS TABLE (
  id uuid,
  google_sub text,
  email text,
  role text,
  disabled boolean,
  created_at timestamptz
) AS $$
#variable_conflict use_column
DECLARE
  v_user_id uuid;
BEGIN
  INSERT INTO users (id, google_sub, email, role, disabled)
  VALUES (p_id, p_google_sub, p_email, 'user', false)
  ON CONFLICT ON CONSTRAINT users_google_sub_key DO UPDATE
    SET email = EXCLUDED.email
    WHERE users.deleted_at IS NULL
  RETURNING users.id INTO v_user_id;

  IF v_user_id IS NULL THEN
    SELECT u.id INTO v_user_id FROM users u WHERE u.google_sub = p_google_sub;
  END IF;

  PERFORM set_config('app.user_id', v_user_id::text, true);

  INSERT INTO balances (user_id, credits)
  VALUES (v_user_id, 0)
  ON CONFLICT (user_id) DO NOTHING;

  RETURN QUERY
    SELECT u.id, u.google_sub, u.email, u.role, u.disabled, u.created_at
    FROM users u
    WHERE u.id = v_user_id;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;

CREATE OR REPLACE FUNCTION auth_delete_session(p_token_hash text) RETURNS void AS $$
BEGIN
  PERFORM set_config('app.session_token_hash', p_token_hash, true);
  DELETE FROM sessions WHERE token_hash = p_token_hash;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;

CREATE OR REPLACE FUNCTION webhook_apply_credit(
  p_user_id uuid,
  p_delta bigint,
  p_kind text,
  p_ref text
) RETURNS boolean AS $$
DECLARE
  v_bal bigint;
  v_inserted integer;
  v_applied bigint;
BEGIN
  PERFORM set_config('app.user_id', p_user_id::text, true);

  INSERT INTO balances (user_id, credits)
  VALUES (p_user_id, 0)
  ON CONFLICT (user_id) DO NOTHING;

  -- Lock order per spec 22: balances -> tasks -> reservations.
  SELECT credits INTO v_bal FROM balances WHERE user_id = p_user_id FOR UPDATE;

  INSERT INTO ledger (user_id, delta, kind, ref)
  VALUES (p_user_id, p_delta, p_kind, p_ref)
  ON CONFLICT (ref) DO NOTHING;
  GET DIAGNOSTICS v_inserted = ROW_COUNT;

  IF v_inserted = 0 THEN
    RETURN false;
  END IF;

  IF p_delta >= 0 THEN
    UPDATE balances SET credits = credits + p_delta WHERE user_id = p_user_id;
  ELSE
    v_applied := v_bal + p_delta;
    IF v_applied < 0 THEN
      UPDATE balances SET credits = 0 WHERE user_id = p_user_id;
      UPDATE users SET disabled = true WHERE id = p_user_id;
      DELETE FROM sessions WHERE user_id = p_user_id;
      INSERT INTO audit_log (actor, action, target)
      VALUES ('stripe', 'refund_shortfall_suspend', p_user_id::text);
    ELSE
      UPDATE balances SET credits = v_applied WHERE user_id = p_user_id;
    END IF;
  END IF;

  RETURN true;
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;

CREATE OR REPLACE FUNCTION account_anonymize_user(p_user_id uuid) RETURNS void AS $$
BEGIN
  IF p_user_id IS DISTINCT FROM mobius_current_user_id() THEN
    RAISE EXCEPTION 'forbidden';
  END IF;

  -- Delete operational tenant data while preserving ledger rows for accounting compliance.
  DELETE FROM reservations WHERE user_id = p_user_id;
  DELETE FROM memories WHERE user_id = p_user_id;
  DELETE FROM tasks WHERE user_id = p_user_id;
  DELETE FROM sessions WHERE user_id = p_user_id;

  UPDATE users
  SET
    google_sub = 'deleted:' || p_user_id::text,
    email = 'deleted-' || p_user_id::text || '@deleted.invalid',
    disabled = true,
    deleted_at = now()
  WHERE id = p_user_id;

  INSERT INTO audit_log (actor, action, target)
  VALUES (p_user_id::text, 'account_deleted', p_user_id::text);
END;
$$ LANGUAGE plpgsql SECURITY DEFINER SET search_path = public;
