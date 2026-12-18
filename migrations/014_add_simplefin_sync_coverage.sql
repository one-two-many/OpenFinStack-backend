-- 014_add_simplefin_sync_coverage.sql
-- Per-account record of the date range already imported from SimpleFIN, so a sync only
-- fetches the part of the requested range that is still missing.

ALTER TABLE accounts
    ADD COLUMN IF NOT EXISTS simplefin_synced_from DATE,
    ADD COLUMN IF NOT EXISTS simplefin_synced_to DATE;

INSERT INTO schema_migrations (version) VALUES ('014') ON CONFLICT (version) DO NOTHING;
