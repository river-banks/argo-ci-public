-- The repos snapshot the weekly estate job sends (spec #673, the Repos and
-- Rings tab): one row, replaced by each newer snapshot. Which repos are
-- watched, their Types and the Checks that apply per Ring live only here;
-- what ran on each repo's last pull request is joined from entries at read time.
CREATE TABLE repo_snapshot (
    only_row boolean PRIMARY KEY DEFAULT true CHECK (only_row),
    taken_at timestamptz NOT NULL,
    body jsonb NOT NULL
);
