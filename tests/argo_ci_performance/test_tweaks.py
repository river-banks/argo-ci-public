"""Tweak tracking: the Performance Review reads merged `perf-tweak` pull
requests, marks each merge on the dashboards, judges it by the signal its
Strategy names, and flags a Strategy that has failed twice.

run.sh runs this. review.sh is run with the Tweaks and the earlier weeks'
rollups it is given; job.sh is run against a fake GitHub and Grafana. Both
are judged by what they write.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fakes  # noqa: E402
import test_job  # noqa: E402
import test_review as base  # noqa: E402

NOW = datetime(2026, 11, 2, 7, 0, tzinfo=timezone.utc)


def iso(days_ago):
    return (NOW - timedelta(days=days_ago)).strftime('%Y-%m-%dT%H:%M:%SZ')


def tweak(number, days_ago, strategy='raise-parallelism', series=''):
    return {'number': number, 'title': f'Tweak {number}', 'merged_at': iso(days_ago),
            'strategy': strategy, 'series': series, 'url': f'https://example.org/pull/{number}'}


def rollup(week, tts=None, tweaks=()):
    return {'version': 1, 'week': week, 'install': 'example', 'findings': [], 'missing': [],
            'measurements': [{'id': 'tts-p95', 'labels': base.PLAIN, 'value': tts}] if tts is not None else [],
            'tweaks': list(tweaks)}


def verdict(number, strategy, outcome):
    return {'number': number, 'strategy': strategy, 'verdict': outcome}


class ReviewWithTweaks(unittest.TestCase):
    def setUp(self):
        self.prom = fakes.Prometheus()
        self.url = self.prom.serve()
        self.addCleanup(self.prom.stop)
        t = base.ReviewTests('test_quiet_week_says_nothing_to_report')
        t.prom = self.prom
        t.healthy_week()

    def review(self, tweaks=(), history=(), tts_now=100, tts_prev=300):
        self.prom.week(base.TTS, now=[(base.PLAIN, tts_now), (base.VM, 60)], prev=[(base.PLAIN, tts_prev), (base.VM, 58)])
        d = Path(tempfile.mkdtemp())
        (d / 'tweaks.json').write_text(json.dumps(list(tweaks)))
        (d / 'history').mkdir()
        for r in history:
            (d / 'history' / f'{r["week"]}.json').write_text(json.dumps(r))
        r = base.Review(self.url, week='2026-W45', TWEAKS_FILE=str(d / 'tweaks.json'),
                        HISTORY_DIR=str(d / 'history'), REVIEW_TIME=str(int(NOW.timestamp()))).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        return r

    def verdicts(self, r):
        return {t['number']: t['verdict'] for t in r.rollup['tweaks']}

    def test_verdict_improved_against_the_signal_the_strategy_names(self):
        r = self.review([tweak(7, 9)], [rollup('2026-W42', tts=300)], tts_now=100)
        self.assertEqual(self.verdicts(r), {7: 'improved'})
        t = r.rollup['tweaks'][0]
        self.assertEqual((t['strategy'], t['measurement'], t['before'], t['after']), ('raise-parallelism', 'tts-p95', 300, 100))
        self.assertIn('#7', r.report)
        self.assertIn('improved', r.report)

    def test_verdict_no_change(self):
        r = self.review([tweak(7, 9)], [rollup('2026-W42', tts=100)], tts_now=104)
        self.assertEqual(self.verdicts(r), {7: 'no change'})

    def test_verdict_worse(self):
        r = self.review([tweak(7, 9)], [rollup('2026-W42', tts=100)], tts_now=250)
        self.assertEqual(self.verdicts(r), {7: 'worse'})

    def test_the_tweaks_series_picks_which_measurement_is_judged(self):
        history = [rollup('2026-W42', tts=300)]
        history[0]['measurements'].append({'id': 'tts-p95', 'labels': base.VM, 'value': 60})
        r = self.review([tweak(7, 9, series='lane=vm')], history, tts_now=100)
        # The vm Lane went 60 to 60: the plain Lane's improvement is not this Tweak's.
        self.assertEqual(self.verdicts(r), {7: 'no change'})

    def test_a_tweak_is_judged_once_a_whole_week_follows_its_merge(self):
        r = self.review([tweak(7, 3)], [rollup('2026-W42', tts=300)], tts_now=100)
        self.assertEqual(self.verdicts(r), {})

    def test_a_judged_tweak_is_not_judged_again(self):
        history = [rollup('2026-W44', tts=100, tweaks=[verdict(7, 'raise-parallelism', 'improved')])]
        r = self.review([tweak(7, 12)], history, tts_now=100)
        self.assertEqual(self.verdicts(r), {})

    def test_a_strategy_that_failed_twice_is_flagged(self):
        history = [rollup('2026-W42', tts=100, tweaks=[verdict(5, 'raise-parallelism', 'no change')]),
                   rollup('2026-W44', tts=100)]
        r = self.review([tweak(7, 9)], history, tts_now=250)   # worse: the second failure
        self.assertEqual(r.rollup['flags'], [{'strategy': 'raise-parallelism', 'failed': [5, 7]}])
        self.assertIn('failed twice', r.report)

    def test_a_strategy_that_failed_once_is_not_flagged(self):
        history = [rollup('2026-W42', tts=100, tweaks=[verdict(5, 'raise-parallelism', 'improved')])]
        r = self.review([tweak(7, 9)], history, tts_now=250)
        self.assertEqual(r.rollup['flags'], [])

    def test_annotations_for_every_merged_tweak(self):
        r = self.review([tweak(7, 9), tweak(8, 2)], [rollup('2026-W42', tts=300)])
        notes = json.loads((r.out / 'annotations.json').read_text())
        self.assertEqual([n['tags'] for n in notes], [['perf-tweak', 'pr-7'], ['perf-tweak', 'pr-8']])
        self.assertEqual(notes[0]['time'], int((NOW - timedelta(days=9)).timestamp()) * 1000)
        self.assertIn('Tweak 7', notes[0]['text'])
        self.assertIn('raise-parallelism', notes[0]['text'])


class JobWithTweaks(test_job.JobBase):
    """The job end to end: it finds the Tweaks on GitHub, and the earlier
    rollups in the Config Repo, and marks the merges on Grafana."""

    def setUp(self):
        super().setUp()
        self.grafana = fakes.Grafana()
        self.grafana_url = self.grafana.serve()
        self.addCleanup(self.grafana.stop)
        self.gh.pulls = [
            {'number': 7, 'title': 'Raise the plain slots', 'merged_at': iso(9), 'state': 'closed',
             'body': 'Strategy: raise-parallelism\nSeries: lane=plain\n', 'labels': [{'name': 'perf-tweak'}],
             'html_url': 'https://example.org/pull/7'},
            {'number': 8, 'title': 'Unrelated', 'merged_at': iso(9), 'state': 'closed', 'body': '',
             'labels': [{'name': 'docs'}], 'html_url': 'https://example.org/pull/8'},
            {'number': 9, 'title': 'Closed unmerged', 'merged_at': None, 'state': 'closed',
             'body': 'Strategy: split-check', 'labels': [{'name': 'perf-tweak'}], 'html_url': 'https://example.org/pull/9'},
        ]

    def run_job(self, **env):
        env.setdefault('GRAFANA_TOKEN', 'grafana-token')
        return super().run_job(week='2026-W45', REVIEW_TIME=str(int(NOW.timestamp())),
                               GRAFANA_URL=self.grafana_url, **env)

    def test_merges_are_annotated_once(self):
        p = self.run_job()
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('annotation', p.stdout)
        self.assertIn('Tweak #7', p.stdout)
        self.assertNotIn('Unrelated', p.stdout)
        self.assertEqual([a['tags'] for a in self.grafana.posts], [['perf-tweak', 'pr-7']])
        self.assertEqual(self.run_job().returncode, 0)
        self.assertEqual(len(self.grafana.posts), 1)

    def test_without_a_grafana_token_the_annotations_are_only_printed(self):
        p = self.run_job(GRAFANA_TOKEN='')
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn('Tweak #7', p.stdout)
        self.assertEqual(self.grafana.posts, [])

    def test_verdict_lands_in_the_rollup_kept_in_the_config_repo(self):
        self.gh.files['performance/rollups/2026-W42.json'] = {
            'content': json.dumps(rollup('2026-W42', tts=300)), 'sha': 'old'}
        # tts-p95 plain is 300 this week in setUp's scripted week; script an improvement.
        self.prom.week(base.TTS, now=[(base.PLAIN, 100), (base.VM, 60)], prev=[(base.PLAIN, 300), (base.VM, 58)])
        self.prom.week(base.TTF, now=[(base.PLAIN, 200), (base.VM, 900)], prev=[(base.PLAIN, 420), (base.VM, 910)])
        p = self.run_job()
        self.assertEqual(p.returncode, 0, p.stderr)
        kept = json.loads(self.gh.files['performance/rollups/2026-W45.json']['content'])
        self.assertEqual([(t['number'], t['verdict']) for t in kept['tweaks']], [(7, 'improved')])
        self.assertIn('#7', self.gh.issues[0]['body'])

    def test_only_reads_pull_requests(self):
        self.assertEqual(self.run_job().returncode, 0)
        self.assertTrue(all('/pulls' not in p for _, p, _ in self.gh.writes))
        self.assertEqual(self.gh.token_requests[-1]['permissions'],
                         {'issues': 'write', 'contents': 'write', 'pull_requests': 'read'})


if __name__ == '__main__':
    unittest.main()
