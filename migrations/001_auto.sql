CREATE TABLE tenants (
    id bigint PRIMARY KEY CHECK (id > 0),
    show_logs boolean NOT NULL DEFAULT false,
    quota int NOT NULL DEFAULT 1 CHECK (quota BETWEEN 1 AND 100),
    delay_seconds int NOT NULL DEFAULT 15 CHECK (delay_seconds BETWEEN 5 AND 3600),
    mode text NOT NULL DEFAULT 'mixed' CHECK (mode IN ('mixed','follow','like')),
    served_at timestamptz NOT NULL DEFAULT '-infinity',
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE accounts (
    id uuid PRIMARY KEY,
    owner bigint NOT NULL REFERENCES tenants ON DELETE CASCADE,
    platform text NOT NULL,
    external_id text NOT NULL,
    alias text NOT NULL,
    version integer NOT NULL CHECK (version > 0),
    state text NOT NULL CHECK (state IN ('active','validation_required','revoked')),
    available_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (platform, external_id),
    UNIQUE (owner, platform, alias),
    UNIQUE (owner, id)
);
CREATE TABLE credentials (
    owner bigint NOT NULL,
    account uuid NOT NULL,
    version int NOT NULL,
    key_id text NOT NULL,
    envelope bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(owner, account, version),
    FOREIGN KEY(owner,account) REFERENCES accounts(owner,id) ON DELETE CASCADE
);
CREATE TABLE jobs (
    id uuid PRIMARY KEY,
    owner bigint NOT NULL REFERENCES tenants ON DELETE CASCADE,
    account uuid,
    credential_version int,
    state text NOT NULL CHECK (state IN ('queued','validating','taking','acting','reporting','awaiting_report','completed','failed','cancelled','uncertain')),
    fence bigint NOT NULL DEFAULT 0,
    lease_until timestamptz,
    due timestamptz NOT NULL DEFAULT now(),
    target_count int NOT NULL CHECK (target_count BETWEEN 0 AND 10000),
    completed int NOT NULL DEFAULT 0,
    skipped int NOT NULL DEFAULT 0,
    issued int NOT NULL DEFAULT 0,
    next_action text NOT NULL DEFAULT 'like',
    order_id bigint,
    report_method text,
    report_deadline timestamptz,
    stop_requested boolean NOT NULL DEFAULT false,
    error_code text,
    created_at timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY(owner, account) REFERENCES accounts(owner,id)
);
CREATE UNIQUE INDEX one_live_run ON jobs(owner)
    WHERE state NOT IN ('completed','failed','cancelled');
CREATE INDEX ready_jobs ON jobs(due) WHERE state='queued';
CREATE INDEX job_history ON jobs(owner,created_at DESC);
CREATE TABLE processed_updates (
    bot bigint NOT NULL, update_id bigint NOT NULL, owner bigint NOT NULL REFERENCES tenants ON DELETE CASCADE,
    reply text NOT NULL DEFAULT '', created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(bot,update_id)
);
CREATE TABLE job_events (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, job uuid NOT NULL REFERENCES jobs ON DELETE CASCADE,
    state text NOT NULL, code text, at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE connection_requests (
    digest bytea PRIMARY KEY, owner bigint NOT NULL REFERENCES tenants ON DELETE CASCADE,
    expires timestamptz NOT NULL, UNIQUE(owner)
);
