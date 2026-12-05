"""The per-head read: every Entry and Attempt of one pull request head commit."""
from datetime import timezone
from urllib.parse import quote

from api.gate import merge_gate, time_to_feedback

STATES = {'queued': 'Queued', 'running': 'Running', 'passed': 'Passed', 'failed': 'Failed', 'broke': 'Broke',
          'skipped': 'Skipped', 'not_offered': 'Not Offered', 'stopped': 'Stopped'}


def stamp(t):
    if t is None:
        return None
    t = t.astimezone(timezone.utc)
    return t.strftime('%Y-%m-%dT%H:%M:%S') + (f'.{t.microsecond:06d}'.rstrip('0') if t.microsecond else '') + 'Z'


def log_link(template, repo, pr, head, check, run, attempt):
    """The Overlay's template with each {name} swapped for its (URL-quoted) value; None without a template."""
    if not template:
        return None
    values = {'repo': repo, 'pr': pr, 'head': head, 'check': check, 'run': run, 'attempt': attempt}
    for name, value in values.items():
        template = template.replace('{' + name + '}', quote(str(value), safe=''))
    return template


def head_entries(conn, repo, pr, head, log_link_template=''):
    """One snapshot: a rerun committing mid-read cannot give an Entry and Attempts that disagree."""
    with conn.transaction():
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        return _read(conn, repo, pr, head, log_link_template)


def time_to_start(queued, started):
    """Seconds from Queued to Running for one Entry; None until it has started."""
    if queued is None or started is None:
        return None
    return max(0, round((started - queued).total_seconds()))


def ready_seconds(download, pull):
    """How long the host spent getting a Check ready: null when it did not say."""
    if download is None and pull is None:
        return None
    return round((download or 0) + (pull or 0), 3)


def _read(conn, repo, pr, head, log_link_template):
    row = conn.execute('SELECT seen, title, blurb, git_title FROM heads WHERE (repo, pr, head) = (%s, %s, %s)',
                       (repo, pr, head)).fetchone()
    seen, title, blurb, git_title = row if row else (None, None, None, None)
    entries = conn.execute(
        'SELECT check_name, state, ring, lane, host, report_only, reason_code, reason_text, seen, queued_at, '
        'started_at, finished_at, run, name, looks_for, plain, band FROM entries '
        'WHERE (repo, pr, head) = (%s, %s, %s) ORDER BY check_name',
        (repo, pr, head)).fetchall()
    attempts = {}
    for row in conn.execute(
            'SELECT check_name, attempt, run, outcome, queued_at, started_at, finished_at, download_seconds, pull_seconds FROM attempts '
            'WHERE (repo, pr, head) = (%s, %s, %s) ORDER BY check_name, attempt', (repo, pr, head)):
        attempts.setdefault(row[0], []).append({
            'attempt': row[1], 'run': row[2], 'outcome': row[3],
            'queued_at': stamp(row[4]), 'started_at': stamp(row[5]), 'finished_at': stamp(row[6]),
            'download_seconds': row[7], 'pull_seconds': row[8], 'ready_seconds': ready_seconds(row[7], row[8])})
    out = []
    for (check, state, ring, lane, host, report_only, code, text, e_seen, queued, started, finished, run,
         name, looks_for, plain, band) in entries:
        tries = attempts.get(check, [])
        out.append({
            'check': check, 'name': name, 'looks_for': looks_for, 'plain': plain, 'band': band,
            'state': STATES[state], 'ring': ring, 'lane': lane, 'host': host,
            'report_only': report_only, 'reason': {'code': code, 'text': text}, 'seen': stamp(e_seen),
            'queued_at': stamp(queued), 'started_at': stamp(started), 'finished_at': stamp(finished),
            'time_to_start_seconds': time_to_start(queued, started),
            'run': run, 'log_link': log_link(log_link_template, repo, pr, head, check, run, tries[-1]['attempt']) if tries else None,
            'attempts': tries})
    gate = merge_gate([(e[0], e[1], e[5]) for e in entries])
    if gate:
        gate['counting'] = [{'check': check, 'state': STATES[state]} for check, state in gate['counting']]
    # The page never shows an empty heading: without a plain title, the Git title stands in full.
    return {'repo': repo, 'pr': pr, 'head': head, 'seen': stamp(seen),
            'title': title if title is not None else git_title, 'blurb': blurb, 'git_title': git_title,
            'merge_gate': gate,
            'time_to_feedback_seconds': time_to_feedback(seen, [(e[1], e[11]) for e in entries]), 'entries': out}
