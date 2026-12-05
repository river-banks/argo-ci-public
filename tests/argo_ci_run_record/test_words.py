"""The words the Pane shows, over HTTP against a real Postgres: a Check's name, looks-for, plain and
Band on the Entry; a pull request's title, blurb and Git title on the head; Time to Start; the Pane folder."""
import tempfile
import threading
from pathlib import Path

from support import DATABASE_URL, LOG_LINK, ServiceTest, event

WORDS = {'name': 'Secret scan', 'looks_for': 'Keys, tokens and passwords committed by mistake.',
         'plain': 'Reads every changed file for anything that looks like a credential.', 'band': 'every repo'}


class CheckWordsTests(ServiceTest):
    def test_the_words_and_band_land_on_the_entry_and_read_back(self):
        self.send(event('queued', **WORDS))
        e = self.entry()
        self.assertEqual({k: e[k] for k in WORDS}, WORDS)

    def test_a_check_without_words_reads_back_null_so_the_page_can_say_no_description_yet(self):
        self.send(event('queued'))
        e = self.entry()
        self.assertEqual((e['name'], e['looks_for'], e['plain'], e['band']), (None, None, None, None))

    def test_an_empty_string_is_the_same_as_leaving_the_field_out(self):
        self.send(event('queued', name='', looks_for='', plain='', band=''))
        self.assertEqual(self.entry()['name'], None)
        self.send(event('running', name='Secret scan', at='2026-11-06T10:01:00Z'))
        self.send(event('passed', name='', at='2026-11-06T10:02:00Z'))
        self.assertEqual(self.entry()['name'], 'Secret scan')

    def test_the_latest_event_carrying_a_word_wins_whatever_order_events_arrive_in(self):
        self.send(event('passed', name='New name', at='2026-11-06T10:05:00Z'),
                  event('queued', name='Old name', band='this repo only', at='2026-11-06T10:00:00Z'))
        e = self.entry()
        self.assertEqual((e['name'], e['band']), ('New name', 'this repo only'))

    def test_a_band_must_be_one_of_the_three_names(self):
        status, body = self.call('POST', '/v1/events', event('queued', band='org'))
        self.assertEqual(status, 400, body)
        self.assertIn('band must be one of', body['error'])

    def test_a_word_too_long_or_with_a_nul_is_refused(self):
        self.assertEqual(self.call('POST', '/v1/events', event('queued', name='x' * 129))[0], 400)
        self.assertEqual(self.call('POST', '/v1/events', event('queued', plain='a\x00b'))[0], 400)


class TitleTests(ServiceTest):
    def test_the_title_blurb_and_git_title_land_on_the_head(self):
        self.send(event('queued', seen='2026-11-06T09:59:00Z', title='Let the apply job reach the API server',
                        blurb='Cilium blocked it after the last upgrade.', git_title='app: netpol for apply job'))
        h = self.head()
        self.assertEqual((h['title'], h['blurb'], h['git_title']),
                         ('Let the apply job reach the API server', 'Cilium blocked it after the last upgrade.',
                          'app: netpol for apply job'))

    def test_without_a_plain_title_the_git_title_stands_in_full_so_the_page_never_shows_an_empty_heading(self):
        self.send(event('queued', git_title='app: netpol for apply job'))
        h = self.head()
        self.assertEqual((h['title'], h['blurb'], h['git_title']),
                         ('app: netpol for apply job', None, 'app: netpol for apply job'))

    def test_a_head_with_no_words_at_all_reads_back_null(self):
        self.send(event('queued'))
        h = self.head()
        self.assertEqual((h['title'], h['blurb'], h['git_title']), (None, None, None))

    def test_the_latest_event_wins_and_one_check_s_event_sets_the_head_for_every_check(self):
        self.send(event('queued', check='b', title='Second', at='2026-11-06T10:05:00Z'),
                  event('queued', check='a', title='First', at='2026-11-06T10:00:00Z'))
        self.assertEqual(self.head()['title'], 'Second')


