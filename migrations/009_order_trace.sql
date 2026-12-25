ALTER TABLE jobs ADD COLUMN order_action text CHECK (order_action IN ('like','follow'));
ALTER TABLE job_events
    ADD COLUMN account_alias text,
    ADD COLUMN order_id bigint,
    ADD COLUMN action text,
    ADD COLUMN provider_stage text,
    ADD COLUMN http_status integer CHECK (http_status BETWEEN 100 AND 599),
    ADD COLUMN provider_code text;
CREATE INDEX recent_job_errors ON job_events(job,id DESC) WHERE code IS NOT NULL;
