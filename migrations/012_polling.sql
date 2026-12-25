CREATE TABLE polling_cursor (
    bot bigint PRIMARY KEY, next_update bigint NOT NULL, advanced_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE handled_updates (
    bot bigint NOT NULL, update_id bigint NOT NULL, handled_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(bot,update_id)
);
DO $$ BEGIN
    IF EXISTS (SELECT FROM pg_roles WHERE rolname='bot_gateway') THEN
        GRANT SELECT,INSERT,UPDATE ON polling_cursor TO bot_gateway;
        GRANT SELECT,INSERT ON handled_updates TO bot_gateway;
    END IF;
END $$;
