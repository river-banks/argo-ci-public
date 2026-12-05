"""The Repos and Rings read: the estate job's snapshot joined with what ran on each repo's last pull request."""
from datetime import datetime

from psycopg.types.json import Jsonb

from api.board import BANDS, band_of, head_checks, latest_heads
from api.entries import stamp

RINGS = ('org', 'type', 'repo')
TYPE_SOURCES = ('detected', 'ci-type')
UNWATCHED_REASONS = ('archived', 'no_checks', 'throwaway', 'not_visible')
NO_TYPE = 'no type, none apply'
MAX_REPOS, MAX_NAMES = 5000, 500


class Invalid(ValueError):
    pass


def _text(value, what, limit=256):
    if not isinstance(value, str) or not value or len(value) > limit or '\x00' in value:
        raise Invalid(f'{what} must be a non-empty string of at most {limit} characters, without NUL')
    return value


def _names(value, what):
    if not isinstance(value, list) or len(value) > MAX_NAMES:
        raise Invalid(f'{what} must be a list of at most {MAX_NAMES} names')
    return [_text(v, what, 128) for v in value]


def _repo(row):
    if not isinstance(row, dict):
        raise Invalid('each repo must be an object')
    unknown = sorted(set(row) - {'repo', 'watched', 'reason', 'types', 'type_source', 'rings'})
    if unknown:
        raise Invalid(f'unknown repo field: {", ".join(unknown)}')
    name = _text(row.get('repo'), 'repo', 512)
    if not isinstance(row.get('watched'), bool):
        raise Invalid(f'{name}: watched must be true or false')
    if not row['watched']:
        if row.get('reason') not in UNWATCHED_REASONS:
            raise Invalid(f'{name}: an unwatched repo needs a reason, one of {", ".join(UNWATCHED_REASONS)}')
        return {'repo': name, 'watched': False, 'reason': row['reason']}
    if row.get('type_source') not in TYPE_SOURCES + (None,):
        raise Invalid(f'{name}: type_source must be one of {", ".join(TYPE_SOURCES)}')
    rings = row.get('rings')
    if not isinstance(rings, dict) or set(rings) != set(RINGS):
        raise Invalid(f'{name}: rings must hold exactly {", ".join(RINGS)}')
    return {'repo': name, 'watched': True, 'types': _names(row.get('types', []), 'types'),
            'type_source': row.get('type_source'), 'rings': {r: _names(rings[r], f'rings.{r}') for r in RINGS}}


def parse(body):
    """Checks a snapshot against the contract (README.md) and returns (taken_at, rows)."""
    if not isinstance(body, dict):
        raise Invalid('the body must be a JSON object')
    unknown = sorted(set(body) - {'at', 'repos'})
    if unknown:
        raise Invalid(f'unknown field: {", ".join(unknown)}')
    try:
        at = datetime.fromisoformat(body['at']) if isinstance(body.get('at'), str) else None
    except ValueError:
        at = None
    if at is None or at.tzinfo is None:
        raise Invalid('at must be a time with a zone, such as 2026-11-08T07:00:00Z')
    repos = body.get('repos')
    if not isinstance(repos, list) or not repos or len(repos) > MAX_REPOS:
        raise Invalid(f'repos must be a list of 1 to {MAX_REPOS} repos')
    rows = [_repo(r) for r in repos]
    names = [r['repo'].lower() for r in rows]
    if len(set(names)) != len(names):
        raise Invalid('a repo appears twice')
    return at, rows


def save(conn, at, rows):
    """Keeps the snapshot with the latest time; a late older one changes nothing. True if it was kept."""
    with conn.transaction():
        return bool(conn.execute(
            'INSERT INTO repo_snapshot (taken_at, body) VALUES (%s, %s) ON CONFLICT (only_row) DO UPDATE '
            'SET taken_at = EXCLUDED.taken_at, body = EXCLUDED.body WHERE repo_snapshot.taken_at <= EXCLUDED.taken_at',
            (at, Jsonb(rows))).rowcount)


def _cell(applies, entries, band, types):
    """One Ring Cell: the Checks that apply, how many ran on the last pull request (any State but Queued
    and Skipped) and how many of those were Report Only."""
    ran = [(s, r) for s, r in entries if s not in ('queued', 'skipped')]
    return {'applies': len(applies), 'ran': len(ran), 'report_only': sum(1 for s, r in ran if s == 'failed' and r),
            'checks': applies, 'note': NO_TYPE if band == BANDS[1] and not types else None}


def table(conn):
    with conn.transaction():
        conn.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY')
        snap = conn.execute('SELECT taken_at, body FROM repo_snapshot').fetchone()
        if snap is None:
            return {'taken_at': None, 'bands': list(BANDS), 'repos': [], 'unwatched': []}
        taken_at, rows = snap
        watched = [r for r in rows if r['watched']]
        last = {}
        for repo in {r['repo'] for r in watched}:
            heads = latest_heads(conn, repo, 3650)[:1]
            if heads:
                key = (heads[0][0], heads[0][1])
                last[repo] = [(s, r, band_of(b, ring)) for s, r, b, ring, _ in head_checks(conn, repo, [key])[key]]
    out = []
    for r in sorted(watched, key=lambda r: r['repo'].lower()):
        entries = last.get(r['repo'], [])
        cells = {band: _cell(r['rings'][ring], [(s, rep) for s, rep, b in entries if b == band], band, r['types'])
                 for ring, band in (('org', BANDS[0]), ('type', BANDS[1]), ('repo', BANDS[2]))}
        out.append({'repo': r['repo'], 'types': r['types'], 'type_source': r['type_source'], 'cells': cells})
    unwatched = sorted(({'repo': r['repo'], 'reason': r['reason']} for r in rows if not r['watched']),
                       key=lambda r: r['repo'].lower())
    return {'taken_at': stamp(taken_at), 'bands': list(BANDS), 'repos': out, 'unwatched': unwatched}
