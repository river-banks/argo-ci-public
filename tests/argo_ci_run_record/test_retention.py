"""The read-only role and the retention prune, against a real Postgres. Rows go in through the events endpoint
and come back through the read API; the role and the prune are checked on the database they act on."""
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone

import psycopg

from support import DATABASE_URL, HEAD, RUN_RECORD, ServiceTest, event

ROLE = 'run_record_reader'


def ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%SZ')


def prune_cli(**env):
    """Runs the daily prune the way the CronJob does."""
    return subprocess.run([sys.executable, '-B', '-m', 'api.prune'], cwd=RUN_RECORD, capture_output=True, text=True,
                          env={**os.environ, 'DATABASE_URL': DATABASE_URL, **env})


class ReadOnlyRoleTests(ServiceTest):
    def as_reader(self):
        conn = psycopg.connect(DATABASE_URL, autocommit=True)
        self.addCleanup(conn.close)
        conn.execute(f'SET ROLE {ROLE}')
        return conn

    def test_it_can_select_what_the_pane_reads(self):
        self.send(event('failed'))
        conn = self.as_reader()
        for table in ('heads', 'entries', 'attempts'):
            self.assertEqual(conn.execute(f'SELECT count(*) FROM {table}').fetchone()[0], 1, table)

    def test_it_cannot_write_or_change_the_schema(self):
        self.send(event('failed'))
        conn = self.as_reader()
        statements = [
            "INSERT INTO heads (repo, pr, head) VALUES ('r', 1, 'h')",
            "UPDATE entries SET state = 'passed'",
            "DELETE FROM attempts",
            "TRUNCATE entries CASCADE",
            "DROP TABLE heads CASCADE",
            "CREATE TABLE sneaky (x int)",
        ]
        for sql in statements:
            with self.subTest(sql), self.assertRaises(psycopg.errors.InsufficientPrivilege):
                conn.execute(sql)
        self.assertEqual(self.entry()['state'], 'Failed')

    def test_it_cannot_create_a_table_even_where_public_may(self):
        conn = self.as_reader()
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            conn.execute('CREATE TABLE sneaky (x int)')
        self.assertFalse(conn.execute("SELECT has_schema_privilege('public', 'public', 'CREATE')").fetchone()[0])

    def test_it_cannot_read_the_raw_events(self):
        self.send(event('failed'))
        with self.assertRaises(psycopg.errors.InsufficientPrivilege):
            self.as_reader().execute('SELECT * FROM events')


class PruneTests(ServiceTest):
    OLD, NEW = 'b' * 40, 'c' * 40

    def checks(self, head):
        return [e['check'] for e in self.head(head=head)['entries']]

    def attempts(self, head, check='lint'):
        return [a['attempt'] for a in self.entry(check, head=head)['attempts']]

    def test_it_removes_only_rows_past_the_retention(self):
        self.send(event('passed', head=self.OLD, run='run-old', seen=ago(100), at=ago(100)),
                  event('passed', head=self.NEW, run='run-new', seen=ago(10), at=ago(10)))
        self.assertEqual(prune_cli(RETENTION_DAYS='90').returncode, 0)
        self.assertEqual(self.checks(self.OLD), [])
        self.assertEqual(self.head(head=self.OLD)['seen'], None)
        self.assertEqual(self.checks(self.NEW), ['lint'])
        self.assertEqual(self.attempts(self.NEW), [1])

    def test_a_day_inside_the_retention_stays_and_a_day_outside_goes(self):
        self.send(event('passed', head=self.OLD, run='run-1', at=ago(91)),
                  event('passed', head=self.NEW, run='run-2', at=ago(89)))
        prune_cli(RETENTION_DAYS='90')
        self.assertEqual((self.checks(self.OLD), self.checks(self.NEW)), ([], ['lint']))

    def test_the_retention_is_the_overlays_and_defaults_to_90_days(self):
        self.send(event('passed', head=self.OLD, run='run-1', at=ago(40)))
        prune_cli()
        self.assertEqual(self.checks(self.OLD), ['lint'])
        prune_cli(RETENTION_DAYS='30')
        self.assertEqual(self.checks(self.OLD), [])

    def test_a_rerun_keeps_its_entry_and_loses_only_the_attempt_past_the_retention(self):
        self.send(event('failed', run='run-1', attempt=1, at=ago(100)),
                  event('passed', run='run-2', attempt=2, at=ago(5)))
        prune_cli(RETENTION_DAYS='90')
        self.assertEqual(self.attempts(HEAD), [2])
        self.assertEqual(self.entry()['state'], 'Passed')

    def test_a_head_keeps_its_recent_entries_and_loses_the_old_ones(self):
        self.send(event('passed', check='old', run='run-1', at=ago(120)),
                  event('passed', check='new', run='run-2', at=ago(2)))
        prune_cli(RETENTION_DAYS='90')
        self.assertEqual(self.checks(HEAD), ['new'])

    def test_it_forgets_old_event_keys_and_keeps_recent_ones(self):
        old = event('passed', head=self.OLD, run='run-1', at=ago(100))
        new = event('passed', head=self.NEW, run='run-2', at=ago(1))
        self.send(old, new)
        with psycopg.connect(DATABASE_URL) as conn:
            conn.execute("UPDATE events SET received_at = now() - interval '100 days' WHERE key = %s", (old['key'],))
        prune_cli(RETENTION_DAYS='90')
        self.assertEqual(self.call('POST', '/v1/events', new)[1], {'status': 'duplicate'})
        self.assertEqual(self.call('POST', '/v1/events', old)[1], {'status': 'recorded'})

    def test_running_it_twice_changes_nothing_more(self):
        self.send(event('passed', head=self.OLD, run='run-1', at=ago(100)),
                  event('passed', head=self.NEW, run='run-2', at=ago(1)))
        prune_cli()
        before = self.head(head=self.NEW)
        self.assertEqual(prune_cli().returncode, 0)
        self.assertEqual(self.head(head=self.NEW), before)

    def test_a_bad_retention_is_refused_and_deletes_nothing(self):
        self.send(event('passed', at=ago(500)))
        for value in ('0', '-3', 'soon', '1.5', ''):
            with self.subTest(value):
                done = prune_cli(RETENTION_DAYS=value)
                self.assertNotEqual(done.returncode, 0)
                self.assertIn('RETENTION_DAYS', done.stderr)
        self.assertEqual(self.checks(HEAD), ['lint'])
