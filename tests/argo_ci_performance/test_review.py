"""The Performance Review's real script against a fake Prometheus.

run.sh runs this. Each test scripts a week of measurements, runs
engine/performance/review.sh as the weekly job gives it (its env from the
Overlay's values), and judges it by what it writes: the report a person
reads and the rollup kept in the Config Repo. It never looks inside the
script.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fakes  # noqa: E402

PERF = HERE.parents[1] / 'engine/performance'
TTF = 'argo_workflows_ci_time_to_feedback_seconds_bucket'
TTS = 'argo_workflows_ci_time_to_start_seconds_bucket'
DURATION = 'argo_workflows_ci_outcome_duration_seconds_bucket'
OUTCOMES = 'argo_workflows_ci_outcomes_total'
PLAIN, VM = {'lane': 'plain'}, {'lane': 'vm'}


QUERIES = {q['id']: q['query'] for q in json.loads((PERF / 'queries.json').read_text())}


def q(id, last_week=False):
    """A query's text as review.sh sends it, for the weekly job's environment below."""
    return (QUERIES[id].replace('@NAMESPACE@', 'argo-ci').replace('@INSTALL@', 'example')
            .replace('@OFFSET@', 'offset 7d' if last_week else ''))


def week(prom, id, now=None, prev=None):
    """Script one query by its text: this week's and last week's series, lists of (labels, value)."""
    if now is not None:
        prom.exact(q(id), now)
    if prev is not None:
        prom.exact(q(id, True), prev)


def check(name, lane='plain'):
    return {'repo': 'octo-org/octo-repo', 'check': name, 'lane': lane}


class QueryTests(unittest.TestCase):
    """What the queries count, read from queries.json itself (the fake Prometheus
    answers by exact text, so it can't tell a wrong selector from a right one)."""

    ENDED = {'passed', 'failed', 'broke'}

    def test_every_share_of_outcomes_leaves_out_stopped_checks(self):
        # A check a newer push stopped never ended, so it is no Outcome to judge
        # CI by: the board's recording rule (observability/rules/performance.yaml)
        # counts only passed|failed|broke. Counting stopped ones too shrinks every
        # share: 2 broke in 98 that ended plus 100 stopped read as 1%, not 2%,
        # and hid a missed Target (argo-ci #16). (check-runs, a count of
        # attempts, rightly keeps them: a stopped check still ran this week.)
        shares = [q for q in json.loads((PERF / 'queries.json').read_text()) if q['unit'] == 'share']
        self.assertIn('broken-share', [q['id'] for q in shares])
        for q in shares:
            for sel in re.findall(re.escape(OUTCOMES) + r'\{([^}]*)\}', q['query']):
                m = re.search(r'result(=~?)"([^"]*)"', sel)
                self.assertIsNotNone(m, f"{q['id']}: {OUTCOMES}{{{sel}}} counts every result, stopped too")
                self.assertTrue(set(m.group(2).split('|')) <= self.ENDED,
                                f"{q['id']}: {OUTCOMES}{{{sel}}} counts {m.group(2)}")


def review_time(week):
    """REVIEW_TIME for a scripted ISO week (2026-W44): the Monday 00:00 UTC that ends
    it, when the weekly job reviews it. The tests run on that clock, not the wall
    clock, so a date in strategies.json (the provisional Target's reset_after)
    gives the same report on any day the tests run."""
    year, _, num = week.partition('-W')
    monday = datetime.fromisocalendar(int(year), int(num), 1).replace(tzinfo=timezone.utc)
    return str(int((monday + timedelta(days=7)).timestamp()))


class Review:
    """One run of review.sh: its report and rollup, or why it failed. Its clock
    (REVIEW_TIME) is the end of the week it reviews unless a test sets one."""

    def __init__(self, prom, week='2026-W44', **env):
        self.out = Path(tempfile.mkdtemp())
        self.env = {
            **os.environ,
            'PROMETHEUS_URL': prom,
            'CI_NAMESPACE': 'argo-ci',
            'INSTALL_NAME': 'example',
            'TARGET_PLAIN_P95_SECONDS': '300',
            'TARGET_VM_P95_SECONDS': '1800',
            'TARGET_BROKEN_SHARE': '0.02',
            'TARGET_PUSH_P50_SECONDS': '180',
            'TARGET_PUSH_P95_SECONDS': '360',
            'QUERIES': str(PERF / 'queries.json'),
            'STRATEGIES': str(PERF / 'strategies.json'),
            'WEEK': week,
            'REVIEW_TIME': review_time(week),
            'OUT_DIR': str(self.out),
            **env,
        }

    def run(self):
        self.proc = subprocess.run(['sh', str(PERF / 'review.sh')], env=self.env,
                                   capture_output=True, text=True, timeout=120)
        return self

    @property
    def report(self):
        return (self.out / 'report.md').read_text()

    @property
    def rollup(self):
        return json.loads((self.out / 'rollup.json').read_text())


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self.prom = fakes.Prometheus()
        self.url = self.prom.serve()
        self.addCleanup(self.prom.stop)

    def healthy_week(self):
        """Targets met and nothing moved, on every signal the Review reads."""
        self.prom.week(TTF, now=[(PLAIN, 200), (VM, 900)], prev=[(PLAIN, 205), (VM, 910)])
        self.prom.week(TTS, now=[(PLAIN, 20), (VM, 60)], prev=[(PLAIN, 21), (VM, 58)])
        self.prom.week(DURATION, now=[(check('lint'), 90)], prev=[(check('lint'), 92)])
        self.prom.week('sum by (repo, check, lane) (increase(' + OUTCOMES, now=[(check('lint'), 40)], prev=[(check('lint'), 41)])
        self.prom.week('result="broke"', now=[({}, 0.002)], prev=[({}, 0.002)])
        # The CI speed signals (spec #817), all well inside their rules.
        week(self.prom, 'ttf-push-p50', now=[({}, 120)], prev=[({}, 125)])
        week(self.prom, 'ttf-push-p95', now=[({}, 240)], prev=[({}, 250)])
        week(self.prom, 'host-claim-p95', now=[({'lane': 'pull-host-1'}, 9)], prev=[({'lane': 'pull-host-1'}, 9)])
        week(self.prom, 'direct-route-commits', now=[({}, 40)], prev=[({}, 38)])
        week(self.prom, 'host-share-of-feedback', now=[({'lane': 'pull-host-1'}, 0.3)], prev=[({'lane': 'pull-host-1'}, 0.3)])
        week(self.prom, 'host-pressure-active', now=[({'host': 'pull-host-1', 'lane': 'pull-host-1'}, 0.05)],
             prev=[({'host': 'pull-host-1', 'lane': 'pull-host-1'}, 0.05)])
        # Per-repo Time to Feedback from the push, for the speed section
        # (#1245): one repo, 40 pushes, well inside the push Targets.
        speed = {'repo': 'octo-org/octo-repo', 'vm': 'false', 'route': 'cluster', 'superseded': 'false'}
        self.prom.week(fakes.TTF_PUSH, by='le, repo, vm, route, superseded',
                       now=[({**speed, 'le': '120'}, 40), ({**speed, 'le': '+Inf'}, 40)])

    def test_regression_names_measurement_change_target_and_strategy(self):
        self.healthy_week()
        # Plain Time to Feedback misses its Target of 300s, and most of the
        # time is spent waiting to start, up from 20s.
        self.prom.week(TTF, now=[(PLAIN, 420), (VM, 900)], prev=[(PLAIN, 205), (VM, 910)])
        self.prom.week(TTS, now=[(PLAIN, 300), (VM, 60)], prev=[(PLAIN, 20), (VM, 58)])
        r = Review(self.url).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        report = r.report
        self.assertIn('Time to Start', report)
        self.assertIn('300s', report)          # this week's value
        self.assertIn('was 20s', report)       # last week's
        self.assertIn('Target', report)
        self.assertIn('420s', report)          # the Time to Feedback that missed it
        self.assertIn('raise-parallelism', report)
        self.assertIn('Proved by', report)
        findings = r.rollup['findings']
        self.assertEqual([f['strategy'] for f in findings], ['raise-parallelism'])
        self.assertEqual(findings[0]['target'], {'id': 'ttf-p95', 'labels': PLAIN, 'value': 420, 'target': 300})
        self.assertEqual(r.rollup['week'], '2026-W44')
        self.assertEqual(r.rollup['install'], 'example')

    def test_slow_check_misses_the_target(self):
        self.healthy_week()
        self.prom.week(TTF, now=[(PLAIN, 700), (VM, 900)])
        self.prom.week(DURATION, now=[(check('render'), 650), (check('lint'), 90)],
                       prev=[(check('render'), 640), (check('lint'), 92)])
        r = Review(self.url).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        findings = r.rollup['findings']
        self.assertEqual([(f['labels']['check'], f['strategy']) for f in findings], [('render', 'split-check')])
        self.assertIn('render', r.report)
        self.assertIn('700s', r.report)

    def test_improvement_is_not_a_finding(self):
        self.healthy_week()
        self.prom.week(TTF, now=[(PLAIN, 150), (VM, 800)], prev=[(PLAIN, 420), (VM, 900)])
        self.prom.week(TTS, now=[(PLAIN, 10), (VM, 50)], prev=[(PLAIN, 300), (VM, 58)])
        r = Review(self.url).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        self.assertEqual(r.rollup['findings'], [])
        self.assertIn('Nothing to report', r.report)
        self.assertIn('Improved', r.report)
        self.assertIn('Time to Start', r.report)

    def test_quiet_week_says_nothing_to_report(self):
        self.healthy_week()
        r = Review(self.url).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        self.assertEqual(r.rollup['findings'], [])
        self.assertIn('Nothing to report', r.report)
        self.assertNotIn('Improved', r.report)
        # The sections (speed, trust, Double Runs) add their own short lines.
        self.assertLess(len(r.report.splitlines()), 40)

    def test_quiet_week_headline_before_and_after_the_reset_date(self):
        # The provisional Target's reset date (strategies.json) is read against
        # the Review's clock: the day before it a quiet week is nothing to
        # report; from that day on, with two weeks of data, a reset is proposed.
        reset_after = json.loads((PERF / 'strategies.json').read_text())['provisional_target']['reset_after']
        reset_day = int(datetime.fromisoformat(reset_after).replace(tzinfo=timezone.utc).timestamp())
        self.healthy_week()
        for now, headline in (
                (reset_day - 86400, 'Nothing to report: every Target is met and nothing regressed.'),
                (reset_day, 'Nothing to fix. The provisional Target has two weeks of data: a reset is proposed below.')):
            with self.subTest(now=now):
                r = Review(self.url, REVIEW_TIME=str(now)).run()
                self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
                self.assertEqual(r.rollup['findings'], [])
                self.assertEqual(r.report.splitlines()[2], headline)

    def test_missing_signal_is_named_and_the_rest_is_reviewed(self):
        self.healthy_week()
        self.prom.week(TTF, now=[(PLAIN, 420)], prev=[(PLAIN, 205)])
        self.prom.answers.pop((TTS, False))
        self.prom.answers.pop((TTS, True))
        self.prom.week(DURATION, now=[(check('render'), 380)], prev=[(check('render'), 90)])
        r = Review(self.url).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        self.assertIn('Time to Start', r.report)
        self.assertIn('no data', r.report.lower())
        self.assertEqual(r.rollup['missing'], ['tts-p95', 'check-cpu-throttled', 'image-pull-p95', 'cache-hit-ratio'])
        # With Time to Start unknown, the slow Check is what the Review can name.
        self.assertEqual([f['strategy'] for f in r.rollup['findings']], ['split-check'])

    def test_a_check_that_stopped_running_is_reported_not_a_crash(self):
        self.healthy_week()
        self.prom.week('sum by (repo, check, lane) (increase(' + OUTCOMES,
                       now=[(check('lint'), 40)], prev=[(check('lint'), 41), (check('old'), 12)])
        r = Review(self.url).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        self.assertEqual([(f['labels']['check'], f['strategy']) for f in r.rollup['findings']],
                         [('old', 'drop-dead-check')])
        self.assertIn('old', r.report)

    def test_a_missed_target_is_kept_when_nothing_names_its_cause(self):
        self.healthy_week()
        self.prom.week(TTF, now=[(PLAIN, 900), (VM, 900)])
        for metric in (TTS, DURATION):
            self.prom.answers.pop((metric, False))
            self.prom.answers.pop((metric, True))
        r = Review(self.url).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        self.assertNotIn('Nothing to report', r.report)
        self.assertEqual([(f['id'], f['strategy']) for f in r.rollup['findings']], [('ttf-p95', None)])
        self.assertIn('900s', r.report)

    def test_no_signal_at_all_is_a_failure_not_a_quiet_week(self):
        r = Review(self.url).run()
        self.assertNotEqual(r.proc.returncode, 0)
        self.assertNotIn('Nothing to report', r.proc.stdout)

    def test_unreachable_prometheus_is_a_failure(self):
        self.prom.down = True
        r = Review(self.url).run()
        self.assertNotEqual(r.proc.returncode, 0)

    def test_only_reads_prometheus(self):
        self.healthy_week()
        Review(self.url).run()
        self.assertTrue(self.prom.queries)
        self.assertEqual({m for m, _ in self.prom.queries}, {'GET'})

    def test_a_rerun_later_in_the_week_reads_the_same_seven_days(self):
        self.healthy_week()
        monday = 1793577600  # 2026-11-02 00:00 UTC, a Monday
        for now in (monday + 7 * 3600, monday + 3 * 86400 + 5):
            self.prom.times.clear()
            Review(self.url, REVIEW_TIME=str(now)).run()
            self.assertEqual(set(self.prom.times), {str(monday)})

    def test_cpu_throttling_is_read_from_the_recorded_rate_in_the_namespace(self):
        self.healthy_week()
        Review(self.url).run()
        cpu = [q for _, q in self.prom.queries if 'argo_ci_check_cpu_throttled_seconds' in q]
        self.assertTrue(cpu)
        for q in cpu:
            self.assertIn('sum_over_time', q)
            self.assertIn('namespace="argo-ci"', q)
            self.assertNotIn('install=', q)

    def test_every_strategy_names_its_proof(self):
        strategies = json.loads((PERF / 'strategies.json').read_text())
        self.assertGreater(strategies['version'], 0)
        queries = {q['id'] for q in json.loads((PERF / 'queries.json').read_text())}
        for s in strategies['strategies']:
            self.assertTrue(s['tweak'], s['name'])
            self.assertIn(s['proof']['measurement'], queries, s['name'])
            self.assertIn(s['proof']['direction'], ('down', 'up'), s['name'])
            for clause in s['when']:
                self.assertIn(clause['measurement'], queries, s['name'])


if __name__ == '__main__':
    unittest.main()
