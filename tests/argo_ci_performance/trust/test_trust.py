"""The Performance Review's trust section (sections/trust.jq, ticket #1247).

Scripted weeks against the fake Prometheus, judged by the report and the
rollup review.sh writes: the trust Target's red or green line from the Broke
share and its days running (read from earlier rollups), the Flaky list
against its cap and age limit, and the Superseded count.
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fakes  # noqa: E402
import test_review  # noqa: E402
from test_review import PERF, Review, week  # noqa: E402

# Wednesday 4 Nov 2026, 12:00 UTC: the week reviewed ended Monday 2 Nov 00:00 UTC.
NOW = datetime(2026, 11, 4, 12, tzinfo=timezone.utc)
WEEK_ENDED = int(datetime(2026, 11, 2, tzinfo=timezone.utc).timestamp())
DAY, WEEK = 86400, 604800


def flaky(repo, check, since):
    return {'repo': repo, 'check': check, 'since': since}


def trust_rollup(week_ended, held, days):
    return {'week_ended': week_ended, 'broke': {'held': held, 'days_running': days}}


class TrustTests(unittest.TestCase):
    def setUp(self):
        self.prom = fakes.Prometheus()
        self.url = self.prom.serve()
        self.addCleanup(self.prom.stop)
        test_review.ReviewTests.healthy_week(self)

    def review(self, history=(), **env):
        d = Path(tempfile.mkdtemp())
        for name, rollup in history:
            (d / f'{name}.json').write_text(json.dumps({'week': name, **rollup}))
        env = {'FLAKY_LIST_CAP': '3', 'FLAKY_AGE_LIMIT_DAYS': '7', 'TARGET_TRUST_DUE': '2026-12-31',
               'HISTORY_DIR': str(d), 'REVIEW_TIME': str(int(NOW.timestamp())), **env}
        r = Review(self.url, **env).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        return r

    def broke(self, share):
        week(self.prom, 'broken-share', now=[({}, share)])

    def trust_line(self, r):
        lines = r.report.splitlines()
        self.assertIn('## Trust', lines)
        return lines[lines.index('## Trust') + 1]

    # Broke, and its days running

    def test_a_held_week_is_green_with_seven_days_running(self):
        self.broke(0.012)
        r = self.review()
        self.assertEqual(self.trust_line(r), 'Trust Target: green (due 2026-12-31).')
        self.assertIn('- Broke: 1.2% of Check attempts, Target 2%: 7 days running within it.', r.report)
        t = r.rollup['trust']
        self.assertTrue(t['green'])
        self.assertEqual(t['week_ended'], WEEK_ENDED)
        self.assertEqual(t['broke'], {'share': 0.012, 'target': 0.02, 'held': True, 'days_running': 7})

    def test_days_running_carry_on_from_last_weeks_rollup(self):
        self.broke(0.01)
        r = self.review(history=[('2026-W43', {'trust': trust_rollup(WEEK_ENDED - WEEK, True, 14)})])
        self.assertEqual(r.rollup['trust']['broke']['days_running'], 21)
        self.assertIn('21 days running within it', r.report)

    def test_a_missed_week_turns_trust_red_and_restarts_the_count(self):
        self.broke(0.031)
        r = self.review(history=[('2026-W43', {'trust': trust_rollup(WEEK_ENDED - WEEK, True, 28)})])
        self.assertEqual(self.trust_line(r), 'Trust Target: red (due 2026-12-31).')
        self.assertIn('- Broke: 3.1% of Check attempts, Target 2%: missed, 0 days running within it '
                      '(needs 7).', r.report)
        self.assertEqual(r.rollup['trust']['broke']['days_running'], 0)
        self.assertFalse(r.rollup['trust']['green'])

    def test_a_held_week_after_a_missed_one_starts_again_from_seven(self):
        self.broke(0.01)
        r = self.review(history=[('2026-W43', {'trust': trust_rollup(WEEK_ENDED - WEEK, False, 0)})])
        self.assertEqual(r.rollup['trust']['broke']['days_running'], 7)

    def test_a_gap_in_the_rollups_breaks_the_run(self):
        # The last rollup is two weeks old: the week between was never read,
        # so it can't count as held.
        self.broke(0.01)
        r = self.review(history=[('2026-W42', {'trust': trust_rollup(WEEK_ENDED - 2 * WEEK, True, 21)})])
        self.assertEqual(r.rollup['trust']['broke']['days_running'], 7)

    def test_a_retry_in_the_same_week_does_not_count_the_week_twice(self):
        # The Config Repo already holds this week's rollup from the first try.
        self.broke(0.01)
        r = self.review(history=[('2026-W43', {'trust': trust_rollup(WEEK_ENDED - WEEK, True, 7)}),
                                 ('2026-W44', {'trust': trust_rollup(WEEK_ENDED, True, 14)})])
        self.assertEqual(r.rollup['trust']['broke']['days_running'], 14)

    def test_rollups_from_before_the_trust_section_start_the_count_here(self):
        self.broke(0.01)
        r = self.review(history=[('2026-W43', {'measurements': []})])
        self.assertEqual(r.rollup['trust']['broke']['days_running'], 7)

    def test_no_broke_reading_is_red_not_green(self):
        # Silence must not look like good news.
        week(self.prom, 'broken-share', now=[])
        r = self.review()
        self.assertEqual(self.trust_line(r), 'Trust Target: red (due 2026-12-31).')
        self.assertIn('- Broke: no reading this week (Target 2%), 0 days running within it (needs 7).',
                      r.report)
        self.assertEqual(r.rollup['trust']['broke'],
                         {'share': None, 'target': 0.02, 'held': False, 'days_running': 0})

    # The Flaky list

    def test_a_flaky_list_within_its_cap_and_age_stays_green(self):
        self.broke(0.01)
        week(self.prom, 'flaky-list', now=[(flaky('octo-org/a', 'lint', '2026-10-30'), 2),
                                           (flaky('octo-org/b', 'unit', '2026-10-28'), 4)])
        r = self.review()
        self.assertTrue(r.rollup['trust']['green'])
        self.assertIn('- Flaky list: at least 2 Checks, cap 3, none on it longer than 7 days.', r.report)
        self.assertEqual(r.rollup['trust']['flaky']['checks'], [
            {'repo': 'octo-org/a', 'check': 'lint', 'since': '2026-10-30', 'days': 3},
            {'repo': 'octo-org/b', 'check': 'unit', 'since': '2026-10-28', 'days': 5}])

    def test_a_flaky_list_over_its_cap_turns_trust_red(self):
        self.broke(0.01)
        week(self.prom, 'flaky-list', now=[(flaky('octo-org/a', c, '2026-10-30'), 2)
                                           for c in ('lint', 'unit', 'e2e', 'docs')])
        r = self.review()
        self.assertEqual(self.trust_line(r), 'Trust Target: red (due 2026-12-31).')
        self.assertIn('- Flaky list: at least 4 Checks, cap 3: over the cap.', r.report)
        self.assertFalse(r.rollup['trust']['flaky']['held'])

    def test_a_check_on_the_flaky_list_past_its_age_limit_turns_trust_red(self):
        self.broke(0.01)
        week(self.prom, 'flaky-list', now=[(flaky('octo-org/a', 'lint', '2026-10-24'), 5),
                                           (flaky('octo-org/a', 'unit', '2026-10-26'), 5)])
        r = self.review()
        self.assertEqual(self.trust_line(r), 'Trust Target: red (due 2026-12-31).')
        self.assertIn('  - octo-org/a lint: 9 days on it (joined 2026-10-24), past the 7-day limit.', r.report)
        self.assertIn('  - octo-org/a unit: 7 days on it (joined 2026-10-26).', r.report)
        self.assertEqual(r.rollup['trust']['flaky']['past_age_limit'], ['octo-org/a lint'])

    def test_a_check_that_rejoined_is_aged_from_its_latest_join(self):
        self.broke(0.01)
        week(self.prom, 'flaky-list', now=[(flaky('octo-org/a', 'lint', '2026-10-10'), 2),
                                           (flaky('octo-org/a', 'lint', '2026-10-31'), 2)])
        r = self.review()
        self.assertEqual(r.rollup['trust']['flaky']['checks'],
                         [{'repo': 'octo-org/a', 'check': 'lint', 'since': '2026-10-31', 'days': 2}])
        self.assertTrue(r.rollup['trust']['green'])

    def test_cap_and_age_limit_come_from_the_overlay(self):
        self.broke(0.01)
        week(self.prom, 'flaky-list', now=[(flaky('octo-org/a', 'lint', '2026-10-24'), 5),
                                           (flaky('octo-org/a', 'unit', '2026-10-30'), 5)])
        r = self.review(FLAKY_LIST_CAP='1', FLAKY_AGE_LIMIT_DAYS='10')
        self.assertIn('- Flaky list: at least 2 Checks, cap 1: over the cap.', r.report)
        self.assertEqual(r.rollup['trust']['flaky']['past_age_limit'], [])

    def test_without_a_cap_or_age_limit_the_flaky_list_is_only_reported(self):
        # An Install that sets neither gets the list, with nothing judged.
        self.broke(0.01)
        week(self.prom, 'flaky-list', now=[(flaky('octo-org/a', c, '2026-10-01'), 2)
                                           for c in ('lint', 'unit', 'e2e', 'docs')])
        r = self.review(FLAKY_LIST_CAP='', FLAKY_AGE_LIMIT_DAYS='', TARGET_TRUST_DUE='')
        self.assertEqual(self.trust_line(r), 'Trust Target: green.')
        self.assertIn('- Flaky list: at least 4 Checks (no cap or age limit set).', r.report)

    # Superseded

    def test_superseded_commits_are_counted_by_repo(self):
        self.broke(0.01)
        week(self.prom, 'superseded-commits', now=[({'repo': 'octo-org/a'}, 9.7), ({'repo': 'octo-org/b'}, 2)])
        r = self.review()
        self.assertIn('- Superseded: at least 12 commits (octo-org/a 10, octo-org/b 2), '
                      'left out of Time to Feedback.', r.report)
        self.assertEqual(r.rollup['trust']['superseded'],
                         {'total': 12, 'by_repo': {'octo-org/a': 10, 'octo-org/b': 2}})

    def test_no_superseded_commits_reads_zero(self):
        self.broke(0.01)
        r = self.review()
        self.assertIn('- Superseded: none seen this week.', r.report)
        self.assertEqual(r.rollup['trust']['superseded'], {'total': 0, 'by_repo': {}})

    def test_superseded_commits_are_left_out_of_every_time_to_feedback_from_the_push(self):
        # The fake Prometheus can't tell a selector apart, so read the queries
        # (as test_review.QueryTests does): the Review's own timings of the
        # push leave Superseded commits out, and a section's keeps the
        # superseded label so the section can.
        queries = json.loads((PERF / 'queries.json').read_text())
        timings = [q for q in queries if 'time_to_feedback_from_push_seconds_bucket' in q['query']]
        self.assertTrue(timings)
        for q in timings:
            with self.subTest(q['id']):
                if q.get('section'):
                    self.assertRegex(q['query'], r'sum by \([^)]*\bsuperseded\b[^)]*\)')
                else:
                    self.assertIn('superseded!="true"', q['query'])


if __name__ == '__main__':
    unittest.main()
