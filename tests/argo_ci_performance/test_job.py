"""The weekly Performance Review job's real script against a fake Prometheus
and a fake GitHub.

run.sh runs this. Each test runs engine/performance/job.sh as the weekly
CronWorkflow gives it (its env from the Overlay's values) and judges it by
what reached GitHub: the issue, the rollup file, and nothing else. It never
looks inside the script.
"""
import base64
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fakes  # noqa: E402
import test_review as base  # noqa: E402

ENGINE = HERE.parents[1] / 'engine'
PERF = ENGINE / 'performance'
GITHUB_APP = Path('/github-app')


def github_sh():
    """The CI App's helpers, as the Engine's ci-scripts ConfigMap ships them."""
    for doc in yaml.safe_load_all((ENGINE / 'scripts.yaml').read_text()):
        if doc and doc.get('kind') == 'ConfigMap' and doc['metadata']['name'] == 'ci-scripts':
            return doc['data']['github.sh']


class JobBase(unittest.TestCase):
    """A fake Prometheus with a week that has one finding, a fake GitHub with
    the CI App, and a way to run job.sh. Tests are in JobTests."""

    @classmethod
    def setUpClass(cls):
        # The App's id and key where github.sh reads them (a pod mounts the
        # ci-github-app Secret there).
        if GITHUB_APP.exists():
            raise unittest.SkipTest('/github-app exists; not touching a real one')
        GITHUB_APP.mkdir()
        (GITHUB_APP / 'app-id').write_text('12345')
        subprocess.run(['openssl', 'genrsa', '-out', str(GITHUB_APP / 'private-key'), '2048'],
                       check=True, capture_output=True)
        cls.lib = Path(tempfile.mkdtemp()) / 'github.sh'
        cls.lib.write_text(github_sh())

    @classmethod
    def tearDownClass(cls):
        for p in GITHUB_APP.glob('*'):
            p.unlink()
        if GITHUB_APP.exists():
            GITHUB_APP.rmdir()

    def setUp(self):
        self.prom = fakes.Prometheus()
        self.gh = fakes.GitHub()
        self.prom_url, self.gh_url = self.prom.serve(), self.gh.serve()
        self.addCleanup(self.prom.stop)
        self.addCleanup(self.gh.stop)
        # A week with one finding.
        t = base.ReviewTests('test_quiet_week_says_nothing_to_report')
        t.prom = self.prom
        t.healthy_week()
        self.prom.week(base.TTF, now=[(base.PLAIN, 420), (base.VM, 900)], prev=[(base.PLAIN, 205), (base.VM, 910)])
        self.prom.week(base.TTS, now=[(base.PLAIN, 300), (base.VM, 60)], prev=[(base.PLAIN, 20), (base.VM, 58)])

    def run_job(self, week='2026-W44', **env):
        e = {**os.environ,
             'PROMETHEUS_URL': self.prom_url, 'CI_NAMESPACE': 'argo-ci', 'INSTALL_NAME': 'example',
             'TARGET_PLAIN_P95_SECONDS': '300', 'TARGET_VM_P95_SECONDS': '1800', 'TARGET_BROKEN_SHARE': '0.02',
             'TARGET_PUSH_P50_SECONDS': '180', 'TARGET_PUSH_P95_SECONDS': '360',
             'GITHUB_API': self.gh_url, 'GITHUB_LIB': str(self.lib), 'CONFIG_REPO': self.gh.repo,
             'ROLLUP_PATH': 'performance/rollups', 'GRAFANA': 'https://grafana.example.org',
             'WEEK': week, 'REVIEW_TIME': base.review_time(week), **env}
        return subprocess.run(['sh', str(PERF / 'job.sh')], env=e, capture_output=True, text=True, timeout=180)


