-- One polling identity per platform database, including outbox and credentials.
CREATE TABLE platform_identity (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    bot_id bigint NOT NULL CHECK (bot_id > 0)
);
DO $$
DECLARE
    recorded bigint[];
BEGIN
    SELECT array_agg(bot) INTO recorded FROM (
        SELECT bot FROM polling_cursor UNION SELECT bot FROM processed_updates
        UNION SELECT bot FROM handled_updates UNION SELECT bot FROM callback_tokens
    ) history;
    IF cardinality(recorded) > 1 THEN
        RAISE EXCEPTION 'multiple_bot_identities_in_history';
    ELSIF cardinality(recorded) = 1 THEN
        INSERT INTO platform_identity(bot_id) VALUES (recorded[1]);
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='bot_gateway') THEN
        GRANT SELECT ON platform_identity TO bot_gateway;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='bot_portal') THEN
        GRANT SELECT ON platform_identity TO bot_portal;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='bot_worker') THEN
        GRANT SELECT ON platform_identity TO bot_worker;
    END IF;
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='bot_delivery') THEN
        GRANT SELECT ON platform_identity TO bot_delivery;
    END IF;
END $$;
