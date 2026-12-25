CREATE TABLE auth_sessions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner bigint NOT NULL, account uuid NOT NULL, credential_version int NOT NULL,
    status text NOT NULL CHECK(status IN ('active','validation_required','revoked')),
    auth_method text NOT NULL DEFAULT 'instagram_cookie',
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(owner,account,credential_version),
    UNIQUE(owner,account,id),
    FOREIGN KEY(owner,account) REFERENCES accounts(owner,id) ON DELETE CASCADE
);
INSERT INTO auth_sessions(owner,account,credential_version,status)
    SELECT owner,id,version,state FROM accounts;
CREATE FUNCTION sync_auth_session() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE auth_sessions SET status='revoked'
        WHERE owner=NEW.owner AND account=NEW.id AND credential_version<>NEW.version AND status<>'revoked';
    INSERT INTO auth_sessions(owner,account,credential_version,status) VALUES(NEW.owner,NEW.id,NEW.version,NEW.state)
        ON CONFLICT(owner,account,credential_version) DO UPDATE SET status=excluded.status;
    RETURN NEW;
END $$;
CREATE TRIGGER sync_session AFTER INSERT OR UPDATE OF state,version ON accounts
    FOR EACH ROW EXECUTE FUNCTION sync_auth_session();
ALTER TABLE jobs ADD COLUMN session_id uuid;
ALTER TABLE jobs ADD FOREIGN KEY(owner,account,session_id) REFERENCES auth_sessions(owner,account,id);
UPDATE jobs j SET session_id=s.id FROM auth_sessions s WHERE
    (j.owner,j.account,j.credential_version)=(s.owner,s.account,s.credential_version);
DO $$
BEGIN
    IF EXISTS(SELECT FROM pg_roles WHERE rolname='bot_gateway') THEN
        GRANT SELECT,INSERT,UPDATE ON auth_sessions TO bot_gateway;
    END IF;
    IF EXISTS(SELECT FROM pg_roles WHERE rolname='bot_worker') THEN
        GRANT SELECT,INSERT,UPDATE ON auth_sessions TO bot_worker;
    END IF;
    IF EXISTS(SELECT FROM pg_roles WHERE rolname='bot_portal') THEN
        GRANT SELECT,INSERT,UPDATE ON auth_sessions TO bot_portal;
    END IF;
END $$;
