"""What a head's Entries add up to: the Merge Gate answer and Time to Feedback (GLOSSARY.md)."""

# Every Check State and whether it counts against the Merge Gate. A Failed Check
# counts unless it is Report Only (see merge_gate).
COUNTS = {'queued': True, 'running': True, 'failed': True, 'broke': True, 'not_offered': True,
          'passed': False, 'skipped': False, 'stopped': False}
# States whose Check is still to give a result.
OPEN = {'queued', 'running'}


def counts(state, report_only):
    return COUNTS[state] and not (state == 'failed' and report_only)


def merge_gate(entries):
    """None for a head with no Entries: nothing recorded is not the same as nothing left counting.

    Entries are (check, state, report_only) in the order to report them.
    """
    if not entries:
        return None
    counting = [(check, state) for check, state, report_only in entries if counts(state, report_only)]
    return {'passed': not counting, 'counting': counting}


def time_to_feedback(seen, entries):
    """Seconds from Seen to the last result, once no Check is Queued or Running; otherwise None.

    The Run Record keeps no Summary Status time: the Status is set when the last
    Check has its result, so that result's time stands in for it. Entries are
    (state, finished_at).
    """
    if seen is None or not entries or any(state in OPEN for state, _ in entries):
        return None
    finished = [t for _, t in entries if t is not None]
    return (max(finished) - seen).total_seconds() if finished else None
