"""record.sh's record_event: sends an event to the Run Record service, or nothing; never fails its caller."""
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'engine/scripts.yaml'
RECORD = yaml.safe_load(SCRIPTS.read_text())['data']['record.sh']
HEAD = 'a' * 40
FIELDS = ['repo=octo-org/octo-repo', 'pr=7', f'head={HEAD}', 'check=lint', 'run=run-1', 'attempt=1',
          'at=2026-11-06T10:00:00Z']


class Receiver:
    """A stub Run Record: answers each request with the next of `answers` (the last repeats) and keeps what it got."""

    def __init__(self, answers=(201,)):
        self.answers, self.requests = list(answers), []
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                receiver.requests.append((self.path, self.headers.get('Content-Type'), json.loads(body)))
                n = min(len(receiver.requests), len(receiver.answers)) - 1
                self.send_response(receiver.answers[n])
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'{}')

            def log_message(self, *args):
                pass

        self.server = HTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def run_step(url, send, *event, extra='', env=None):
    """Runs a step the way the Engine's do (`set -eu`), sourcing record.sh and sending one event, then `echo after`."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'record.sh').write_text(RECORD)
        settings = {'RECORD_URL': url, 'RECORD_RETRY_DELAY': '0', 'RECORD_FAILURES_FILE': str(tmp / 'failures'),
                    'PATH': '/usr/bin:/bin'}
        if send is not None:
            settings['RECORD_SEND'] = send
        settings.update(env or {})
        script = f'set -eu\n. {tmp}/record.sh\n{extra}\nrecord_event "$@"\necho after\n'
        r = subprocess.run(['sh', '-c', script, 'sh', *event], capture_output=True, text=True, env=settings, timeout=60)
        failures = int((tmp / 'failures').read_text()) if (tmp / 'failures').exists() else 0
        return r, failures


class SendingOffTests(unittest.TestCase):
    def test_off_by_default_makes_no_call(self):
        rx = Receiver()
        self.addCleanup(rx.close)
        r, failures = run_step(rx.url, None, 'queued', *FIELDS)
        self.assertEqual((r.returncode, r.stdout.strip(), rx.requests, failures), (0, 'after', [], 0))

    def test_anything_but_1_is_off(self):
        rx = Receiver()
        self.addCleanup(rx.close)
        for value in ('0', '', 'true', 'on'):
            with self.subTest(value=value):
                r, failures = run_step(rx.url, value, 'queued', *FIELDS)
                self.assertEqual((r.returncode, rx.requests, failures), (0, [], 0))

    def test_off_makes_no_call_even_with_nothing_to_call(self):
        r, failures = run_step('', '0', 'queued', *FIELDS)
        self.assertEqual((r.returncode, r.stderr, failures), (0, '', 0))


class EventBodyTests(unittest.TestCase):
    def setUp(self):
        self.rx = Receiver()
        self.addCleanup(self.rx.close)

    def test_sends_the_event_as_json_to_the_events_endpoint(self):
        r, failures = run_step(self.rx.url, '1', 'queued', *FIELDS, 'lane=plain', 'reason_code=no_run_slot',
                               'reason_text=2 of 2 "slots" busy')
        self.assertEqual((r.returncode, r.stdout.strip(), failures), (0, 'after', 0))
        [(path, content_type, body)] = self.rx.requests
        self.assertEqual((path, content_type), ('/v1/events', 'application/json'))
        self.assertEqual(body, {
            'key': 'run-1/lint/1/queued', 'type': 'queued', 'repo': 'octo-org/octo-repo', 'pr': 7, 'head': HEAD,
            'check': 'lint', 'run': 'run-1', 'attempt': 1, 'at': '2026-11-06T10:00:00Z', 'lane': 'plain',
            'reason_code': 'no_run_slot', 'reason_text': '2 of 2 "slots" busy'})

    def test_report_only_goes_as_a_boolean(self):
        run_step(self.rx.url, '1', 'failed', *FIELDS, 'report_only=true')
        self.assertIs(self.rx.requests[0][2]['report_only'], True)

    def test_the_time_defaults_to_now(self):
        run_step(self.rx.url, '1', 'running', *[f for f in FIELDS if not f.startswith('at=')])
        self.assertRegex(self.rx.requests[0][2]['at'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')

    def test_a_value_with_a_newline_or_an_equals_sign_arrives_intact(self):
        run_step(self.rx.url, '1', 'failed', *FIELDS, 'reason_text=a=b\nc')
        self.assertEqual(self.rx.requests[0][2]['reason_text'], 'a=b\nc')

    def test_the_key_is_run_check_attempt_and_type(self):
        run_step(self.rx.url, '1', 'passed', *[f for f in FIELDS if not f.startswith(('run=', 'attempt='))], 'run=r9', 'attempt=3')
        self.assertEqual(self.rx.requests[0][2]['key'], 'r9/lint/3/passed')


class FailureTests(unittest.TestCase):
    def test_receiver_down_the_step_still_exits_0_and_the_failure_is_counted(self):
        r, failures = run_step('http://127.0.0.1:1', '1', 'queued', *FIELDS, env={'RECORD_ATTEMPTS': '2'})
        self.assertEqual((r.returncode, r.stdout.strip(), failures), (0, 'after', 1))
        self.assertIn('run-record', r.stderr)

    def test_the_count_rises_by_one_per_lost_event(self):
        r, failures = run_step('http://127.0.0.1:1', '1', 'queued', *FIELDS,
                               extra='record_event running ' + ' '.join(FIELDS), env={'RECORD_ATTEMPTS': '1'})
        self.assertEqual((r.returncode, failures), (0, 2))

    def test_a_retry_sends_the_same_key_and_body(self):
        rx = Receiver([503, 503, 201])
        self.addCleanup(rx.close)
        r, failures = run_step(rx.url, '1', 'passed', *FIELDS, env={'RECORD_ATTEMPTS': '3'})
        self.assertEqual((r.returncode, failures, len(rx.requests)), (0, 0, 3))
        self.assertEqual(len({json.dumps(b, sort_keys=True) for _, _, b in rx.requests}), 1)
        self.assertEqual(rx.requests[0][2]['key'], 'run-1/lint/1/passed')

    def test_gives_up_after_the_attempts_and_counts_one_failure(self):
        rx = Receiver([500])
        self.addCleanup(rx.close)
        r, failures = run_step(rx.url, '1', 'passed', *FIELDS, env={'RECORD_ATTEMPTS': '3'})
        self.assertEqual((r.returncode, failures, len(rx.requests)), (0, 1, 3))

    def test_a_refused_event_is_not_retried_but_is_counted(self):
        rx = Receiver([400])
        self.addCleanup(rx.close)
        r, failures = run_step(rx.url, '1', 'passed', *FIELDS, env={'RECORD_ATTEMPTS': '3'})
        self.assertEqual((r.returncode, failures, len(rx.requests)), (0, 1, 1))

    def test_a_duplicate_answer_is_a_success(self):
        rx = Receiver([200])
        self.addCleanup(rx.close)
        r, failures = run_step(rx.url, '1', 'passed', *FIELDS)
        self.assertEqual((r.returncode, failures, len(rx.requests)), (0, 0, 1))

    def test_sending_on_with_no_url_is_a_counted_failure_not_a_crash(self):
        r, failures = run_step('', '1', 'passed', *FIELDS)
        self.assertEqual((r.returncode, r.stdout.strip(), failures), (0, 'after', 1))

    def test_a_receiver_that_hangs_costs_a_bounded_time(self):
        hung = Receiver()
        hung.server.shutdown()  # listening socket still accepts, nothing answers
        self.addCleanup(hung.server.server_close)
        r, failures = run_step(hung.url, '1', 'passed', *FIELDS, env={'RECORD_ATTEMPTS': '1', 'RECORD_TIMEOUT': '1'})
        self.assertEqual((r.returncode, failures), (0, 1))


if __name__ == '__main__':
    unittest.main()
