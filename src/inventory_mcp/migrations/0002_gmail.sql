-- 0002_gmail.sql — Gmail ingestion bookkeeping (phase 3).
-- scan_state and gmail_attachments identify the mailbox by lower-case email
-- address (not the accounts.yaml name): message and history ids are only
-- meaningful within one mailbox.

-- Ledger of archived attachments. Idempotency relies on this table, so later
-- changes to an invoices row (dedupe_key, deletion) cannot cause a re-import.
CREATE TABLE IF NOT EXISTS gmail_attachments (
    mailbox TEXT NOT NULL,
    message_id TEXT NOT NULL,
    part_id TEXT NOT NULL,         -- MIME part id; Gmail attachment ids are not stable
    invoice_id INTEGER,            -- informational, deliberately not a foreign key
    pdf_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    archived_at TEXT NOT NULL,
    PRIMARY KEY (mailbox, message_id, part_id)
);

-- One row per account per scan, including failed ones.
CREATE TABLE IF NOT EXISTS scan_runs (
    id INTEGER PRIMARY KEY,
    job_id TEXT NOT NULL,
    mailbox TEXT NOT NULL,
    trigger TEXT NOT NULL,         -- cron | manual
    mode TEXT,                     -- backfill | incremental | resync
    status TEXT NOT NULL,          -- running | ok | error | interrupted
    started_at TEXT NOT NULL,
    finished_at TEXT,
    messages_seen INTEGER NOT NULL DEFAULT 0,
    invoices_added INTEGER NOT NULL DEFAULT 0,
    warning TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS idx_scan_runs_mailbox ON scan_runs (mailbox, id);
