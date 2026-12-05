"""The Performance Review's speed section (sections/speed.jq, ticket #1245)
against the fake Prometheus.

Each test scripts a week of commits' Time to Feedback from the push, by
repo, route, VM Run and Superseded, runs the real review.sh, and judges it by
the report's speed lines and the rollup's speed entry. A repo with at least
the Overlay's number of counted pushes (20) is a Judged Repo with its own
line; the rest are pooled as the Quiet Repos (GLOSSARY.md). Commits that
needed a VM Run are judged against the VM Target, the rest against the push
Targets; Superseded commits are left out.

    tests/argo_ci_performance/run.sh speed.test_speed
"""
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))
import fakes  # noqa: E402
import pushes  # noqa: E402
import test_review  # noqa: E402
from pushes import commits  # noqa: E402
from test_review import Review  # noqa: E402

A, B, C, D = 'octo-org/a', 'octo-org/b', 'octo-org/c', 'octo-org/d'
# Review times (Monday 01:00 UTC): the week of 30 Nov 2026 began before the
# cluster labelled its pushes (speed.jq's LABELS_LIVE); the week of 7 Dec after.
WEEK_OF_LABELS = '1796605200'      # 2026-12-07T01:00Z
WEEK_AFTER_LABELS = '1797210000'   # 2026-12-14T01:00Z


def line(report, name):
    """The speed line for a repo (or 'Quiet Repos'): exactly one."""
    found = [ln for ln in report.splitlines() if ln.startswith('- ') and f'**{name}**' in ln]
    assert len(found) == 1, f'{len(found)} lines for {name} in:\n{report}'
    return found[0]


