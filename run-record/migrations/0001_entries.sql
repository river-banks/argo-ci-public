-- The Run Record's schema: one row per pull request head commit (heads, which
-- holds Seen), one Entry per Check on it, one Attempt per try of that Check,
-- and the events already applied (their keys make a replay a no-op).
-- An Entry's State, reason and times are copied from its latest Attempt by the
-- service in the transaction that changes the Attempt.

CREATE TABLE heads (
    repo text NOT NULL,
    pr integer NOT NULL,
    head text NOT NULL,
    seen timestamptz,
    PRIMARY KEY (repo, pr, head)
);

CREATE TABLE entries (
    repo text NOT NULL,
    pr integer NOT NULL,
    head text NOT NULL,
    check_name text NOT NULL,
    ring text,
    lane text,
    host text,
    report_only boolean NOT NULL DEFAULT false,
    state text NOT NULL,
    reason_code text,
    reason_text text,
    seen timestamptz,
    queued_at timestamptz,
    started_at timestamptz,
    finished_at timestamptz,
    run text NOT NULL,
    PRIMARY KEY (repo, pr, head, check_name),
    FOREIGN KEY (repo, pr, head) REFERENCES heads ON DELETE CASCADE
);

CREATE TABLE attempts (
    repo text NOT NULL,
    pr integer NOT NULL,
    head text NOT NULL,
    check_name text NOT NULL,
    attempt integer NOT NULL CHECK (attempt > 0),
    run text NOT NULL,
    state text NOT NULL,
    outcome text,
    queued_at timestamptz,
    started_at timestamptz,
    finished_at timestamptz,
    queued_reason_code text,
    queued_reason_text text,
    result_text text,
    PRIMARY KEY (repo, pr, head, check_name, attempt),
    FOREIGN KEY (repo, pr, head, check_name) REFERENCES entries ON DELETE CASCADE
);

CREATE TABLE events (
    key text PRIMARY KEY,
    received_at timestamptz NOT NULL DEFAULT now(),
    body jsonb NOT NULL
);
