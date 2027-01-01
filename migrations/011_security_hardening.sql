-- Security hardening migration:
-- 1. Drop legacy 1-arg account_anonymize_user(uuid) that trusted caller-set app.user_id alone.
-- 2. Harden account_anonymize_user(uuid, text) to verify an active, unexpired session row.
-- 3. Make webhook_apply_credit atomically cancel non-terminal tasks on refund shortfall so the
--    dedicated mobius_webhook role needs ZERO direct table grants.
-- 4. REVOKE ALL ON FUNCTION ... FROM PUBLIC for every SECURITY DEFINER function and grant
--    least-privilege EXECUTE per role.

DROP FUNCTION IF EXISTS account_anonymize_user(uuid);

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
      UPDATE tasks
      SET status = 'CANCELLED', lease_owner = NULL, lease_until = NULL
      WHERE user_id = p_user_id
        AND status NOT IN ('DONE', 'FAILED', 'CANCELLED');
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

CREATE OR REPLACE FUNCTION account_anonymize_user(
  p_user_id uuid,
  p_session_token_hash text
) RETURNS void AS $$
DECLARE
  v_verified_user uuid;
BEGIN
  IF p_user_id IS NULL
     OR p_session_token_hash IS NULL
     OR length(trim(p_session_token_hash)) < 64 THEN
    RAISE EXCEPTION 'forbidden';
  END IF;

  IF p_user_id IS DISTINCT FROM mobius_current_user_id() THEN
    RAISE EXCEPTION 'forbidden';
  END IF;

  -- Require a live, unexpired session belonging to p_user_id (never trust app.user_id alone).
  SELECT u.id INTO v_verified_user
  FROM sessions s
  JOIN users u ON u.id = s.user_id
  WHERE s.token_hash = p_session_token_hash
    AND s.user_id = p_user_id
    AND s.expires_at > now()
    AND u.deleted_at IS NULL
    AND u.disabled = false
  FOR UPDATE OF u;

  IF v_verified_user IS NULL THEN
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

REVOKE ALL ON FUNCTION auth_lookup_session(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION auth_upsert_google_user(uuid, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION auth_delete_session(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION webhook_apply_credit(uuid, bigint, text, text) FROM PUBLIC;
REVOKE ALL ON FUNCTION account_anonymize_user(uuid, text) FROM PUBLIC;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mobius_api') THEN
    REVOKE ALL ON FUNCTION webhook_apply_credit(uuid, bigint, text, text) FROM mobius_api;
    REVOKE SELECT, UPDATE, DELETE ON sessions FROM mobius_api;
    GRANT INSERT ON sessions TO mobius_api;
    GRANT EXECUTE ON FUNCTION
      auth_lookup_session(text),
      auth_upsert_google_user(uuid, text, text),
      auth_delete_session(text),
      account_anonymize_user(uuid, text)
    TO mobius_api;
  END IF;

  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mobius_worker') THEN
    REVOKE ALL ON FUNCTION
      auth_lookup_session(text),
      auth_upsert_google_user(uuid, text, text),
      auth_delete_session(text),
      webhook_apply_credit(uuid, bigint, text, text),
      account_anonymize_user(uuid, text)
    FROM mobius_worker;
  END IF;

  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'mobius_webhook') THEN
    REVOKE ALL ON FUNCTION
      auth_lookup_session(text),
      auth_upsert_google_user(uuid, text, text),
      auth_delete_session(text),
      account_anonymize_user(uuid, text)
    FROM mobius_webhook;
    GRANT USAGE ON SCHEMA public TO mobius_webhook;
    GRANT EXECUTE ON FUNCTION webhook_apply_credit(uuid, bigint, text, text) TO mobius_webhook;
  END IF;
END
$$;
