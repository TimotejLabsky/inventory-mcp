-- 0004_item_quantity.sql — pieces bought in one purchase; items.price is for all of them.
ALTER TABLE items ADD COLUMN quantity INTEGER NOT NULL DEFAULT 1;