class JobTests(JobBase):
    def test_opens_one_issue_and_writes_the_rollup(self):
        p = self.run_job()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual([i['title'] for i in self.gh.issues], ['Performance Review 2026-W44'])
        issue = self.gh.issues[0]
        self.assertIn('raise-parallelism', issue['body'])
        self.assertIn('https://grafana.example.org/d/argo-ci-performance', issue['body'])
        self.assertEqual([l['name'] for l in issue['labels']], ['performance-review'])
        rollup = json.loads(self.gh.files['performance/rollups/2026-W44.json']['content'])
        self.assertEqual(rollup['week'], '2026-W44')
        self.assertEqual([f['strategy'] for f in rollup['findings']], ['raise-parallelism'])

    def test_retry_in_the_same_week_opens_no_second_issue(self):
        self.assertEqual(self.run_job().returncode, 0)
        writes = len(self.gh.writes)
        p = self.run_job()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(len(self.gh.issues), 1)
        self.assertEqual(len(self.gh.writes), writes, 'a retry changed nothing, so it writes nothing')

    def test_retry_after_the_issue_failed_still_opens_one(self):
        self.gh.fail.add(f'/repos/{self.gh.repo}/issues')
        self.assertNotEqual(self.run_job().returncode, 0)
        self.assertIn('performance/rollups/2026-W44.json', self.gh.files)
        self.gh.fail.clear()
        self.assertEqual(self.run_job().returncode, 0)
        self.assertEqual(len(self.gh.issues), 1)

    def test_a_new_week_opens_a_new_issue(self):
        self.assertEqual(self.run_job().returncode, 0)
        self.assertEqual(self.run_job(week='2026-W45').returncode, 0)
        self.assertEqual([i['title'] for i in self.gh.issues],
                         ['Performance Review 2026-W44', 'Performance Review 2026-W45'])
        self.assertEqual(sorted(self.gh.files), ['performance/rollups/2026-W44.json', 'performance/rollups/2026-W45.json'])

    def test_failed_review_writes_nothing_and_fails(self):
        self.prom.down = True
        p = self.run_job()
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.gh.writes, [])
        self.assertEqual(self.gh.issues, [])

    def test_writes_only_the_issue_and_the_rollup(self):
        self.assertEqual(self.run_job().returncode, 0)
        kinds = {(m, 'issues' if p.endswith('/issues') else 'contents') for m, p, _ in self.gh.writes}
        self.assertEqual(kinds, {('POST', 'issues'), ('PUT', 'contents')})
        # The token is asked for those two write permissions, and to read pull
        # requests (the Tweaks), and no more.
        self.assertEqual(self.gh.token_requests,
                         [{'repositories': ['config'], 'permissions': {'issues': 'write', 'contents': 'write', 'pull_requests': 'read'}}])

    def test_without_a_config_repo_it_only_reports(self):
        p = self.run_job(CONFIG_REPO='')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('raise-parallelism', p.stdout)
        self.assertEqual(self.gh.writes, [])



NOTICE = 'argo_workflows_ci_time_to_notice_seconds_bucket'
SLOW, FAST, QUIET = 'octo-org/slow', 'octo-org/fast', 'octo-org/quiet'
SPEED_BY = 'le, repo, vm, route, superseded'


def pushed(repo, n, seconds, vm='false'):
    """n commits of repo answered in seconds, as the speed section's buckets."""
    labels = {'repo': repo, 'vm': vm, 'route': 'direct', 'superseded': 'false'}
    bounds = [15, 30, 60, 120, 180, 300, 360, 600, 900, 1200, 1800, 2700, 3600, 7200]
    return [({**labels, 'le': str(b)}, n if seconds <= b else 0) for b in bounds] + [({**labels, 'le': '+Inf'}, n)]


