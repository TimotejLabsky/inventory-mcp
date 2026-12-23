-- 0010_order_emails.sql — how far back a mailbox was searched for order emails
-- without a PDF. Zero for mailboxes scanned before, so they are searched once more.
ALTER TABLE scan_state ADD COLUMN orders_days INTEGER NOT NULL DEFAULT 0;
