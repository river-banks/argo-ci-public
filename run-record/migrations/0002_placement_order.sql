-- Which event set each placement field of an Entry (its time, then its key),
-- so the latest one wins whatever order events arrive in.
ALTER TABLE entries
    ADD COLUMN ring_at timestamptz, ADD COLUMN ring_key text,
    ADD COLUMN lane_at timestamptz, ADD COLUMN lane_key text,
    ADD COLUMN host_at timestamptz, ADD COLUMN host_key text,
    ADD COLUMN report_only_at timestamptz, ADD COLUMN report_only_key text;
