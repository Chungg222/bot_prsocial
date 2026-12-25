CREATE TABLE legacy_imports (
    source text NOT NULL, owner bigint NOT NULL REFERENCES tenants ON DELETE CASCADE,
    identity text NOT NULL, outcome text NOT NULL, PRIMARY KEY(source,owner,identity)
);
CREATE TABLE admin_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, actor bigint NOT NULL,
    target bigint NOT NULL, action text NOT NULL, at timestamptz NOT NULL DEFAULT now()
);
ALTER TABLE tenants ADD COLUMN suspended boolean NOT NULL DEFAULT false;
CREATE TABLE callback_tokens (
    digest bytea PRIMARY KEY, owner bigint NOT NULL REFERENCES tenants ON DELETE CASCADE,
    bot bigint NOT NULL, chat bigint NOT NULL, thread bigint NOT NULL,
    command text NOT NULL, expires timestamptz NOT NULL,
    UNIQUE(owner,bot,chat,thread)
);
