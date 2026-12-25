ALTER TABLE tenants ADD COLUMN default_account uuid;
ALTER TABLE tenants ADD FOREIGN KEY (id,default_account) REFERENCES accounts(owner,id) DEFERRABLE;
CREATE TABLE worker_heartbeats (
    replica uuid PRIMARY KEY, seen_at timestamptz NOT NULL DEFAULT now()
);
