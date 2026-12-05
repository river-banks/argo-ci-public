"""The CI speed rules in the Performance Review (#841, spec #817 steps 8 and 9 and the
provisional Target), against a fake Prometheus.

Each rule fires on its threshold and stays quiet just below it. Like test_review.py, the
tests judge the Review by its rollup and report only.
"""
import unittest
from datetime import datetime, timezone

import fakes
from test_review import Review, ReviewTests, week

HOST = {'lane': 'pull-host-1'}
PULLHOST1 = {'host': 'pull-host-1', 'lane': 'pull-host-1'}
BAK02 = {'host': 'bak02', 'lane': 'bak02'}


def at(day):
    """REVIEW_TIME for a day, as epoch seconds."""
    return str(int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp()))


class RuleTests(unittest.TestCase):
    healthy_week = ReviewTests.healthy_week

    def setUp(self):
        self.prom = fakes.Prometheus()
        self.url = self.prom.serve()
        self.addCleanup(self.prom.stop)

    def review(self, **env):
        r = Review(self.url, **env).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        return r

    def strategies(self, r):
        return [f['strategy'] for f in r.rollup['findings']]


class SlotRuleTests(RuleTests):
    """More slots on a host only when its claim p95 is over 30 s, and only once the Direct Route is on."""

    def test_fires_over_30_seconds_with_the_direct_route_on(self):
        self.healthy_week()
        week(self.prom, 'host-claim-p95', now=[(HOST, 31)])
        r = self.review()
        self.assertEqual(self.strategies(r), ['raise-host-slots'])
        self.assertEqual(r.rollup['findings'][0]['labels'], HOST)
        self.assertIn('Podman slots', r.report)

    def test_quiet_at_30_seconds(self):
        self.healthy_week()
        week(self.prom, 'host-claim-p95', now=[(HOST, 30)])
        self.assertEqual(self.strategies(self.review()), [])

    def test_quiet_before_the_direct_route_is_on(self):
        self.healthy_week()
        week(self.prom, 'host-claim-p95', now=[(HOST, 120)])
        week(self.prom, 'direct-route-commits', now=[({}, 0)])
        self.assertEqual(self.strategies(self.review()), [])

    def test_a_slow_cluster_start_never_proposes_host_slots(self):
        self.healthy_week()
        week(self.prom, 'host-claim-p95', now=[(HOST, 9)])
        self.prom.week('argo_workflows_ci_time_to_start_seconds_bucket', now=[({'lane': 'plain'}, 300)],
                       prev=[({'lane': 'plain'}, 20)])
        self.assertNotIn('raise-host-slots', self.strategies(self.review()))


class HardwareRuleTests(RuleTests):
    """"Consider hardware" only when the host's work is over half of Time to Feedback and its
    Pressure stayed over the limit during active Runs for two weeks."""

    def starved(self, share=0.6, now=0.3, prev=0.3):
        self.healthy_week()
        week(self.prom, 'host-share-of-feedback', now=[(HOST, share)])
        week(self.prom, 'host-pressure-active', now=[(PULLHOST1, now)], prev=[(PULLHOST1, prev)])

    def test_fires_over_half_with_two_weeks_of_pressure(self):
        self.starved(share=0.51, now=0.26, prev=0.26)
        r = self.review()
        self.assertEqual(self.strategies(r), ['consider-hardware'])
        self.assertIn('Consider hardware', r.report)

    def test_quiet_at_half(self):
        self.starved(share=0.5)
        self.assertEqual(self.strategies(self.review()), [])

    def test_quiet_when_pressure_held_only_this_week(self):
        self.starved(prev=0.24)
        self.assertEqual(self.strategies(self.review()), [])

    def test_quiet_at_the_pressure_limit(self):
        self.starved(now=0.25, prev=0.25)
        self.assertEqual(self.strategies(self.review()), [])

    def test_quiet_without_last_weeks_pressure(self):
        self.starved()
        week(self.prom, 'host-pressure-active', prev=[])
        self.assertEqual(self.strategies(self.review()), [])

    def test_another_hosts_pressure_does_not_count(self):
        self.starved()
        week(self.prom, 'host-pressure-active', now=[(PULLHOST1, 0.05), (BAK02, 0.3)],
             prev=[(PULLHOST1, 0.05), (BAK02, 0.3)])
        self.assertEqual(self.strategies(self.review()), [])


