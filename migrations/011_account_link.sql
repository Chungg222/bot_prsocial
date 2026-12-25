ALTER TABLE jobs DROP CONSTRAINT jobs_operation_type_check;
ALTER TABLE jobs ADD CHECK (operation_type IN ('auto_ig','validate_session','link_account'));
