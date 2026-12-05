"""The event contract and how an event changes the record.

An Entry is a pure function of the events received, whatever their order:
each Attempt keeps the furthest state reached (queued, then running, then one
result), the earliest queued and started times, and the first result to
arrive; the Entry copies its latest Attempt, and takes ring, lane, host,
report_only and its words (name, looks_for, plain, band) from the latest
event that carries each. The head takes its title, blurb and git_title the
same way. A replayed event (same key) is dropped before it reaches any of that.
"""
from dataclasses import dataclass, field
from datetime import datetime, timezone
import re

from psycopg.types.json import Jsonb

RANK = {'queued': 1, 'running': 2, 'passed': 3, 'failed': 3, 'broke': 3, 'skipped': 3, 'not_offered': 3, 'stopped': 3}
RESULTS = ('passed', 'failed', 'broke')
QUEUED_REASONS = ('poller_pending', 'no_run_slot', 'no_vm_slot', 'agent_unclaimed')
# The glossary's Skip Reasons, Not Offered reasons, and why a Check was Stopped.
SKIP_REASONS = ('no_changed_file', 'lane_off_report_only', 'no_check_of_type', 'covered_by_repo_check')
NOT_OFFERED_REASONS = ('fork_pr', 'past_first_100', 'repo_not_watched')
STOP_REASONS = ('newer_commit', 'pr_closed', 'hung', 'preempted', 'quarantined', 'pod_fault')
# The reason codes each type may carry. Skipped, Not Offered and Stopped must
# carry one; Queued may.
REASONS = {'queued': QUEUED_REASONS, 'skipped': SKIP_REASONS, 'not_offered': NOT_OFFERED_REASONS, 'stopped': STOP_REASONS}
REASON_REQUIRED = ('skipped', 'not_offered', 'stopped')
REQUIRED = ('key', 'type', 'repo', 'pr', 'head', 'check', 'run', 'attempt', 'at')
OPTIONAL = ('ring', 'lane', 'host', 'seen', 'report_only', 'reason_code', 'reason_text',
            'name', 'looks_for', 'plain', 'band', 'title', 'blurb', 'git_title', 'download_seconds', 'pull_seconds')
# The Band names the Pane shows for a Ring (GLOSSARY.md, Band).
BANDS = ('every repo', 'repos like this one', 'this repo only')
# The words of a Check (on the Entry) and of a pull request (on the head), with
# the most characters each may hold. An empty string is the same as leaving
# the field out: the sender has no words for it.
WORDS = {'name': 128, 'looks_for': 512, 'plain': 4096, 'band': 32}
TITLES = {'title': 512, 'blurb': 4096, 'git_title': 512}


MAX_NUMBER = 2**31 - 1
# The most seconds a getting-ready time may hold (a day).
MAX_SECONDS = 86400
EARLIEST = datetime(2000, 1, 1, tzinfo=timezone.utc)
LATEST = datetime(2100, 1, 1, tzinfo=timezone.utc)
# Entry fields set by the latest event that carries them (by its time, then its key).
PLACED = ('ring', 'lane', 'host', 'report_only', 'name', 'looks_for', 'plain', 'band')
# Head fields set the same way.
HEAD_PLACED = ('title', 'blurb', 'git_title')


class Invalid(ValueError):
    pass


@dataclass(frozen=True)
class Event:
    key: str
    type: str
    repo: str
    pr: int
    head: str
    check: str
    run: str
    attempt: int
    at: datetime
    ring: str | None = None
    lane: str | None = None
    host: str | None = None
    seen: datetime | None = None
    report_only: bool | None = None
    reason_code: str | None = None
    reason_text: str | None = None
    name: str | None = None
    looks_for: str | None = None
    plain: str | None = None
    band: str | None = None
    title: str | None = None
    blurb: str | None = None
    git_title: str | None = None
    download_seconds: float | None = None
    pull_seconds: float | None = None
    body: dict = field(default_factory=dict, compare=False)


def _text(body, name, limit=256):
    value = body.get(name)
    if value is None:
        return None
    if not isinstance(value, str) or not value or len(value) > limit or '\x00' in value:
        raise Invalid(f'{name} must be a non-empty string of at most {limit} characters, without NUL')
    return value


def _words(body, limits):
    """The word fields present and non-empty, each checked; an empty string counts as absent."""
    out = {}
    for name, limit in limits.items():
        if body.get(name) == '':
            continue
        out[name] = _text(body, name, limit)
    return out


def _number(body, name):
    value = body[name]
    if type(value) is not int or not 1 <= value <= MAX_NUMBER:
        raise Invalid(f'{name} must be a whole number from 1 to {MAX_NUMBER}')
    return value


