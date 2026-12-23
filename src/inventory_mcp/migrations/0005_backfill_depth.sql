-- 0005_backfill_depth.sql — how far back a mailbox was searched, so that raising
-- SCAN_BACKFILL_DAYS later fetches the older mail too.
ALTER TABLE scan_state ADD COLUMN backfill_days INTEGER NOT NULL DEFAULT 0;
