"""Applies the schema: every .sql file in migrations/ once each, in file-name order, then every .sql
file in sql/ on every start. The sql/ files depend on what the Install has made outside the
database's own tables (a role), so they are idempotent and run again until it exists."""
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parent.parent
FOLDERS = ('migrations', 'sql')
LOCK = 6322001


def files():
    return [f for folder in FOLDERS for f in sorted((ROOT / folder).glob('*.sql'))]


def migrate(database_url):
    """Safe to run from every replica at once: they take turns on an advisory lock."""
    with psycopg.connect(database_url) as conn:
        conn.execute('SELECT pg_advisory_xact_lock(%s)', (LOCK,))
        conn.execute('CREATE TABLE IF NOT EXISTS schema_migrations '
                     '(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())')
        done = {row[0] for row in conn.execute('SELECT name FROM schema_migrations')}
        for f in files():
            name = f'{f.parent.name}/{f.name}'
            if f.parent.name == 'sql':
                conn.execute(f.read_text())
            elif name not in done:
                conn.execute(f.read_text())
                conn.execute('INSERT INTO schema_migrations (name) VALUES (%s)', (name,))