class SlowRepoIssueTests(JobBase):
    """A Judged Repo that misses a speed Target for the week gets one
    ci-priority issue naming its slowest step (ticket #1250)."""

    def setUp(self):
        super().setUp()
        # octo-org/slow: 25 pushes at about 480 s, against 180/360 s. The
        # fast repo meets the Targets; the quiet one is slow but pooled.
        self.prom.week(fakes.TTF_PUSH, by=SPEED_BY,
                       now=pushed(SLOW, 25, 500) + pushed(FAST, 30, 100) + pushed(QUIET, 4, 3000))
        # Where its time goes: noticed in 40 s, Checks start after 60 s, and
        # the render Check takes 300 s.
        self.steps(notice=40, start=60, checks={'render': 300, 'lint': 90})

    def steps(self, notice, start, checks):
        self.prom.week(NOTICE, by='le', now=[({}, notice)])
        self.prom.week(base.TTS, by='le', now=[({}, start)])
        self.prom.week(base.DURATION, by='le, check',
                       now=[({'check': c}, v) for c, v in checks.items()])

    def speed_issues(self):
        return [i for i in self.gh.issues if any(l['name'] == 'ci-priority' for l in i['labels'])]

    def test_a_slow_judged_repo_gets_one_issue_naming_its_slowest_step(self):
        p = self.run_job()
        self.assertEqual(p.returncode, 0, p.stderr)
        issues = self.speed_issues()
        self.assertEqual(len(issues), 1, [i['title'] for i in self.gh.issues])
        issue = issues[0]
        self.assertIn(SLOW, issue['title'])
        self.assertIn('push Target', issue['title'])
        self.assertEqual([l['name'] for l in issue['labels']], ['ci-priority'])
        body = issue['body']
        for text in ('480s', '180s', '360s', '25 pushes', '2026-W44'):
            self.assertIn(text, body)
        # The slowest step: the render Check, 300 s of the 480 s median.
        self.assertIn('Slowest step: the Check render', body)
        self.assertIn('62%', body)
        # Which routes the pushes took, since the Direct Route records no
        # step timings of its own.
        self.assertIn('Pushes by route this week: direct 25.', body)
        self.assertIn('https://grafana.example.org/d/argo-ci-performance', body)
        self.assertIn('performance/rollups/2026-W44.json', body)
        # The weekly issue is still opened as before.
        self.assertIn('Performance Review 2026-W44', [i['title'] for i in self.gh.issues])

    def test_the_slowest_step_can_be_the_wait_to_start(self):
        self.steps(notice=40, start=350, checks={'render': 60})
        self.assertEqual(self.run_job().returncode, 0)
        self.assertIn('Slowest step: waiting for Checks to start', self.speed_issues()[0]['body'])

    def test_no_issue_for_quiet_or_fast_repos(self):
        self.assertEqual(self.run_job().returncode, 0)
        titles = ' '.join(i['title'] for i in self.speed_issues())
        self.assertNotIn(FAST, titles)
        self.assertNotIn(QUIET, titles)
        self.assertNotIn('Quiet Repos', titles)

    def test_a_missed_vm_target_is_its_own_issue(self):
        self.prom.week(fakes.TTF_PUSH, by=SPEED_BY,
                       now=pushed(SLOW, 25, 500) + pushed(SLOW, 5, 2500, vm='true'))
        self.assertEqual(self.run_job().returncode, 0)
        titles = sorted(i['title'] for i in self.speed_issues())
        self.assertEqual(len(titles), 2, titles)
        self.assertTrue(any('VM Target' in t for t in titles), titles)
        self.assertTrue(any('push Target' in t for t in titles), titles)

    def test_a_failed_step_query_still_opens_every_issue(self):
        # The step timings are a detail: Prometheus failing on them leaves
        # the step "not measured" and stops no later issue.
        self.prom.week(fakes.TTF_PUSH, by=SPEED_BY,
                       now=pushed(SLOW, 25, 500) + pushed(SLOW, 5, 2500, vm='true'))
        self.prom.failing.add(f'repo="{SLOW}"')
        p = self.run_job()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(f'no step timings for {SLOW}', p.stderr)
        issues = self.speed_issues()
        self.assertEqual(len(issues), 2, [i['title'] for i in issues])
        for issue in issues:
            self.assertIn('Slowest step: not measured', issue['body'])

    def test_no_second_issue_while_one_is_open_for_the_same_repo_and_target(self):
        self.assertEqual(self.run_job().returncode, 0)
        self.assertEqual(self.run_job().returncode, 0)             # a retry
        self.assertEqual(self.run_job(week='2026-W45').returncode, 0)  # still slow next week
        self.assertEqual(len(self.speed_issues()), 1)
        # Once it is closed, a slow week opens a new one.
        self.speed_issues()[0]['state'] = 'closed'
        self.assertEqual(self.run_job(week='2026-W46').returncode, 0)
        self.assertEqual(len(self.speed_issues()), 2)

    def test_the_step_timings_are_this_installs(self):
        # The miss is this Install's (ttf-push-buckets reads install=...), so
        # its steps are too: install where the series carry it, namespace for
        # Check durations, which carry no install.
        self.assertEqual(self.run_job().returncode, 0)
        asked = [q for _, q in self.prom.queries if f'repo="{SLOW}"' in q]
        notice = [q for q in asked if NOTICE in q]
        start = [q for q in asked if base.TTS in q]
        checks = [q for q in asked if base.DURATION in q]
        self.assertTrue(notice and start and checks, asked)
        self.assertIn('install="example"', notice[0])
        self.assertIn('ci_agent_time_to_notice_seconds_bucket', notice[0])
        self.assertIn('install="example"', start[0])
        self.assertIn('namespace="argo-ci"', checks[0])

    def test_without_a_config_repo_no_issue(self):
        p = self.run_job(CONFIG_REPO='')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.gh.writes, [])


if __name__ == '__main__':
    unittest.main()
