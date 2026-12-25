ALTER TABLE delivery_records DROP CONSTRAINT delivery_records_state_check;
ALTER TABLE delivery_records ADD CHECK(state IN ('pending','sending','delivered','uncertain','failed','suppressed'));

CREATE OR REPLACE FUNCTION notify_job_change() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    details_enabled boolean;
BEGIN
    SELECT show_logs INTO details_enabled FROM tenants WHERE id=NEW.owner;
    IF NEW.state IN ('uncertain','completed','failed','cancelled') OR
       (details_enabled AND NEW.state IN ('queued','awaiting_report') AND NEW.error_code IS NOT NULL) THEN
        INSERT INTO delivery_records(job,event_state,code)
            VALUES (NEW.id,NEW.state,CASE WHEN details_enabled THEN NEW.error_code END);
    END IF;
    RETURN NEW;
END $$;

-- Clear unsent details when opting out, including messages waiting after a 429.
-- An already dispatched sendMessage cannot be recalled.
CREATE FUNCTION clear_pending_details() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE delivery_records d SET state='suppressed',code=NULL FROM jobs j WHERE j.owner=NEW.id AND j.id=d.job
        AND d.state='pending' AND d.event_state IN ('queued','awaiting_report');
    UPDATE delivery_records d SET code=NULL FROM jobs j WHERE j.owner=NEW.id AND j.id=d.job
        AND d.state='pending' AND d.code IS NOT NULL;
    RETURN NEW;
END $$;
CREATE TRIGGER clear_opt_out AFTER UPDATE OF show_logs ON tenants FOR EACH ROW
    WHEN (OLD.show_logs AND NOT NEW.show_logs) EXECUTE FUNCTION clear_pending_details();
UPDATE delivery_records d SET state='suppressed',code=NULL FROM jobs j,tenants t WHERE j.id=d.job AND t.id=j.owner
    AND NOT t.show_logs AND d.state='pending' AND d.event_state IN ('queued','awaiting_report');
UPDATE delivery_records d SET code=NULL FROM jobs j,tenants t WHERE j.id=d.job AND t.id=j.owner
    AND NOT t.show_logs AND d.state='pending' AND d.code IS NOT NULL;
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='bot_delivery') THEN
        GRANT SELECT(id,show_logs) ON tenants TO bot_delivery;
    END IF;
END $$;