class TimeToStartTests(ServiceTest):
    def test_it_is_queued_to_running_per_entry(self):
        self.send(event('queued', at='2026-11-06T10:00:00Z'), event('running', at='2026-11-06T10:02:41Z'))
        self.assertEqual(self.entry()['time_to_start_seconds'], 161)

    def test_it_is_not_known_while_queued_and_stays_once_finished(self):
        self.send(event('queued', at='2026-11-06T10:00:00Z'))
        self.assertIsNone(self.entry()['time_to_start_seconds'])
        self.send(event('running', at='2026-11-06T10:00:10Z'), event('passed', at='2026-11-06T10:05:00Z'))
        self.assertEqual(self.entry()['time_to_start_seconds'], 10)

    def test_a_rerun_has_its_own(self):
        self.send(event('queued', at='2026-11-06T10:00:00Z'), event('running', at='2026-11-06T10:00:30Z'),
                  event('failed', at='2026-11-06T10:01:00Z'),
                  event('queued', attempt=2, at='2026-11-06T10:10:00Z'))
        self.assertIsNone(self.entry()['time_to_start_seconds'])
        self.send(event('running', attempt=2, at='2026-11-06T10:10:05Z'))
        self.assertEqual(self.entry()['time_to_start_seconds'], 5)


class PaneTests(ServiceTest):
    """The Pane folder is served as it is; its contents are another ticket's."""

    def serve(self, pane):
        from service.app import make_server
        server = make_server(database_url=DATABASE_URL, log_link_template=LOG_LINK, port=0, access_log=False, pane=pane)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f'http://127.0.0.1:{server.server_address[1]}'

    def get(self, base, path):
        import urllib.error
        import urllib.request
        try:
            with urllib.request.urlopen(base + path, timeout=10) as r:
                return r.status, r.headers.get('Content-Type'), r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get('Content-Type'), e.read()

    def test_the_index_and_its_files_are_served_from_the_folder(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'index.html').write_text('<!doctype html><title>Pane</title>')
            Path(d, 'app.js').write_text('console.log(1)')
            Path(d, 'secret.txt').write_text('x')
            base = self.serve(d)
            status, ctype, body = self.get(base, '/')
            self.assertEqual((status, ctype, body), (200, 'text/html; charset=utf-8', b'<!doctype html><title>Pane</title>'))
            self.assertEqual(self.get(base, '/pane/app.js')[:2], (200, 'text/javascript; charset=utf-8'))
            self.assertEqual(self.get(base, '/pane/missing.js')[0], 404)
            self.assertEqual(self.get(base, '/pane/')[0], 404)

    def test_nothing_outside_the_folder_is_ever_read(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'index.html').write_text('ok')
            base = self.serve(d)
            self.assertEqual(self.get(base, '/pane/../index.html')[0], 404)
            self.assertEqual(self.get(base, '/pane/..%2F..%2Fetc%2Fpasswd')[0], 404)
            self.assertEqual(self.get(base, '/pane//etc/passwd')[0], 404)

    def test_without_a_folder_the_service_answers_404_and_the_api_still_works(self):
        with tempfile.TemporaryDirectory() as d:
            gone = Path(d, 'pane')
        base = self.serve(str(gone))
        self.assertEqual(self.get(base, '/')[0], 404)
        self.assertEqual(self.get(base, '/pane/index.html')[0], 404)
        self.assertEqual(self.get(base, '/healthz')[0], 200)

    def test_a_file_that_vanishes_between_the_check_and_the_read_is_a_404(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'index.html').write_text('ok')
            base = self.serve(d)
            self.assertEqual(self.get(base, '/')[0], 200)
            Path(d, 'index.html').unlink()
            self.assertEqual(self.get(base, '/')[0], 404)
            Path(d, 'index.html').write_text('back')
            self.assertEqual(self.get(base, '/')[2], b'back')
