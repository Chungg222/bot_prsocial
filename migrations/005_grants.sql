-- Dedicated login roles are provisioned by deployment/roles.sh. A disposable
-- developer database need not contain any of them.
DO $$
BEGIN
    IF EXISTS(SELECT FROM pg_roles WHERE rolname='bot_gateway') THEN
        GRANT SELECT,INSERT,UPDATE,DELETE ON tenants,processed_updates,connection_requests,callback_tokens TO bot_gateway;
        GRANT SELECT,UPDATE ON accounts TO bot_gateway;
        GRANT SELECT,INSERT,UPDATE ON jobs TO bot_gateway;
        GRANT SELECT ON job_events TO bot_gateway;
        GRANT INSERT ON admin_events TO bot_gateway;
        GRANT DELETE,SELECT(owner,account) ON credentials TO bot_gateway;
        GRANT SELECT,INSERT,UPDATE ON delivery_records TO bot_gateway;
        GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO bot_gateway;
    END IF;
    IF EXISTS(SELECT FROM pg_roles WHERE rolname='bot_worker') THEN
        GRANT SELECT,UPDATE ON jobs,accounts,tenants TO bot_worker;
        GRANT SELECT ON credentials TO bot_worker;
        GRANT INSERT ON job_events,delivery_records TO bot_worker;
        GRANT SELECT,INSERT,UPDATE ON worker_heartbeats TO bot_worker;
        GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO bot_worker;
    END IF;
    IF EXISTS(SELECT FROM pg_roles WHERE rolname='bot_portal') THEN
        GRANT SELECT ON schema_versions,jobs TO bot_portal;
        GRANT SELECT,DELETE ON connection_requests TO bot_portal;
        GRANT SELECT,UPDATE ON tenants TO bot_portal;
        GRANT SELECT,UPDATE,INSERT ON accounts TO bot_portal;
        GRANT SELECT(owner,account),INSERT,DELETE ON credentials TO bot_portal;
    END IF;
    IF EXISTS(SELECT FROM pg_roles WHERE rolname='bot_delivery') THEN
        GRANT SELECT(id,owner) ON jobs TO bot_delivery;
        GRANT SELECT,UPDATE ON delivery_records TO bot_delivery;
    END IF;
END $$;
