CREATE OR REPLACE FUNCTION mobius_notify_event() RETURNS trigger AS $$
BEGIN
  PERFORM pg_notify('events', NEW.task_id::text);
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER events_after_insert_notify
  AFTER INSERT ON events
  FOR EACH ROW
  EXECUTE FUNCTION mobius_notify_event();
