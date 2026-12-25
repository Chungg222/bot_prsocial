ALTER TABLE jobs ADD COLUMN operation_type text NOT NULL DEFAULT 'auto_ig'
    CHECK(operation_type IN ('auto_ig','validate_session'));
ALTER TABLE jobs ADD COLUMN attempts bigint NOT NULL DEFAULT 0;
ALTER TABLE jobs ADD COLUMN consecutive_errors int NOT NULL DEFAULT 0;
