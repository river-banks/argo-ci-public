"""The Performance Review's Double Run section (sections/doubles.jq, ticket #1248).

Both routes count each Check attempt per commit as first, asked (a
`/argo-ci rerun`, or the one retry after CI broke) or unasked
(engine/docs/logs.md). Scripted weeks against the fake Prometheus prove the
Review counts only the unasked ones, by repo and route, and says so when
there is nothing to count.
"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fakes  # noqa: E402
import test_review  # noqa: E402
from test_review import Review, week  # noqa: E402


def attempts(repo, check, route, attempt):
    return {'repo': repo, 'check': check, 'route': route, 'attempt': attempt}


class DoubleRunTests(unittest.TestCase):
    def setUp(self):
        self.prom = fakes.Prometheus()
        self.url = self.prom.serve()
        self.addCleanup(self.prom.stop)
        test_review.ReviewTests.healthy_week(self)

    def review(self):
        r = Review(self.url).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        return r

    def section(self, r):
        lines = r.report.splitlines()
        self.assertIn('## Double Runs', lines)
        start = lines.index('## Double Runs') + 1
        return lines[start:lines.index('', start)]

    def test_requested_reruns_and_the_broke_retry_are_not_double_runs(self):
        # A /argo-ci rerun and the retry after CI broke both reach the Review
        # as attempt="asked" (the routes label them; engine/docs/logs.md).
        week(self.prom, 'check-attempts', now=[
            (attempts('octo-org/a', 'lint', 'direct', 'first'), 40),
            (attempts('octo-org/a', 'lint', 'cluster', 'asked'), 6),
            (attempts('octo-org/a', 'unit', 'direct', 'asked'), 3)])
        r = self.review()
        self.assertEqual(self.section(r), ['- None seen this week.'])
        self.assertEqual(r.rollup['doubles'],
                         {'total': 0, 'last_week': None, 'by_repo': {}, 'by_route': {}})

    def test_a_whole_commit_run_again_on_the_cluster_is_counted(self):
        # The cluster took a commit over from the Direct Route and ran every
        # Check again: each of those attempts is a Double Run.
        week(self.prom, 'check-attempts', now=[
            (attempts('octo-org/a', c, 'direct', 'first'), 10) for c in ('lint', 'unit', 'e2e')] + [
            (attempts('octo-org/a', c, 'cluster', 'unasked'), 10) for c in ('lint', 'unit', 'e2e')] + [
            (attempts('octo-org/b', 'lint', 'direct', 'unasked'), 2.6),
            (attempts('octo-org/b', 'lint', 'cluster', 'unasked'), 1),
            (attempts('octo-org/b', 'lint', 'cluster', 'asked'), 5)],
            prev=[(attempts('octo-org/a', 'lint', 'cluster', 'unasked'), 12)])
        r = self.review()
        self.assertEqual(self.section(r), [
            '- At least 34 Check attempts ran again for the same commit when nobody asked (last week 12).',
            '  - octo-org/a: 30 (cluster 30)',
            '  - octo-org/b: 4 (cluster 1, direct 3)'])
        self.assertEqual(r.rollup['doubles'], {
            'total': 34, 'last_week': 12,
            'by_repo': {'octo-org/a': 30, 'octo-org/b': 4},
            'by_route': {'cluster': 31, 'direct': 3}})

    def test_no_attempts_at_all_is_no_data_not_none(self):
        # Silence must not look like good news: with no attempts recorded on
        # either route there is nothing to count Double Runs from.
        r = self.review()
        self.assertEqual(self.section(r), [
            '- No data: no Check attempts were recorded this week, so Double Runs could not be counted.'])
        self.assertIsNone(r.rollup['doubles']['total'])


if __name__ == '__main__':
    unittest.main()
