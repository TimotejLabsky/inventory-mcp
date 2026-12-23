-- 0009_rates.sql — exchange rates for sums in one currency.
CREATE TABLE rates (
    day TEXT NOT NULL,
    currency TEXT NOT NULL,
    per_euro REAL NOT NULL,
    PRIMARY KEY (currency, day)
) WITHOUT ROWID;
