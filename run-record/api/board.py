"""The per-repo read: a repo's open pull requests, each with the worst Check State per Band (the Repo Page)."""
from api.entries import STATES, stamp

# The Pane's names for the Rings, in the order its columns run (GLOSSARY.md, Band).
BANDS = ('every repo', 'repos like this one', 'this repo only')
# An Entry sent without a Band falls back to the Ring it was sent with.
RING_BAND = {'org': BANDS[0], 'type': BANDS[1], 'shared': BANDS[1], 'repo': BANDS[2]}
# Worst first. A Failed Check from a Ring that is not enforced is still Failed, but ranks below a
# Check that is still to give its answer, because the Merge Gate does not wait on it.
RANK = ['failed', 'broke', 'not_offered', 'queued', 'running', 'failed_report_only', 'stopped', 'passed', 'skipped']
DEFAULT_DAYS, MAX_DAYS = 14, 3650


def rank(state, report_only):
    return RANK.index('failed_report_only' if state == 'failed' and report_only else state)


def band_of(band, ring):
    return band if band in BANDS else RING_BAND.get(ring)


def worst(entries):
    """The cell for (state, report_only) pairs: the worst State, how many Checks, and whether every
    Failed one is Report Only. 'none' when no Check applies."""
    if not entries:
        return {'state': 'none', 'count': 0, 'report_only': False}
    state, report_only = min(entries, key=lambda e: rank(*e))
    failed = [r for s, r in entries if s == 'failed']
    return {'state': STATES[state] if state != 'none' else 'none', 'count': len(entries),
            'report_only': state == 'failed' and all(failed)}


def latest_heads(conn, repo, days):
    """Rows (pr, head, seen, title, git_title, activity) for the newest head of each pull request active
    within DAYS days, newest activity first. Closed pull requests are left out by board(), not here."""
    rows = conn.execute(
        'SELECT pr, head, seen, title, git_title, activity FROM ('
        '  SELECT DISTINCT ON (h.pr) h.pr, h.head, h.seen, h.title, h.git_title, a.activity FROM heads h '
        '  CROSS JOIN LATERAL (SELECT GREATEST(h.seen, max(e.queued_at), max(e.started_at), max(e.finished_at)) AS activity, '
        '                             LEAST(h.seen, min(e.queued_at), min(e.started_at), min(e.finished_at)) AS first_at '
        '                      FROM entries e WHERE (e.repo, e.pr, e.head) = (h.repo, h.pr, h.head)) a '
        '  WHERE h.repo = %s '
        # The newest head is the one CI saw last, whatever a superseded head's late Stopped events say.
        '  ORDER BY h.pr, a.first_at DESC NULLS LAST, h.head) newest '
        'WHERE activity > now() - make_interval(days => %s)', (repo, days)).fetchall()
    return sorted(rows, key=lambda r: (r[5], r[0]), reverse=True)


def head_checks(conn, repo, heads):
    """{(pr, head): [(state, report_only, band, ring, reason_code)]} for the given (pr, head) pairs."""
    out = {key: [] for key in heads}
    for pr, head, state, report_only, band, ring, code in conn.execute(
            'SELECT pr, head, state, report_only, band, ring, reason_code FROM entries '
            'WHERE repo = %s AND head = ANY(%s)', (repo, [h for _, h in heads])):
        if (pr, head) in out:
            out[(pr, head)].append((state, bool(report_only), band, ring, code))
    return out


def board(conn, repo, days=DEFAULT_DAYS):
    with conn.transaction():
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        heads = latest_heads(conn, repo, days)
        checks = head_checks(conn, repo, [(r[0], r[1]) for r in heads])
    pulls = []
    for pr, head, seen, title, git_title, activity in heads:
        entries = checks[(pr, head)]
        if entries and all(s == 'stopped' and code == 'pr_closed' for s, _, _, _, code in entries):
            continue
        placed = {band: [] for band in BANDS}
        unplaced = []
        for state, report_only, band, ring, _ in entries:
            where = band_of(band, ring)
            (placed[where] if where else unplaced).append((state, report_only))
        pull = {'pr': pr, 'head': head, 'title': title if title is not None else git_title, 'git_title': git_title,
                'seen': stamp(seen), 'active_at': stamp(activity),
                'bands': {band: worst(placed[band]) for band in BANDS}}
        if unplaced:
            pull['unplaced'] = worst(unplaced)
        pulls.append(pull)
    return {'repo': repo, 'bands': list(BANDS), 'pulls': pulls}
