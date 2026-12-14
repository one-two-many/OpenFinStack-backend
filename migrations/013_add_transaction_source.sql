-- 013_add_transaction_source.sql
-- Records where each transaction came from: csv, simplefin, manual, system.

ALTER TABLE transactions
    ADD COLUMN IF NOT EXISTS source VARCHAR(20) NOT NULL DEFAULT 'manual';

-- Backfill rows whose origin can be identified.
UPDATE transactions SET source = 'simplefin' WHERE simplefin_id IS NOT NULL AND source = 'manual';
UPDATE transactions SET source = 'csv'       WHERE import_session_id IS NOT NULL AND source = 'manual';
UPDATE transactions SET source = 'system'    WHERE raw_data->>'kind' = 'auto_interest' AND source = 'manual';

CREATE INDEX IF NOT EXISTS ix_transactions_source ON transactions(source);

INSERT INTO schema_migrations (version) VALUES ('013') ON CONFLICT (version) DO NOTHING;
