CREATE VIEW operational_job_counts AS SELECT state,count(*) AS total FROM jobs GROUP BY state;
CREATE VIEW operational_delivery_counts AS SELECT state,count(*) AS total FROM delivery_records GROUP BY state;
CREATE VIEW operational_worker_count AS SELECT count(*) AS total FROM worker_heartbeats
    WHERE seen_at>now()-interval '90 seconds';
DO $$ BEGIN
    IF EXISTS(SELECT FROM pg_roles WHERE rolname='bot_portal') THEN
        GRANT SELECT ON operational_job_counts,operational_delivery_counts,operational_worker_count TO bot_portal;
    END IF;
END $$;
