-- 0006_item_tags.sql — free labels next to the one category, as "a, b" in alphabetical order.
ALTER TABLE items ADD COLUMN tags TEXT;
