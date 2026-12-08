-- 012_add_transfers.sql
-- Account-to-account transfers (OFS-142).

CREATE TABLE transfer_idempotency_keys (
    id SERIAL PRIMARY KEY,
    key VARCHAR(255) NOT NULL UNIQUE,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    transfer_group_id VARCHAR(36) NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

ALTER TABLE transactions ADD COLUMN transfer_group_id VARCHAR(36) NOT NULL;

INSERT INTO schema_migrations (version) VALUES ('012') ON CONFLICT (version) DO NOTHING;
