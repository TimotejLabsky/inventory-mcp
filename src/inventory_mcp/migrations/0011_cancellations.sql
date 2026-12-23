-- 0011_cancellations.sql — emails that say an order was cancelled or refunded.
-- They may be read before the order, so each waits here until its order is known.
CREATE TABLE IF NOT EXISTS cancellations (
    id          INTEGER PRIMARY KEY,
    mailbox     TEXT NOT NULL,
    message_id  TEXT NOT NULL,
    account     TEXT,
    shop        TEXT NOT NULL,             -- domain of the sender
    date        TEXT NOT NULL,
    text_path   TEXT NOT NULL,
    invoice_id  INTEGER,                   -- the order it is about
    pending_id  INTEGER,                   -- where the user is asked about it
    created_at  TEXT NOT NULL,
    UNIQUE (mailbox, message_id)
);
