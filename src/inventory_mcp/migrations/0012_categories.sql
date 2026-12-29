-- 0012_categories.sql — categories the user can change, and how long things in them
-- usually last. kept_on is when the user last said that they still have an item.
CREATE TABLE IF NOT EXISTS categories (
    name        TEXT PRIMARY KEY,
    description TEXT,                      -- what belongs there, told to the model
    years       INTEGER                    -- NULL: such things are never suggested as gone
);
INSERT OR IGNORE INTO categories (name, years) VALUES
    ('computers', 8), ('phones and tablets', 6), ('tv and audio', 10), ('home appliances', 12),
    ('kitchen', 15), ('furniture', 20), ('lighting and electrical', 10),
    ('electronic components', 10), ('tools', 20), ('garden', 10), ('car and bike', 10),
    ('sports and outdoor', 10), ('clothing', 6), ('health and beauty', 5),
    ('toys and games', 12), ('books', NULL), ('office', 10), ('household supplies', 3),
    ('other', 10);
ALTER TABLE items ADD COLUMN kept_on TEXT;