def _seconds(body, name):
    """A time the host measured: a number from 0 to a day, or absent."""
    value = body.get(name)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= MAX_SECONDS:
        raise Invalid(f'{name} must be a number of seconds from 0 to {MAX_SECONDS}')
    return float(value)


def _time(body, name, required=False):
    value = body.get(name)
    if value is None and not required:
        return None
    try:
        parsed = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        parsed = None
    if parsed is None or parsed.tzinfo is None:
        raise Invalid(f'{name} must be a time with a zone, such as 2026-11-06T10:00:00Z')
    try:
        in_range = EARLIEST <= parsed <= LATEST
    except OverflowError:
        in_range = False
    if not in_range:
        raise Invalid(f'{name} must be between the years 2000 and 2100')
    return parsed


def parse(body):
    """Checks an event against the contract (README.md) and returns it."""
    if not isinstance(body, dict):
        raise Invalid('the body must be a JSON object')
    for name in REQUIRED:
        if name not in body:
            raise Invalid(f'{name} is required')
    unknown = sorted(set(body) - set(REQUIRED) - set(OPTIONAL))
    if unknown:
        raise Invalid(f'unknown field: {", ".join(unknown)}')
    if body['type'] not in RANK:
        raise Invalid(f'type must be one of {", ".join(RANK)}')
    for name in ('repo', 'check', 'run', 'key'):
        _text(body, name, 512)
        if body.get(name) is None:
            raise Invalid(f'{name} is required')
    if not isinstance(body['head'], str) or not re.fullmatch(r'[0-9a-f]{40}', body['head']):
        raise Invalid('head must be a full lowercase commit hash')
    pr, attempt = _number(body, 'pr'), _number(body, 'attempt')
    if body['key'] != f"{body['run']}/{body['check']}/{attempt}/{body['type']}":
        raise Invalid('key must be <run>/<check>/<attempt>/<type>')
    at = _time(body, 'at', required=True)
    code = _text(body, 'reason_code', 64)
    allowed = REASONS.get(body['type'], ())
    if code is None and body['type'] in REASON_REQUIRED:
        raise Invalid(f'a {body["type"]} event needs a reason_code, one of {", ".join(allowed)}')
    if code is not None and code not in allowed:
        raise Invalid(f'reason_code for a {body["type"]} event must be one of {", ".join(allowed) or "none (this type has none)"}')
    report_only = body.get('report_only')
    if report_only is not None and not isinstance(report_only, bool):
        raise Invalid('report_only must be true or false')
    words = dict(_words(body, WORDS), **_words(body, TITLES))
    if words.get('band') is not None and words['band'] not in BANDS:
        raise Invalid(f'band must be one of {", ".join(BANDS)}')
    return Event(
        key=body['key'], type=body['type'], repo=body['repo'], pr=pr, head=body['head'], check=body['check'],
        run=body['run'], attempt=attempt, at=at, ring=_text(body, 'ring', 64), lane=_text(body, 'lane', 64),
        host=_text(body, 'host', 128), seen=_time(body, 'seen'), report_only=report_only,
        reason_code=code, reason_text=_text(body, 'reason_text', 1024),
        download_seconds=_seconds(body, 'download_seconds'), pull_seconds=_seconds(body, 'pull_seconds'),
        body=body, **words)


def _earliest(old, new):
    return new if old is None or new < old else old


def apply(conn, e):
    """Records the event in one transaction. False if its key was already applied."""
    with conn.transaction():
        # One writer per head at a time, so rows below never race on creation.
        conn.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (f'{e.repo}#{e.pr}#{e.head}',))
        fresh = conn.execute('INSERT INTO events (key, body) VALUES (%s, %s) ON CONFLICT DO NOTHING',
                             (e.key, Jsonb(e.body))).rowcount
        if not fresh:
            return False
        _record_head(conn, e)
        _record_entry(conn, e)
        _record_attempt(conn, e)
        _refresh_entry(conn, e)
    return True


def _place(conn, table, where, fields, e):
    """Sets each of FIELDS from E when E is the latest event carrying it (its time, then its key),
    so the order events arrive in does not matter."""
    values = {f: getattr(e, f) for f in fields}
    if all(v is None for v in values.values()):
        return
    sets = []
    for f in fields:
        v = f'%({f})s::{"boolean" if f == "report_only" else "text"}'
        newer = f'{v} IS NOT NULL AND ({f}_at IS NULL OR (%(at)s::timestamptz, %(key)s::text) > ({f}_at, {f}_key))'
        sets += [f'{f} = CASE WHEN {newer} THEN {v} ELSE {f} END',
                 f'{f}_at = CASE WHEN {newer} THEN %(at)s ELSE {f}_at END',
                 f'{f}_key = CASE WHEN {newer} THEN %(key)s ELSE {f}_key END']
    conn.execute(f'UPDATE {table} SET {", ".join(sets)} WHERE {where}',
                 dict(values, at=e.at, key=e.key, r=e.repo, p=e.pr, h=e.head, c=e.check))


