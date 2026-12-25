"""ci-pr-status's per-PR dispatch state (engine/watch/
ci-pr-status.sh, served as /dispatch.json beside /metrics.txt), the signal
the healer and the job watchdog read for "CI never reported" (the maintainer's
29 Nov 2026 outcome 7).

Its scrape() runs for real, with github.sh faked (tests/github_sh_fake.py):
GitHub's answers are files, one per API path. The main loop is cut off, so
one test is one read; HEADS carries the first-seen times between reads, as
it does live.

Run: python3 -B tests/argo_ci_heal/test_pr_status.py  (needs sh, jq, PyYAML)
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import github_sh_fake  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / 'engine/watch/ci-pr-status.sh'
T0 = 1_800_000_000
SHA_A = 'a' * 40
SHA_B = 'b' * 40


def iso(t):
    return subprocess.run(['date', '-u', '-d', '@%d' % t, '+%Y-%m-%dT%H:%M:%SZ'],
                          capture_output=True, text=True, check=True).stdout.strip()


class PrStatusTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.api = self.dir / 'api'
        self.api.mkdir()
        self.www = self.dir / 'www'
        self.www.mkdir()
        # gh_api METHOD PATH: the file named after PATH (query cut off).
        lib = github_sh_fake.library(
            'f="$FAKE_API/$(printf "%s" "${2%%\\?*}" | tr -c "A-Za-z0-9\\n" _)"; [ -f "$f" ] && cat "$f"')
        lib += 'token_for() { printf fixture; }\n'
        (self.dir / 'github.sh').write_text(lib)
        text = SCRIPT.read_text().replace('. /ci-scripts/github.sh', '. ' + str(self.dir / 'github.sh'))
        # One read, not the loop: everything up to the httpd start, then scrape.
        text = text[:text.index('mkdir -p "$WWW"')]
        text += 'scrape >"$WWW/metrics.txt" && mv "$WWW/dispatch.next" "$WWW/dispatch.json"\n'
        # The clock: busybox ash runs its own date applet, not one on PATH.
        assert text.count('now=$(date +%s)') == 1
        text = text.replace('now=$(date +%s)', 'now=$FAKE_NOW')
        self.source = text

    def answer(self, path, body):
        (self.api / re.sub(r'[^A-Za-z0-9]', '_', path)).write_text(json.dumps(body))

    def pull(self, n, sha, updated=T0 - 60, fork=False):
        return {'number': n, 'draft': False, 'updated_at': iso(updated),
                'head': {'sha': sha, 'repo': {'full_name': 'other/app' if fork else 'o/app'}}}

    def status(self, sha, contexts):
        self.answer('/repos/o/app/commits/%s/status' % sha, {
            'total_count': len(contexts), 'state': 'success',
            'statuses': [{'context': c} for c in contexts]})

    def scrape(self, at, statuses='[{"context":"argo-ci/all"}]', **more):
        env = {**os.environ, 'WWW': str(self.www), 'HEADS': str(self.dir / 'heads.json'), 'SEEN': str(self.dir / 'seen'),
               'GH_CALLS': str(self.dir / 'calls'),
               'FAKE_REPOS': 'o/app', 'FAKE_API': str(self.api), 'FAKE_STATUSES': statuses,
               'FAKE_NOW': str(at), **more}
        r = subprocess.run(['sh'], input=self.source, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads((self.www / 'dispatch.json').read_text())

    def test_every_open_head_with_how_long_it_has_waited(self):
        self.answer('/repos/o/app/pulls', [self.pull(1, SHA_A), self.pull(2, SHA_B)])
        self.status(SHA_A, ['argo-ci/all'])
        self.status(SHA_B, [])
        d = self.scrape(T0)
        self.assertEqual(d['updated'], T0)
        heads = {h['pr']: h for h in d['heads']}
        self.assertEqual(set(heads), {1, 2})
        self.assertEqual(heads[1], {'repo': 'o/app', 'pr': 1, 'sha': SHA_A, 'draft': False, 'polled': True,
                                    'state': 'success', 'checked': True, 'first_seen': T0, 'unchecked_seconds': 0})
        self.assertFalse(heads[2]['checked'])
        self.assertEqual(heads[2]['unchecked_seconds'], 0)
        # 15 min later still no status on PR 2: its wait has grown.
        d = self.scrape(T0 + 900)
        heads = {h['pr']: h for h in d['heads']}
        self.assertEqual(heads[2]['first_seen'], T0)
        self.assertEqual(heads[2]['unchecked_seconds'], 900)
        self.assertEqual(heads[1]['unchecked_seconds'], 0)

    def test_a_final_heads_statuses_are_read_again_after_15_minutes_or_a_pr_update(self):
        # #54: until then what was read stands, so a quiet head costs nothing.
        self.answer('/repos/o/app/pulls', [self.pull(1, SHA_A, updated=T0 - 3600)])
        self.status(SHA_A, ['argo-ci/all'])
        self.scrape(T0)
        path = self.api / re.sub(r'[^A-Za-z0-9]', '_', '/repos/o/app/commits/%s/status' % SHA_A)
        path.write_text(path.read_text().replace('success', 'failure'))
        self.assertEqual(self.scrape(T0 + 180)['heads'][0]['state'], 'success')
        self.assertEqual(self.scrape(T0 + 900)['heads'][0]['state'], 'failure')
        path.write_text(path.read_text().replace('failure', 'pending'))
        self.answer('/repos/o/app/pulls', [self.pull(1, SHA_A, updated=T0 + 1000)])
        self.assertEqual(self.scrape(T0 + 1080)['heads'][0]['state'], 'pending')
        # A pending one is read every time.
        path.write_text(path.read_text().replace('pending', 'success'))
        self.assertEqual(self.scrape(T0 + 2000)['heads'][0]['state'], 'success')

    def test_a_new_head_starts_its_wait_again(self):
        self.answer('/repos/o/app/pulls', [self.pull(2, SHA_A)])
        self.status(SHA_A, [])
        self.scrape(T0)
        self.answer('/repos/o/app/pulls', [self.pull(2, SHA_B)])
        self.status(SHA_B, [])
        d = self.scrape(T0 + 600)
        self.assertEqual(d['heads'][0]['sha'], SHA_B)
        self.assertEqual(d['heads'][0]['first_seen'], T0 + 600)
        self.assertEqual(d['heads'][0]['unchecked_seconds'], 0)

    def test_a_fork_head_the_poller_never_starts_is_not_waiting(self):
        self.answer('/repos/o/app/pulls', [self.pull(3, SHA_A, fork=True)])
        self.status(SHA_A, [])
        self.scrape(T0)
        d = self.scrape(T0 + 900)
        self.assertEqual(d['heads'][0]['polled'], False)
        self.assertEqual(d['heads'][0]['checked'], True)
        self.assertEqual(d['heads'][0]['unchecked_seconds'], 0)

    def test_metrics_and_dispatch_agree(self):
        self.answer('/repos/o/app/pulls', [self.pull(2, SHA_B)])
        self.status(SHA_B, [])
        self.scrape(T0)
        self.scrape(T0 + 400)
        m = (self.www / 'metrics.txt').read_text()
        self.assertIn('argo_ci_pr_head_unchecked_seconds{repo="o/app",pr="2"} 400', m)

    def finished(self, statuses, route='pull-host[bot]'):
        self.answer('/repos/o/app/pulls', [self.pull(1, SHA_A)])
        self.status(SHA_A, ['argo-ci/all'])
        d = self.scrape(T0, json.dumps(statuses), DIRECT_ROUTE_LOGIN=route)
        return d['heads'][0].get('finished')

    def posted(self, i, check, state, desc='', who='pull-host[bot]', url=''):
        return {'id': i, 'context': 'argo-ci/' + check, 'state': state, 'description': desc, 'created_at': iso(T0 - 100 + i),
                'updated_at': iso(T0), 'target_url': url, 'creator': {'login': who}}

    def test_a_finished_direct_route_head_says_what_failed(self):
        url = 'https://github.com/o/app/issues/5#issuecomment-9'
        got = self.finished([
            self.posted(9, 'all', 'failure', 'pull-host: 2 of 4 failed'),
            self.posted(8, 'lint', 'failure', 'pull-host: failed (exit 1)', url=url),
            self.posted(7, 'unit', 'success'), self.posted(6, 'e2e', 'error', 'boom', who='ci-bot'),
            self.posted(5, 'fast', 'failure'), self.posted(3, 'unit', 'failure'), self.posted(1, 'all', 'pending')])
        self.assertEqual(got, {'id': 9, 'state': 'failure', 'at': iso(T0 - 91), 'description': 'pull-host: 2 of 4 failed', 'failed': [
            {'context': 'argo-ci/e2e', 'state': 'error', 'description': 'boom', 'target_url': ''},
            {'context': 'argo-ci/lint', 'state': 'failure', 'description': 'pull-host: failed (exit 1)', 'target_url': url}]})

    def test_not_finished_by_the_direct_route(self):
        done = self.posted(5, 'all', 'success')
        for name, statuses, route in (
                ('re-run going', [self.posted(9, 'all', 'pending'), done], 'pull-host[bot]'),
                ('the cluster finished it', [self.posted(9, 'all', 'success', who='ci-bot'), done], 'pull-host[bot]'),
                ('no direct route', [done], '')):
            with self.subTest(name):
                self.assertIsNone(self.finished(statuses, route))


if __name__ == '__main__':
    unittest.main()
