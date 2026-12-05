"""ci-watch starts a read every INTERVAL seconds, not INTERVAL seconds after
the last read ended (#1045).

At busy times a read takes about 90 s. Sleeping a whole INTERVAL after it
made a cycle about 2.5 min, so argo_ci_watch_updated_timestamp_seconds was
often more than 180 s old and the board's observer read Degraded with
nothing wrong. Now the sleep is INTERVAL minus the read, at least MIN_REST,
the read's length is published as argo_ci_watch_read_seconds, and a slow
read logs which steps took the time.

The main loop runs for real against the fake curl of test_ci_dep_reason,
with a fake clock that each API call moves on, so a slow API is a slow read.
"""
import os
from pathlib import Path
import re
import subprocess
import unittest

from test_ci_dep_reason import ENGINE, FAKE_CURL, Sandbox, sh

SCRIPT = ENGINE / 'watch/ci-watch.sh'


def rest_fn():
    return re.search(r'^rest\(\) \{\n.*?^\}\n', SCRIPT.read_text(), re.S | re.M)[0]


class Rest(unittest.TestCase):
    def rest(self, took, interval=60, min_rest=5):
        r = sh(rest_fn() + f'rest {took}', {'INTERVAL': str(interval), 'MIN_REST': str(min_rest)})
        self.assertEqual(r.returncode, 0, r.stderr)
        return int(r.stdout)

    def test_a_quick_read_sleeps_the_rest_of_the_interval(self):
        self.assertEqual(self.rest(0), 60)
        self.assertEqual(self.rest(20), 40)

    def test_a_read_as_long_as_the_interval_sleeps_only_the_minimum(self):
        for took in (55, 59, 60, 90, 300):
            with self.subTest(took=took):
                self.assertEqual(self.rest(took), 5)

    def test_a_cycle_is_never_longer_than_needed(self):
        # Property: from the start of one read to the start of the next is
        # the interval, or the read plus the minimum rest, whichever is longer.
        for interval in (1, 30, 60):
            for min_rest in (0, 1, 5):
                for took in range(0, 2 * interval + 3):
                    with self.subTest(interval=interval, min_rest=min_rest, took=took):
                        cycle = took + self.rest(took, interval, min_rest)
                        self.assertEqual(cycle, max(interval, took + min_rest))


# The fake clock: `date +%s` reads it, every API call moves it on STEP
# seconds, and sleep moves it on by what it was asked. The second sleep
# stops the script.
FAKE_DATE = '''#!/bin/sh
case "$*" in
  *%s*) cat "$CLOCK" ;;
  *) echo 2026-11-29T04:00:00Z ;;
esac
'''
SLOW_CURL = '''#!/bin/sh
echo $(($(cat "$CLOCK") + STEP)) >"$CLOCK"
echo x >>"$CALLS"
exec "$(dirname "$0")/curl.real" "$@"
'''
FAKE_SLEEP = '''#!/bin/sh
echo "$1" >>"$SLEEPS"
echo $(($(cat "$CLOCK") + $1)) >"$CLOCK"
n=$(wc -l <"$SLEEPS")
[ "$n" -lt 2 ] || kill $PPID
'''


class Loop(unittest.TestCase):
    def run_loop(self, step):
        sb = Sandbox(self)
        sb.good()
        d = sb.path
        (d / 'bin/curl').rename(d / 'bin/curl.real')
        for name, body in (('curl', SLOW_CURL), ('date', FAKE_DATE), ('sleep', FAKE_SLEEP),
                           ('busybox-extras', '#!/bin/sh\nexit 0\n')):
            (d / 'bin' / name).write_text(body)
            (d / 'bin' / name).chmod(0o755)
        (d / 'clock').write_text('1792141200\n')
        env = {**os.environ, **sb.env, 'NAMESPACE': 'argo-ci', 'RUN_TEMPLATES': 'repo-ci repo-ci-vm',
               'LIMITS': '', 'WWW': str(d / 'www'), 'STATE': str(d / 'idle.json'),
               'LAST_OK': str(d / 'last-ok.json'), 'SVC_STATE': str(d / 'svc.json'), 'DONE_STATE': str(d / 'done.json'),
               'LAPS': str(d / 'laps'), 'INTERVAL': '60', 'MIN_REST': '5',
               'CLOCK': str(d / 'clock'), 'STEP': str(step), 'CALLS': str(d / 'calls'),
               'SLEEPS': str(d / 'sleeps')}
        r = subprocess.run(['sh', str(SCRIPT)], env=env, capture_output=True, text=True, timeout=60)
        sleeps = [int(x) for x in (d / 'sleeps').read_text().split()]
        calls = len((d / 'calls').read_text().split())
        text = (d / 'www/metrics.txt').read_text()
        took = [int(l.split()[1]) for l in text.splitlines() if l.startswith('argo_ci_watch_read_seconds ')]
        return sleeps, calls, took, text, r.stderr

    def test_a_quick_read_is_followed_by_the_rest_of_the_minute(self):
        sleeps, calls, took, text, log = self.run_loop(step=2)
        # Two reads; each made the same calls, half of them each time.
        self.assertEqual(took, [calls])  # 2 s a call, half the calls in each read
        self.assertEqual(sleeps, [60 - took[0]] * 2)
        self.assertIn('# TYPE argo_ci_watch_read_seconds gauge', text)
        self.assertNotIn('slow read', log)

    def test_a_slow_read_is_followed_by_the_minimum_rest_and_says_where_it_went(self):
        sleeps, calls, took, text, log = self.run_loop(step=20)
        self.assertGreaterEqual(took[0], 60)
        self.assertEqual(sleeps, [5, 5])
        self.assertIn(f'slow read: {took[0]}s:', log)
        for step in ('open=', 'pods=', 'failed-pods=', 'finished-runs='):
            self.assertIn(step, log)
        # The steps add up to the read.
        line = [l for l in log.splitlines() if 'slow read' in l][-1]
        self.assertEqual(sum(int(s) for s in re.findall(r'=(\d+)s', line)), took[0])


if __name__ == '__main__':
    unittest.main()
