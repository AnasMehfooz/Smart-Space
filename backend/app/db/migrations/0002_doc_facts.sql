-- SS-3: key fields read from payslips and invoices (net pay, payout, invoice total, ...), so the chat can answer
-- them from code instead of letting the model pick a number. Filled at extraction time and, for files indexed
-- before this table existed, from their stored chunks (app.services.facts.FactService.backfill).

CREATE TABLE doc_info (
    file_id  INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
    kind     TEXT NOT NULL,                    -- 'payslip' | 'invoice' | 'other'
    period   TEXT,                             -- 'YYYY-MM' when the whole file is about one month
    version  INTEGER NOT NULL                  -- facts.FACTS_VERSION that wrote the row
);

CREATE TABLE doc_fields (
    id       INTEGER PRIMARY KEY,
    file_id  INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    field    TEXT NOT NULL,                    -- gross | net | payout | income_tax | total | vat | number | date ...
    scope    TEXT NOT NULL,                    -- 'month' | 'ytd' (payslips) | 'doc' (invoices)
    period   TEXT,                             -- 'YYYY-MM' of the page the value is on
    value    TEXT NOT NULL,                    -- exactly as written in the file
    label    TEXT NOT NULL,                    -- the file's own label, e.g. 'Gesamtbrutto · lfd. Monat'
    page     INTEGER
);
CREATE INDEX idx_doc_fields_file ON doc_fields(file_id);
CREATE INDEX idx_doc_fields_field ON doc_fields(field, period);