class ProvisionalTargetTests(RuleTests):
    """Median under 3 minutes, p95 under 6, under 2% broke; reset proposed from two weeks of data."""

    def limits(self, r):
        return {x['measurement']: x['met'] for x in r.rollup['provisional_target']['limits']}

    def test_recorded_with_its_reset_date(self):
        self.healthy_week()
        t = self.review().rollup['provisional_target']
        self.assertEqual((t['set'], t['reset_after']), ('2026-11-23', '2026-12-07'))
        self.assertEqual({x['measurement']: x['under'] for x in t['limits']},
                         {'ttf-push-p50': 180, 'ttf-push-p95': 360, 'broken-share': 0.02})

    def test_each_limit_is_missed_at_its_threshold(self):
        self.healthy_week()
        week(self.prom, 'ttf-push-p50', now=[({}, 180)])
        week(self.prom, 'ttf-push-p95', now=[({}, 360)])
        self.prom.week('result="broke"', now=[({}, 0.02)])
        r = self.review()
        self.assertEqual(self.limits(r), {'ttf-push-p50': False, 'ttf-push-p95': False, 'broken-share': False})
        self.assertIn('180s against under 180s: missed', r.report)

    def test_each_limit_is_met_just_below(self):
        self.healthy_week()
        week(self.prom, 'ttf-push-p50', now=[({}, 179.9)])
        week(self.prom, 'ttf-push-p95', now=[({}, 359.9)])
        self.prom.week('result="broke"', now=[({}, 0.0199)])
        r = self.review()
        self.assertEqual(self.limits(r), {'ttf-push-p50': True, 'ttf-push-p95': True, 'broken-share': True})

    def test_no_data_is_not_met(self):
        self.healthy_week()
        week(self.prom, 'ttf-push-p50', now=[])
        r = self.review()
        self.assertIsNone(self.limits(r)['ttf-push-p50'])
        self.assertIn('no data yet', r.report)

    def test_reset_is_proposed_from_two_weeks_of_data_on_the_reset_date(self):
        self.healthy_week()
        week(self.prom, 'ttf-push-p50', now=[({}, 150)], prev=[({}, 200)])
        week(self.prom, 'ttf-push-p95', now=[({}, 400)], prev=[({}, 330)])
        r = self.review(REVIEW_TIME=at('2026-12-07'))
        reset = {x['measurement']: x['under'] for x in r.rollup['provisional_target']['reset']}
        self.assertEqual(reset, {'ttf-push-p50': 210, 'ttf-push-p95': 420, 'broken-share': 0.005})
        self.assertIn('Reset proposed', r.report)

    def test_no_reset_the_day_before(self):
        self.healthy_week()
        r = self.review(REVIEW_TIME=str(int(at('2026-12-07')) - 1))
        self.assertIsNone(r.rollup['provisional_target']['reset'])
        self.assertIn('on or after 2026-12-07', r.report)

    def test_no_reset_with_one_week_of_data(self):
        self.healthy_week()
        week(self.prom, 'ttf-push-p95', prev=[])
        r = self.review(REVIEW_TIME=at('2026-12-14'))
        self.assertIsNone(r.rollup['provisional_target']['reset'])

    def test_a_missed_limit_heads_the_report_when_no_strategy_fires(self):
        self.healthy_week()
        week(self.prom, 'ttf-push-p50', now=[({}, 400)], prev=[({}, 400)])
        week(self.prom, 'ttf-push-p95', now=[({}, 800)], prev=[({}, 800)])
        for day in ('2026-11-30', '2026-12-07'):  # before the reset date, and on it
            r = self.review(REVIEW_TIME=at(day))
            self.assertEqual(self.strategies(r), [])
            headline = r.report.splitlines()[2]
            self.assertIn('provisional Target is missed', headline)
            self.assertNotIn('Nothing to', headline)


class RulesEvaluatedTests(RuleTests):
    """Every week the report says how the slot, hardware and provisional Target rules came out (#841)."""

    def rules(self, r):
        return r.report.split('## Rules evaluated\n')[1].split('\n\n')[0].splitlines()

    def test_a_quiet_week_lists_each_rule_as_not_fired(self):
        self.healthy_week()
        self.assertEqual(self.rules(self.review()), ['- raise-host-slots: not fired',
                                                     '- consider-hardware: not fired',
                                                     '- Provisional Target: met'])

    def test_a_fired_rule_says_where(self):
        self.healthy_week()
        week(self.prom, 'host-claim-p95', now=[(HOST, 31)])
        week(self.prom, 'ttf-push-p95', now=[({}, 400)])
        rules = self.rules(self.review())
        self.assertIn('- raise-host-slots: fired (pull-host-1 Lane)', rules)
        self.assertIn('- Provisional Target: missed (Time to Feedback from the push, p95)', rules)

    def test_a_rule_without_data_names_the_query(self):
        self.healthy_week()
        week(self.prom, 'host-pressure-active', now=[])
        week(self.prom, 'ttf-push-p50', now=[])
        rules = self.rules(self.review())
        self.assertIn('- consider-hardware: no data yet from Host Pressure while Runs are active '
                      '(worst of CPU, memory and IO) (host-pressure-active)', rules)
        self.assertIn('- Provisional Target: no data yet from Time to Feedback from the push, median '
                      '(ttf-push-p50)', rules)


del ReviewTests  # its tests run from test_review.py

if __name__ == '__main__':
    unittest.main()
