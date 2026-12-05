-- How long the host spent getting a Check ready before it ran, as its Agent
-- measured it (spec #665): downloading the source, and pulling images. Both
-- are seconds, set by the Attempt's result; null when the host did not say
-- (the cluster lanes do not send them).
ALTER TABLE attempts
    ADD COLUMN download_seconds double precision,
    ADD COLUMN pull_seconds double precision;
