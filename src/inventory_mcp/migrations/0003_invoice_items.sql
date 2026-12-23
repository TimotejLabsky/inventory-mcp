-- 0003_invoice_items.sql — one invoice can cover several items.
-- This table is the authoritative link. invoices.item_id stays as a pointer to
-- the first linked item, so rows written before this migration keep working.
-- Every statement is safe to re-run (see db.migrate()).

CREATE TABLE IF NOT EXISTS invoice_items (
    invoice_id INTEGER NOT NULL REFERENCES invoices(id) ON DELETE CASCADE,
    item_id INTEGER NOT NULL REFERENCES items(id) ON DELETE CASCADE,
    PRIMARY KEY (invoice_id, item_id)
);

CREATE INDEX IF NOT EXISTS idx_invoice_items_item ON invoice_items(item_id);

INSERT OR IGNORE INTO invoice_items (invoice_id, item_id)
SELECT id, item_id FROM invoices WHERE item_id IS NOT NULL;