def _record_head(conn, e):
    conn.execute('INSERT INTO heads (repo, pr, head) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING', (e.repo, e.pr, e.head))
    _place(conn, 'heads', '(repo, pr, head) = (%(r)s, %(p)s, %(h)s)', HEAD_PLACED, e)
    if e.seen is not None:
        seen = conn.execute('UPDATE heads SET seen = LEAST(seen, %s) WHERE (repo, pr, head) = (%s, %s, %s) RETURNING seen',
                            (e.seen, e.repo, e.pr, e.head)).fetchone()[0]
        conn.execute('UPDATE entries SET seen = %s WHERE (repo, pr, head) = (%s, %s, %s)', (seen, e.repo, e.pr, e.head))


def _record_entry(conn, e):
    conn.execute(
        'INSERT INTO entries (repo, pr, head, check_name, state, run, seen) '
        'VALUES (%(r)s, %(p)s, %(h)s, %(c)s, %(t)s, %(run)s, (SELECT seen FROM heads WHERE (repo, pr, head) = (%(r)s, %(p)s, %(h)s))) '
        'ON CONFLICT DO NOTHING',
        {'r': e.repo, 'p': e.pr, 'h': e.head, 'c': e.check, 't': e.type, 'run': e.run})
    _place(conn, 'entries', '(repo, pr, head, check_name) = (%(r)s, %(p)s, %(h)s, %(c)s)', PLACED, e)


def _record_attempt(conn, e):
    key = {'r': e.repo, 'p': e.pr, 'h': e.head, 'c': e.check, 'a': e.attempt}
    conn.execute('INSERT INTO attempts (repo, pr, head, check_name, attempt, run, state) '
                 'VALUES (%(r)s, %(p)s, %(h)s, %(c)s, %(a)s, %(run)s, %(t)s) ON CONFLICT DO NOTHING',
                 dict(key, run=e.run, t=e.type))
    row = conn.execute('SELECT state, outcome, queued_at, started_at, queued_reason_code, queued_reason_text FROM attempts '
                       'WHERE (repo, pr, head, check_name, attempt) = (%(r)s, %(p)s, %(h)s, %(c)s, %(a)s)', key).fetchone()
    state, outcome, queued_at, started_at, reason_code, reason_text = row
    changes = {}
    if RANK[e.type] > RANK[state]:
        changes['state'] = e.type
    if e.type == 'queued':
        if queued_at is None or e.at < queued_at:
            changes.update(queued_at=e.at, queued_reason_code=e.reason_code, queued_reason_text=e.reason_text)
    elif e.type == 'running':
        changes['started_at'] = _earliest(started_at, e.at)
    elif outcome is None:
        changes.update(state=e.type, outcome=e.type, finished_at=e.at, result_text=e.reason_text, result_reason_code=e.reason_code,
                       download_seconds=e.download_seconds, pull_seconds=e.pull_seconds)
    if changes:
        sets = ', '.join(f'{k} = %({k})s' for k in changes)
        conn.execute(f'UPDATE attempts SET {sets} WHERE (repo, pr, head, check_name, attempt) = (%(r)s, %(p)s, %(h)s, %(c)s, %(a)s)',
                     dict(key, **changes))


def _refresh_entry(conn, e):
    """Copies the latest Attempt's State, run, times and reason onto the Entry."""
    conn.execute(
        'UPDATE entries SET state = a.state, run = a.run, queued_at = a.queued_at, started_at = a.started_at, '
        'finished_at = a.finished_at, '
        "reason_code = CASE WHEN a.state = 'queued' THEN a.queued_reason_code ELSE a.result_reason_code END, "
        "reason_text = CASE WHEN a.state = 'queued' THEN a.queued_reason_text ELSE a.result_text END "
        'FROM (SELECT * FROM attempts WHERE (repo, pr, head, check_name) = (%(r)s, %(p)s, %(h)s, %(c)s) '
        'ORDER BY attempt DESC LIMIT 1) a '
        'WHERE (entries.repo, entries.pr, entries.head, entries.check_name) = (%(r)s, %(p)s, %(h)s, %(c)s)',
        {'r': e.repo, 'p': e.pr, 'h': e.head, 'c': e.check})
