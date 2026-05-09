-- =============================================================================
-- Supabase schema for the Living Cost pipeline
--
-- Apply this once via the Supabase SQL Editor (Dashboard → SQL Editor → New Query)
-- or `psql` against your project's connection string. The file is idempotent —
-- safe to re-run; it never drops data.
--
-- Schema design notes:
--   * One observations table per dataset. Different datasets have different
--     dimensions (CPI/wages = series_id; HPI = region_name) so a single
--     "long format" table would either be sparse or require a JSON column —
--     both worse for the dashboard's straightforward time-series queries.
--   * Composite primary keys make upserts trivial: ON CONFLICT (pk) DO UPDATE.
--   * Indexes target the dashboard's two main query patterns:
--       a. "Give me one series across time"      → (series_id, date)
--       b. "Give me everything for one date"     → date (already covered by PK prefix)
--   * NUMERIC (not REAL/DOUBLE) for monetary and index values — avoids
--     floating-point drift over time.
-- =============================================================================

-- -----------------------------------------------------------------------------
-- CPI / inflation observations
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cpi_observations (
    date         DATE    NOT NULL,
    series_id    TEXT    NOT NULL,         -- ONS CDID, e.g. "D7BT"
    series_name  TEXT    NOT NULL,         -- friendly name from cpi.py
    value        NUMERIC NOT NULL,
    period_type  TEXT    NOT NULL CHECK (period_type IN ('monthly', 'quarterly', 'annual')),
    ons_title    TEXT,                     -- title as published by ONS at ingest time
    PRIMARY KEY (date, series_id)
);

CREATE INDEX IF NOT EXISTS idx_cpi_series_date
    ON cpi_observations (series_id, date DESC);

-- -----------------------------------------------------------------------------
-- House Price Index observations
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS hpi_observations (
    date                DATE    NOT NULL,
    region_name         TEXT    NOT NULL,
    area_code           TEXT,
    average_price       NUMERIC,
    index               NUMERIC,
    monthly_change_pct  NUMERIC,
    annual_change_pct   NUMERIC,
    PRIMARY KEY (date, region_name)
);

CREATE INDEX IF NOT EXISTS idx_hpi_region_date
    ON hpi_observations (region_name, date DESC);

-- -----------------------------------------------------------------------------
-- Wages observations (Average Weekly Earnings)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS wages_observations (
    date         DATE    NOT NULL,
    series_id    TEXT    NOT NULL,         -- ONS CDID, e.g. "KAB9"
    series_name  TEXT    NOT NULL,
    value        NUMERIC NOT NULL,
    period_type  TEXT    NOT NULL CHECK (period_type IN ('monthly', 'quarterly', 'annual')),
    PRIMARY KEY (date, series_id)
);

CREATE INDEX IF NOT EXISTS idx_wages_series_date
    ON wages_observations (series_id, date DESC);

-- -----------------------------------------------------------------------------
-- Forecasts (populated by the forecast Lambda — Phase 5)
--
-- Schema kept generic so any model (ARIMA, Prophet, ETS, …) can write to it.
-- forecast_date  = when the prediction was made
-- target_date    = the period being predicted
-- A (forecast_date, target_date) pair lets us track how forecasts evolved
-- as new data arrived — useful for the "model performance" tab on the dashboard.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS forecasts (
    dataset_id    TEXT    NOT NULL,
    series_id     TEXT    NOT NULL,
    forecast_date DATE    NOT NULL,
    target_date   DATE    NOT NULL,
    value         NUMERIC NOT NULL,
    lower_bound   NUMERIC,
    upper_bound   NUMERIC,
    model_name    TEXT    NOT NULL,
    PRIMARY KEY (dataset_id, series_id, forecast_date, target_date)
);

CREATE INDEX IF NOT EXISTS idx_forecasts_lookup
    ON forecasts (dataset_id, series_id, target_date DESC);

-- -----------------------------------------------------------------------------
-- Row-level security
--
-- Supabase enables RLS by default. The dashboard uses the *anon* role with
-- a public read policy (the data is already public — it's literally the ONS).
-- Writes are restricted to the service-role key, which only the loader Lambda
-- holds (via SSM Parameter Store).
-- -----------------------------------------------------------------------------
ALTER TABLE cpi_observations   ENABLE ROW LEVEL SECURITY;
ALTER TABLE hpi_observations   ENABLE ROW LEVEL SECURITY;
ALTER TABLE wages_observations ENABLE ROW LEVEL SECURITY;
ALTER TABLE forecasts          ENABLE ROW LEVEL SECURITY;

-- Public read policies — `anon` is the role used by Supabase's anonymous API key.
-- The IF NOT EXISTS guard makes this idempotent.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = 'cpi_observations' AND policyname = 'allow_anon_read') THEN
        CREATE POLICY allow_anon_read ON cpi_observations FOR SELECT TO anon USING (true);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = 'hpi_observations' AND policyname = 'allow_anon_read') THEN
        CREATE POLICY allow_anon_read ON hpi_observations FOR SELECT TO anon USING (true);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = 'wages_observations' AND policyname = 'allow_anon_read') THEN
        CREATE POLICY allow_anon_read ON wages_observations FOR SELECT TO anon USING (true);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_policies WHERE tablename = 'forecasts' AND policyname = 'allow_anon_read') THEN
        CREATE POLICY allow_anon_read ON forecasts FOR SELECT TO anon USING (true);
    END IF;
END $$;
