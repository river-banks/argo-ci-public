"""The daily prune: deletes what is older than the Overlay's retention (RETENTION_DAYS, 90 by default).

  python -m api.prune        reads DATABASE_URL and RETENTION_DAYS from the environment

A row is past the retention when its newest time is. An Entry and an Attempt
take their newest of queued, started and finished; an event, when it was
received. A head goes once it has no Entries left and its Seen is past too.
"""
import os
import sys

import psycopg

DEFAULT_DAYS = 90

NEWEST = 'greatest(queued_at, started_at, finished_at)'
CUTOFF = 'now() - make_interval(days => %s)'

STEPS = (
    ('entries', f'DELETE FROM entries WHERE {NEWEST} < {CUTOFF}'),
    ('attempts', f'DELETE FROM attempts WHERE {NEWEST} < {CUTOFF}'),
    ('heads', 'DELETE FROM heads h WHERE NOT EXISTS '
              '(SELECT FROM entries e WHERE (e.repo, e.pr, e.head) = (h.repo, h.pr, h.head)) '
              f"AND coalesce(seen, '-infinity') < {CUTOFF}"),
    ('events', f'DELETE FROM events WHERE received_at < {CUTOFF}'),
)


def prune(conn, days):
    """One transaction. Returns how many rows of each kind went."""
    with conn.transaction():
        return {name: conn.execute(sql, (days,)).rowcount for name, sql in STEPS}


def retention_days(value):
    if not (value.isascii() and value.isdigit()) or int(value) < 1:
        raise ValueError(f'RETENTION_DAYS must be a whole number of days, 1 or more (got {value!r})')
    return int(value)


def main():
    try:
        days = retention_days(os.environ.get('RETENTION_DAYS', str(DEFAULT_DAYS)))
    except ValueError as err:
        sys.exit(str(err))
    with psycopg.connect(os.environ['DATABASE_URL']) as conn:
        removed = prune(conn, days)
    print(f'pruned rows older than {days} days: ' + ', '.join(f'{n} {kind}' for kind, n in removed.items()), flush=True)


if __name__ == '__main__':
    main()