class SpeedTests(unittest.TestCase):
    def setUp(self):
        self.prom = fakes.Prometheus()
        self.url = self.prom.serve()
        self.addCleanup(self.prom.stop)
        test_review.ReviewTests.healthy_week(self)

    def review(self, cs, **env):
        pushes.script(self.prom, cs)
        r = Review(self.url, **{'JUDGED_REPO_PUSHES': '20', **env}).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        return r

    def entry(self, r, name):
        es = [e for e in r.rollup['speed']['entries'] if e['name'] == name]
        self.assertEqual(len(es), 1, r.rollup['speed'])
        return es[0]

    def test_each_judged_repo_gets_its_own_line_and_the_quiet_repos_one(self):
        r = self.review(commits(A, 30, 100) + commits(B, 25, 500) + commits(C, 5, 100) + commits(D, 3, 2000))
        self.assertIn('## Speed', r.report)
        a, b, quiet = line(r.report, A), line(r.report, B), line(r.report, 'Quiet Repos')
        self.assertIn('green', a)
        self.assertIn('90s', a)          # p50 of 30 commits in the 60-120 s bucket
        self.assertIn('red', b)
        self.assertIn('480s', b)
        self.assertIn('30 pushes', a)
        self.assertIn(C, quiet)
        self.assertIn(D, quiet)
        self.assertIn('8 pushes', quiet)
        self.assertNotIn(f'**{C}**', r.report)
        self.assertNotIn(f'**{D}**', r.report)

    def test_a_repo_below_the_overlays_threshold_is_pooled(self):
        cs = commits(A, 30, 100) + commits(C, 19, 100) + commits(D, 3, 100)
        r = self.review(cs)
        self.assertIn(C, line(r.report, 'Quiet Repos'))
        self.assertEqual(self.entry(r, 'Quiet Repos')['repos'], [C, D])
        # The threshold is the Overlay's value, not a number in the Engine.
        r = self.review(cs, JUDGED_REPO_PUSHES='15')
        self.assertIn('green', line(r.report, C))
        self.assertEqual(self.entry(r, 'Quiet Repos')['repos'], [D])
        self.assertEqual(r.rollup['speed']['judged_repo_pushes'], 15)

    def test_vm_commits_are_judged_against_the_vm_target(self):
        # 20 plain commits at 100 s, and 5 that needed a VM Run at 1,500 s:
        # p95 1,770 s is over the push Target but inside the VM Target.
        r = self.review(commits(A, 20, 100) + commits(A, 5, 1500, vm=True))
        a = line(r.report, A)
        self.assertIn('green', a)
        self.assertIn('1770s', a)
        self.assertIn('1800s', a)
        e = self.entry(r, A)
        self.assertEqual(e['pushes'], 25)
        self.assertEqual((e['push']['pushes'], e['push']['status']), (20, 'green'))
        self.assertEqual((e['vm']['pushes'], e['vm']['p95'], e['vm']['status']), (5, 1770, 'green'))
        # At 2,500 s the VM commits miss it, and only the VM Target is red.
        r = self.review(commits(A, 20, 100) + commits(A, 5, 2500, vm=True))
        self.assertIn('red', line(r.report, A))
        e = self.entry(r, A)
        self.assertEqual((e['push']['status'], e['vm']['status'], e['status']), ('green', 'red', 'red'))

    def test_both_routes_count_the_same(self):
        # 12 commits the cluster answered and 10 pull-host-1 answered itself: one
        # repo with 22 counted pushes, judged on both together.
        r = self.review(commits(A, 12, 100, route='cluster') + commits(A, 10, 500, route='direct'))
        e = self.entry(r, A)
        self.assertTrue(e['judged'])
        self.assertEqual(e['pushes'], 22)
        self.assertEqual(e['routes'], {'cluster': 12, 'direct': 10})
        self.assertEqual(e['push']['status'], 'red')     # the direct commits' 500 s count
        self.assertIn('cluster 12, direct 10', line(r.report, A))

    def test_superseded_commits_are_left_out_of_the_timings_and_the_count(self):
        cs = commits(A, 18, 100) + commits(A, 40, 5000, superseded=True)
        r = self.review(cs)
        self.assertIn(A, line(r.report, 'Quiet Repos'))      # 18 counted, not 58
        e = self.entry(r, 'Quiet Repos')
        self.assertEqual((e['pushes'], e['push']['status']), (18, 'green'))

    def test_the_rollup_keeps_one_entry_per_judged_repo_and_the_quiet_repos(self):
        r = self.review(commits(A, 30, 100) + commits(B, 25, 500) + commits(C, 5, 100))
        speed = r.rollup['speed']
        self.assertEqual([e['name'] for e in speed['entries']], [A, B, 'Quiet Repos'])
        self.assertEqual([e['judged'] for e in speed['entries']], [True, True, False])
        self.assertEqual(speed['targets'], {'push_p50': 180, 'push_p95': 360, 'vm_p95': 1800})
        b = self.entry(r, B)
        self.assertEqual((b['push']['p50'], b['push']['status'], b['vm']), (480, 'red', None))

    def test_no_quiet_repos_means_no_quiet_line(self):
        r = self.review(commits(A, 30, 100))
        self.assertNotIn('Quiet Repos**', r.report)
        self.assertEqual([e['name'] for e in r.rollup['speed']['entries']], [A])

    def test_without_push_targets_the_lines_carry_no_verdict(self):
        r = self.review(commits(A, 30, 100), TARGET_PUSH_P50_SECONDS='', TARGET_PUSH_P95_SECONDS='')
        a = line(r.report, A)
        self.assertNotIn('green', a)
        self.assertNotIn('red', a)
        self.assertIsNone(self.entry(r, A)['status'])

    def test_a_quantile_just_over_its_target_is_red_even_if_it_rounds_to_it(self):
        # p50 is 180 + 120 * 1/251 = 180.48 s: shown as 180s, but the board's
        # ratio (unrounded / 180) is over 1, so the Review must say red too.
        r = self.review(commits(A, 249, 100) + commits(A, 251, 250))
        a = self.entry(r, A)
        self.assertEqual(a['push']['p50'], 180)
        self.assertEqual(a['push']['status'], 'red')
        self.assertIn('red', line(r.report, A))

    def test_a_missing_measurement_fails_the_run(self):
        # Silence must not look like good news: no per-repo series at all, or
        # a series without the labels every route records, stops the Review.
        self.prom.week(fakes.TTF_PUSH, by=pushes.BY, now=[])
        r = Review(self.url, JUDGED_REPO_PUSHES='20').run()
        self.assertNotEqual(r.proc.returncode, 0)
        self.assertIn('speed', r.proc.stderr)
        self.assertFalse((r.out / 'report.md').exists())
        series = pushes.buckets(commits(A, 30, 100))
        for label in ('repo', 'vm', 'route'):
            with self.subTest(label=label):
                broken = [({k: v for k, v in labels.items() if k != label}, n) for labels, n in series]
                self.prom.week(fakes.TTF_PUSH, by=pushes.BY, now=broken)
                r = Review(self.url, JUDGED_REPO_PUSHES='20', REVIEW_TIME=WEEK_AFTER_LABELS).run()
                self.assertNotEqual(r.proc.returncode, 0)
                self.assertIn(label, r.proc.stderr)

    def test_a_series_that_counted_nothing_is_left_out(self):
        # A label set that stopped being recorded still answers increase()
        # with zeros for a while: it must not fail the Review or show up.
        old = [({'repo': B, 'le': labels['le']}, 0) for labels, _ in pushes.buckets(commits(B, 1, 100))]
        self.prom.week(fakes.TTF_PUSH, by=pushes.BY, now=pushes.buckets(commits(A, 30, 100)) + old)
        r = Review(self.url, JUDGED_REPO_PUSHES='20', REVIEW_TIME=WEEK_AFTER_LABELS).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        self.assertEqual([e['name'] for e in r.rollup['speed']['entries']], [A])
        self.assertNotIn('before labels', r.report)

    def test_the_first_week_counts_pushes_recorded_before_the_labels(self):
        # The week of 30 Nov holds the cluster's older series (repo and
        # install only, before 88e16c0): counted, not fatal, and said so.
        old = [({'repo': A, 'le': labels['le']}, n) for labels, n in pushes.buckets(commits(A, 10, 100))]
        self.prom.week(fakes.TTF_PUSH, by=pushes.BY, now=pushes.buckets(commits(A, 15, 100)) + old)
        r = Review(self.url, JUDGED_REPO_PUSHES='20', REVIEW_TIME=WEEK_OF_LABELS).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        a = self.entry(r, A)
        self.assertEqual(a['pushes'], 25)
        self.assertEqual(a['routes'], {'direct': 15, 'before labels': 10})
        self.assertEqual(a['push']['pushes'], 25)
        self.assertIn('10 pushes were recorded before the cluster labelled', r.report)


if __name__ == '__main__':
    unittest.main()
