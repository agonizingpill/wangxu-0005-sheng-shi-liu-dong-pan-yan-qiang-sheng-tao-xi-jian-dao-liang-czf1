-- Mid-shift stocktakes and the supplemental station allocations they justify.
--
-- A stocktake is identified by (stop, work day, minute into the shift); that
-- tuple is also the idempotency anchor for its supplement, so a retried
-- submission updates the same draft instead of reserving station minutes twice.
CREATE TABLE shift_stocktakes (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    stop_id bigint NOT NULL,
    work_on date NOT NULL,
    minutes_into_shift integer NOT NULL CHECK (minutes_into_shift BETWEEN 1 AND 720),
    counted_sleeves integer NOT NULL CHECK (counted_sleeves BETWEEN 0 AND 7200),
    recorded_by bigint REFERENCES users(id),
    recorded_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (stop_id, work_on, minutes_into_shift),
    UNIQUE (id, stop_id, work_on),
    FOREIGN KEY (stop_id, work_on) REFERENCES wash_days(stop_id, work_on)
);
CREATE INDEX shift_stocktakes_samples
    ON shift_stocktakes(stop_id, minutes_into_shift, work_on);

CREATE TABLE supplement_plans (
    id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    stop_id bigint NOT NULL,
    target_on date NOT NULL,
    stocktake_id bigint NOT NULL,
    basis jsonb NOT NULL CHECK (jsonb_typeof(basis) = 'object'),
    estimate_sleeves integer NOT NULL CHECK (estimate_sleeves >= 0),
    coverage_sleeves integer NOT NULL CHECK (coverage_sleeves >= 0),
    gap_sleeves integer NOT NULL CHECK (gap_sleeves >= 0),
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'confirmed')),
    created_by bigint NOT NULL REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    confirmed_by bigint REFERENCES users(id),
    confirmed_at timestamptz,
    CHECK ((status = 'confirmed') = (confirmed_by IS NOT NULL AND confirmed_at IS NOT NULL)),
    UNIQUE (stop_id, target_on, stocktake_id),
    UNIQUE (id, stop_id),
    FOREIGN KEY (stocktake_id, stop_id, target_on)
        REFERENCES shift_stocktakes(id, stop_id, work_on)
);
CREATE INDEX supplement_plans_day
    ON supplement_plans(stop_id, target_on, status);

CREATE TABLE supplement_quotas (
    plan_id bigint NOT NULL,
    station_id bigint NOT NULL,
    stop_id bigint NOT NULL,
    sleeves integer NOT NULL CHECK (sleeves BETWEEN 1 AND 7200),
    FOREIGN KEY (plan_id, stop_id) REFERENCES supplement_plans(id, stop_id),
    FOREIGN KEY (station_id, stop_id) REFERENCES wash_stations(id, stop_id),
    PRIMARY KEY (plan_id, station_id)
);
