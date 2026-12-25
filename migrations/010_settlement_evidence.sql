-- A retry of the PR report runs in another process: keep the original IG
-- evidence with the assignment, rather than relabeling it as a reporting error.
ALTER TABLE jobs ADD COLUMN ig_stage text, ADD COLUMN ig_http_status integer,
    ADD COLUMN ig_code text, ADD COLUMN turn_delay integer;
