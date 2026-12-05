-- Same-seal remaining dough (同封余料) tracked per enrolled gram band.
CREATE TABLE dough_band_stock (
    dough text NOT NULL REFERENCES dough_batches(code),
    study text NOT NULL REFERENCES release_studies(code),
    band text NOT NULL,
    pieces_total integer NOT NULL CHECK (pieces_total >= 0),
    pieces_issued integer NOT NULL DEFAULT 0 CHECK (pieces_issued >= 0),
    CONSTRAINT dough_band_stock_band_fk FOREIGN KEY (study, band)
        REFERENCES mass_bands(study, code),
    CONSTRAINT dough_band_stock_usage CHECK (pieces_issued <= pieces_total),
    PRIMARY KEY (dough, study, band)
);

-- Designated tray fill specification: how many tray positions (指定盘位),
-- how many clean cakes are required (指定数量干净糕) and the mentor's
-- confidence floor (带教定的把握).
CREATE TABLE allocation_tasks (
    code text PRIMARY KEY,
    round_code text NOT NULL REFERENCES pressing_rounds(code),
    tray_positions integer NOT NULL CHECK (tray_positions BETWEEN 1 AND 500),
    required_clean integer NOT NULL CHECK (required_clean BETWEEN 1 AND 500),
    confidence_threshold double precision NOT NULL
        CHECK (confidence_threshold BETWEEN 0 AND 1),
    note text,
    created_by text REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT allocation_task_clean_fits CHECK (required_clean <= tray_positions)
);

-- Requisition slips (领料单).  idempotency_key makes a retried submission
-- return the original frozen allocation instead of deducting again.
CREATE TABLE requisition_slips (
    code text PRIMARY KEY,
    idempotency_key text NOT NULL UNIQUE,
    table_code text NOT NULL,
    task_code text NOT NULL REFERENCES allocation_tasks(code),
    round_code text NOT NULL REFERENCES pressing_rounds(code),
    dough text NOT NULL REFERENCES dough_batches(code),
    plan jsonb NOT NULL,
    confidence double precision NOT NULL CHECK (confidence BETWEEN 0 AND 1),
    expected_sticky_groups double precision NOT NULL CHECK (expected_sticky_groups >= 0),
    status text NOT NULL DEFAULT 'issued' CHECK (status IN ('issued', 'cancelled')),
    created_by text REFERENCES users(username),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX requisition_slips_table_idx ON requisition_slips(table_code);
CREATE INDEX requisition_slips_task_idx ON requisition_slips(task_code);
CREATE INDEX requisition_slips_round_idx ON requisition_slips(round_code);

CREATE TABLE requisition_lines (
    slip_code text NOT NULL REFERENCES requisition_slips(code) ON DELETE CASCADE,
    study text NOT NULL,
    band text NOT NULL,
    pieces integer NOT NULL CHECK (pieces > 0),
    PRIMARY KEY (slip_code, study, band),
    CONSTRAINT requisition_lines_band_fk FOREIGN KEY (study, band)
        REFERENCES mass_bands(study, code)
);
