-- 0001_init.sql — initial schema.
-- Applied by the tiny migration runner in db.py; tracked via PRAGMA user_version.

CREATE TABLE IF NOT EXISTS items (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    category TEXT,
    brand TEXT,
    model TEXT,
    serial TEXT,
    purchase_date TEXT,            -- ISO date
    price REAL,
    currency TEXT DEFAULT 'EUR',
    vendor TEXT,
    warranty_until TEXT,           -- ISO date; default: purchase+2y (SK consumer law)
    location TEXT,                 -- free text ("garage", "living room")
    status TEXT DEFAULT 'active',  -- active | sold | broken | disposed
    ref TEXT,                      -- optional cross-link (infra assets, other systems)
    notes TEXT,
    created_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS invoices (
    id INTEGER PRIMARY KEY,
    item_id INTEGER REFERENCES items(id),
    source TEXT,                   -- email | drop | manual
    account TEXT,
    vendor TEXT,
    invoice_no TEXT,
    date TEXT,
    total REAL,
    currency TEXT,
    pdf_path TEXT,                 -- /data/invoices/YYYY/…
    extracted_json TEXT,
    confidence REAL,
    dedupe_key TEXT UNIQUE,        -- sha256(vendor+invoice_no) or message-id
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS pending (
    id INTEGER PRIMARY KEY,
    kind TEXT,                     -- new_item | invoice_unmatched | correction
    payload_json TEXT,
    reason TEXT,
    confidence REAL,
    status TEXT DEFAULT 'open',    -- open | approved | rejected | edited
    created_at TEXT,
    resolved_at TEXT
);

CREATE TABLE IF NOT EXISTS scan_state (
    account TEXT PRIMARY KEY,
    history_id TEXT,
    last_scan_at TEXT,
    items_seen INTEGER
);
