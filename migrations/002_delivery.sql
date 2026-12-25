ALTER TABLE tenants ADD COLUMN pr_fingerprint bytea UNIQUE;
ALTER TABLE jobs ADD COLUMN action_error text;
CREATE TABLE delivery_records (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    job uuid NOT NULL REFERENCES jobs ON DELETE CASCADE,
    state text NOT NULL DEFAULT 'pending' CHECK(state IN ('pending','sending','delivered','uncertain','failed')),
    due timestamptz NOT NULL DEFAULT now(),
    event_state text NOT NULL, code text,
    telegram_message_id bigint,
    attempts int NOT NULL DEFAULT 0
);
CREATE INDEX pending_delivery ON delivery_records(due) WHERE state='pending';
CREATE FUNCTION notify_job_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.state IN ('uncertain','completed','failed','cancelled') OR
       (NEW.state IN ('queued','awaiting_report') AND NEW.error_code IS NOT NULL AND
        (SELECT show_logs FROM tenants WHERE id=NEW.owner)) THEN
        INSERT INTO delivery_records(job,event_state,code) VALUES (NEW.id,NEW.state,NEW.error_code);
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER send_job_change AFTER UPDATE OF state ON jobs FOR EACH ROW
WHEN (OLD.state IS DISTINCT FROM NEW.state) EXECUTE FUNCTION notify_job_change();
