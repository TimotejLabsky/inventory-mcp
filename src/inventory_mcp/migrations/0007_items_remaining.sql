-- 0007_items_remaining.sql — pieces still there; quantity stays what was bought.
ALTER TABLE items ADD COLUMN remaining INTEGER NOT NULL DEFAULT 1;
UPDATE items SET remaining = CASE WHEN status IN ('sold', 'disposed') THEN 0 ELSE quantity END;
