-- The words the Pane shows (spec #673): a Check's name, what it looks for, its
-- plain paragraph and its Band on the Entry; a pull request's plain title,
-- blurb and Git title on the head. Each comes from the latest event that
-- carries it (its time, then its key), like the placement fields.
ALTER TABLE entries
    ADD COLUMN name text, ADD COLUMN name_at timestamptz, ADD COLUMN name_key text,
    ADD COLUMN looks_for text, ADD COLUMN looks_for_at timestamptz, ADD COLUMN looks_for_key text,
    ADD COLUMN plain text, ADD COLUMN plain_at timestamptz, ADD COLUMN plain_key text,
    ADD COLUMN band text, ADD COLUMN band_at timestamptz, ADD COLUMN band_key text;
ALTER TABLE heads
    ADD COLUMN title text, ADD COLUMN title_at timestamptz, ADD COLUMN title_key text,
    ADD COLUMN blurb text, ADD COLUMN blurb_at timestamptz, ADD COLUMN blurb_key text,
    ADD COLUMN git_title text, ADD COLUMN git_title_at timestamptz, ADD COLUMN git_title_key text;
