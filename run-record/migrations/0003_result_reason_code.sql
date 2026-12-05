-- Why an Attempt ended without a result of its own: the Skip Reason of a Skipped
-- Check, the reason of a Not Offered one, the cause of a Stopped one.
ALTER TABLE attempts ADD COLUMN result_reason_code text;
