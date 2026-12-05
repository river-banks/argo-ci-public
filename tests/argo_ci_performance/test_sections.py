"""The Performance Review's sections: how review.sh composes them.

Each section (speed, trust, Double Runs) is a jq file in
engine/performance/sections/ that reads one JSON document (the week's
query results, the Targets with their due dates, the Overlay's Review
settings, earlier rollups) and gives back report lines and a rollup entry.
These tests swap in scripted sections and judge review.sh only by the
report and rollup it writes. The real sections are tested by their own
tickets (#1245; #1247 and #1248 in trust/).
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fakes  # noqa: E402
import test_review  # noqa: E402
from test_review import Review  # noqa: E402

# A section that says what it was given: every key of its input, the new
# Overlay values, and the per-repo Time to Feedback series it can read.
ECHO = r'''
{lines: ["## \($name)",
         "keys: \(keys | join(","))",
         "settings: \(.settings | tojson)",
         "due: \(.targets.due | tojson)",
         "buckets: \(.results["ttf-push-buckets.now"] | length)"],
 rollup: {name: $name, settings: .settings}}
'''


def sections(**bodies):
    """A sections folder: each of speed, trust and doubles from bodies, else empty."""
    d = Path(tempfile.mkdtemp())
    for name in ('speed', 'trust', 'doubles'):
        body = bodies.get(name, '{lines: [], rollup: null}')
        (d / f'{name}.jq').write_text(f'"{name}" as $name | ' + body)
    return str(d)


class SectionTests(unittest.TestCase):
    def setUp(self):
        self.prom = fakes.Prometheus()
        self.url = self.prom.serve()
        self.addCleanup(self.prom.stop)
        test_review.ReviewTests.healthy_week(self)

    def test_every_shipped_section_adds_its_heading_and_rollup(self):
        # Stream zero shipped each section empty; speed (#1245) and
        # trust/doubles (#1247, #1248) now fill theirs.
        r = Review(self.url).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        for heading in ('## Speed', '## Trust', '## Double Runs'):
            self.assertIn(heading, r.report)
        self.assertLessEqual({'speed', 'trust', 'doubles'}, set(r.rollup))

    def test_sections_follow_the_headline_in_order_and_keep_their_rollup(self):
        r = Review(self.url, SECTIONS_DIR=sections(speed=ECHO, trust=ECHO, doubles=ECHO)).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        lines = r.report.splitlines()
        self.assertTrue(lines[2].startswith('Nothing to report'), lines[:4])
        heads = [i for i, line in enumerate(lines) if line in ('## speed', '## trust', '## doubles')]
        self.assertEqual([lines[i] for i in heads], ['## speed', '## trust', '## doubles'])
        self.assertEqual(heads[0], 4)
        self.assertEqual(r.rollup['speed']['name'], 'speed')
        self.assertEqual(r.rollup['doubles']['name'], 'doubles')
        self.assertIn('keys: history,install,now,queries,results,settings,targets,week', r.report)

    def test_overlay_values_reach_every_section(self):
        r = Review(self.url, SECTIONS_DIR=sections(trust=ECHO),
                   JUDGED_REPO_PUSHES='20', FLAKY_LIST_CAP='3', FLAKY_AGE_LIMIT_DAYS='7',
                   TARGET_TRUST_DUE='2026-12-31', TARGET_SPEED_DUE='2027-01-31',
                   TARGET_PORTABLE_DUE='2027-01-31', TARGET_SECOND_INSTALL_DUE='2027-02-28').run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        self.assertEqual(r.rollup['trust']['settings'],
                         {'judged_repo_pushes': 20, 'flaky_list_cap': 3, 'flaky_age_limit_days': 7})
        self.assertIn('due: {"trust":"2026-12-31","speed":"2027-01-31",'
                      '"portable":"2027-01-31","second_install":"2027-02-28"}', r.report)

    def test_unset_values_reach_sections_as_null(self):
        # An Install that sets none of them gets the Review it had.
        r = Review(self.url, SECTIONS_DIR=sections(speed=ECHO)).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        self.assertEqual(r.rollup['speed']['settings'],
                         {'judged_repo_pushes': None, 'flaky_list_cap': None, 'flaky_age_limit_days': None})
        self.assertIn('due: {"trust":null,"speed":null,"portable":null,"second_install":null}', r.report)

    def test_section_queries_reach_their_section_only(self):
        # Per-repo Time to Feedback from the push, by route and VM Run, in
        # buckets: the section reads it; the Review's own measurements,
        # findings and "No data" list never list a section's query.
        self.prom.week(fakes.TTF_PUSH, by='le, repo, vm, route, superseded', now=[
            ({'le': '180', 'repo': 'octo-org/a', 'vm': 'false', 'route': 'direct', 'superseded': 'false'}, 30),
            ({'le': '+Inf', 'repo': 'octo-org/a', 'vm': 'false', 'route': 'direct', 'superseded': 'false'}, 31)])
        r = Review(self.url, SECTIONS_DIR=sections(speed=ECHO)).run()
        self.assertEqual(r.proc.returncode, 0, r.proc.stderr)
        self.assertIn('buckets: 2', r.report)
        section_ids = {q['id'] for q in json.loads((Path(Review(self.url).env['QUERIES'])).read_text())
                       if q.get('section')}
        self.assertTrue(section_ids)
        self.assertFalse(section_ids & {m['id'] for m in r.rollup['measurements']})
        self.assertFalse(section_ids & set(r.rollup['missing']))

    def test_a_section_that_fails_fails_the_run(self):
        # Silence must not look like good news: a section that can't read a
        # measurement it needs stops the Review rather than leaving its
        # lines out.
        r = Review(self.url, SECTIONS_DIR=sections(doubles='error("no attempts series")')).run()
        self.assertNotEqual(r.proc.returncode, 0)
        self.assertIn('no attempts series', r.proc.stderr)
        self.assertFalse((r.out / 'report.md').exists())

    def test_a_section_must_print_exactly_one_object(self):
        # Two outputs would print the section's lines twice and keep only the
        # last rollup; none would leave the section out with no word why.
        for body, printed in (('({lines: ["a"], rollup: 1}, {lines: ["b"], rollup: 2})', '2 value(s)'),
                              ('empty', '0 value(s)')):
            with self.subTest(printed=printed):
                r = Review(self.url, SECTIONS_DIR=sections(speed=body)).run()
                self.assertNotEqual(r.proc.returncode, 0)
                self.assertIn('section speed: must print one', r.proc.stderr)
                self.assertIn(printed, r.proc.stderr)
                self.assertFalse((r.out / 'report.md').exists())

    def test_a_missing_section_file_fails_the_run(self):
        d = sections()
        (Path(d) / 'trust.jq').unlink()
        r = Review(self.url, SECTIONS_DIR=d).run()
        self.assertNotEqual(r.proc.returncode, 0)
        self.assertIn('trust.jq', r.proc.stderr)


if __name__ == '__main__':
    unittest.main()
