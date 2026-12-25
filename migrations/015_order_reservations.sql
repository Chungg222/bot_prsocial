-- PR can assign the same order to two different accounts. The stable actor
-- (not its alias, credential version or Auto run) is the idempotency boundary.
CREATE TABLE order_reservations (
    owner bigint NOT NULL,
    account uuid NOT NULL,
    order_id bigint NOT NULL,
    PRIMARY KEY(owner,account,order_id),
    FOREIGN KEY(owner,account) REFERENCES accounts(owner,id) ON DELETE CASCADE
);
INSERT INTO order_reservations
    SELECT DISTINCT owner,account,order_id FROM jobs WHERE account IS NOT NULL AND order_id IS NOT NULL;

CREATE FUNCTION reserve_order_before_action() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.order_id IS NULL OR NEW.order_id <= 0 THEN
        NEW.error_code := 'invalid_order_id';
    ELSIF NEW.stop_requested THEN
        NEW.error_code := 'stopped_after_assignment';
    ELSE
        INSERT INTO order_reservations VALUES (NEW.owner,NEW.account,NEW.order_id) ON CONFLICT DO NOTHING;
        IF FOUND THEN RETURN NEW; END IF;
        NEW.error_code := 'order_already_reserved';
    END IF;
    NEW.state := 'uncertain';
    NEW.lease_until := NULL;
    NEW.fence := NEW.fence + 1;
    RETURN NEW;
END $$;
CREATE TRIGGER reserve_order BEFORE UPDATE OF state ON jobs FOR EACH ROW
    WHEN (OLD.state='taking' AND NEW.state='acting') EXECUTE FUNCTION reserve_order_before_action();
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='bot_worker') THEN
        GRANT INSERT ON order_reservations TO bot_worker;
    END IF;
END $$;
