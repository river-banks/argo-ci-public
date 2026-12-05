"""Test support: a fresh database, the real service on a free port, and a small HTTP client."""
import json
import os
import sys
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import psycopg

# The service under test: this checkout's, or RUN_RECORD_SOURCE, another commit's run-record/ folder
# (for example the one the deployed image was built from), to replay the tests against that code.
RUN_RECORD = Path(os.environ.get('RUN_RECORD_SOURCE') or Path(__file__).resolve().parents[2] / 'run-record')
sys.path.insert(0, str(RUN_RECORD))

from service.app import make_server  # noqa: E402

DATABASE_URL = os.environ.get('RUN_RECORD_TEST_DATABASE_URL')
HEAD = 'a' * 40
LOG_LINK = 'https://logs.example.invalid/{run}/{check}?attempt={attempt}'


def event(type, check='lint', attempt=1, at='2026-11-06T10:00:00Z', **fields):
    """The smallest valid event: the caller overrides or adds fields."""
    body = {'type': type, 'repo': 'octo-org/octo-repo', 'pr': 7, 'head': HEAD,
            'check': check, 'run': 'run-1', 'attempt': attempt, 'at': at}
    body.update(fields)
    body.setdefault('key', f"{body['run']}/{body['check']}/{body['attempt']}/{body['type']}")
    return body


class ServiceTest(unittest.TestCase):
    """Every test gets an empty database and a service that starts on it."""

    def setUp(self):
        if not DATABASE_URL:
            self.fail('set RUN_RECORD_TEST_DATABASE_URL (tests/argo_ci_run_record/run.sh does)')
        with psycopg.connect(DATABASE_URL, autocommit=True) as conn:
            conn.execute('DROP SCHEMA public CASCADE')
            conn.execute('CREATE SCHEMA public')
            # PostgreSQL 14 and older give everyone CREATE here; 15 and newer do not, and a new schema has
            # neither. The service must not depend on which version it meets.
            conn.execute('GRANT ALL ON SCHEMA public TO PUBLIC')
        self.server = make_server(database_url=DATABASE_URL, log_link_template=LOG_LINK, port=0, access_log=False)
        self.base = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def call(self, method, path, body=None, raw=None):
        data = raw if raw is not None else (json.dumps(body).encode() if body is not None else None)
        req = urllib.request.Request(self.base + path, data=data, method=method,
                                     headers={'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b'null')
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b'null')

    def send(self, *events):
        """Posts each event, expects it accepted, and returns the last answer."""
        for e in events:
            status, answer = self.call('POST', '/v1/events', e)
            self.assertIn(status, (200, 201), answer)
        return answer

    def head(self, head=HEAD, repo='octo-org/octo-repo', pr=7):
        status, body = self.call('GET', f'/v1/entries?repo={repo}&pr={pr}&head={head}')
        self.assertEqual(status, 200, body)
        return body

    def entry(self, check='lint', **kw):
        found = [e for e in self.head(**kw)['entries'] if e['check'] == check]
        self.assertEqual(len(found), 1, found)
        return found[0]
