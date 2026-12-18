-- 012_add_simplefin.sql
-- Adds SimpleFIN Bridge integration: per-user encrypted connection, account mapping, transaction ids.

CREATE TABLE IF NOT EXISTS simplefin_connections (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE UNIQUE,
    -- Fernet-encrypted SimpleFIN Access URL (contains Basic Auth credentials)
    access_url VARCHAR(1000) NOT NULL,
    last_synced_at TIMESTAMPTZ,
    last_error VARCHAR(500),
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at TIMESTAMPTZ
);

-- Mapping of a SimpleFIN account to a local account.
-- simplefin_user_id records WHICH user syncs the account. For joint (household) accounts this
-- enforces the "only one household member syncs a given account" rule.
ALTER TABLE accounts
    ADD COLUMN IF NOT EXISTS simplefin_account_id VARCHAR(255),
    ADD COLUMN IF NOT EXISTS simplefin_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL;

CREATE UNIQUE INDEX IF NOT EXISTS ux_accounts_simplefin_mapping
    ON accounts(simplefin_user_id, simplefin_account_id)
    WHERE simplefin_account_id IS NOT NULL;

-- SimpleFIN transaction id (unique within an account) makes re-syncs idempotent.
ALTER TABLE transactions
    ADD COLUMN IF NOT EXISTS simplefin_id VARCHAR(255);

CREATE UNIQUE INDEX IF NOT EXISTS ux_transactions_account_simplefin
    ON transactions(account_id, simplefin_id)
    WHERE simplefin_id IS NOT NULL;

INSERT INTO schema_migrations (version) VALUES ('012') ON CONFLICT (version) DO NOTHING;
