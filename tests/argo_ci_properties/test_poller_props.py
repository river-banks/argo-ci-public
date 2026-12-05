"""Properties of the github-poller: how its scripts open FIFOs, and the order
it visits the Watched Repos in.

Each property names the bug it would have caught (bugs.tsv); prove.py runs
it on the code from just before that bug's fix and expects it to fail."""
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from hypothesis import given, settings, strategies as st

import props


def script_files():
    """Every file of the Product that can hold shell."""
    return props.product_files('.yaml', '.yml', '.sh')


def one_way_fifo_opens(text):
    """[(line number, line)] of each redirect that opens a path made by
    mkfifo for reading only or writing only."""
    names = set(re.findall(r'mkfifo\s+(?:-m\s*\S+\s+)?"?\$\{?(\w+)', text))
    bad = []
    for name in names:
        op = re.compile(r'(?<![<>&])(\d*)(<>|>>|<|>)\s*"?\$\{?' + re.escape(name) + r'\b')
        for n, line in enumerate(text.splitlines(), 1):
            if line.lstrip().startswith('#'):
                continue
            for m in op.finditer(line):
                if m.group(2) != '<>':
                    bad.append((n, line.strip()))
    return bad


class FifoProperties(unittest.TestCase):
    """busybox ash, the Engine's shell in its Alpine pods, gives up opening a
    FIFO for reading only or writing only when a background job ends during
    the open ("can't open ...: Interrupted system call")."""

    def test_every_fifo_the_engine_makes_is_opened_read_write(self):
        # #827 step 3 (a8b01ed9): the poller's find step opened its ready FIFO
        # with `exec 8<`; a reads job ending mid-open failed it, and the poll
        # hung with reads_done blocked writing to a FIFO with no reader.
        found = {}
        for p in script_files():
            bad = one_way_fifo_opens(p.read_text(errors='replace'))
            if bad:
                found[str(p.relative_to(props.ROOT))] = bad
        self.assertEqual(found, {}, 'a FIFO opened one way (use <> so the open never waits)')

    @settings(max_examples=6)
    @given(st.integers(3, 9), st.sampled_from(['<', '>']))
    def test_why_a_one_way_open_fails_under_busybox_ash_and_read_write_does_not(self, fd, way):
        # The reason for the rule above, shown on this machine's busybox.
        if ['busybox', 'ash'] not in props.shells():
            self.skipTest('no busybox here')
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'f'
            other = 'echo hi >"$1"' if way == '<' else 'cat "$1" >/dev/null'
            # The open runs in a subshell with its own background job, as the
            # find step's did. The other end only exists so a working open
            # would not wait for ever; it is killed before the script ends so
            # it never outlives the test.
            script = (f'mkfifo "$1"; ( sleep 1; {other} ) >/dev/null 2>&1 & other=$!; '
                      f'( sleep 0.1 & exec {fd}{way}"$1" ) && echo opened; kill "$other" 2>/dev/null; :')
            one_way = props.sh(script, str(f), shell=['busybox', 'ash'], timeout=20)
            both = props.sh(f'mkfifo "$1.rw"; ( sleep 0.1 & exec {fd}<>"$1.rw" ) && echo opened', str(f),
                            shell=['busybox', 'ash'], timeout=20)
        self.assertIn('Interrupted system call', one_way.stderr)
        self.assertNotIn('opened', one_way.stdout)
        self.assertEqual(both.stdout.strip(), 'opened', both.stderr)


def poll_interval_seconds():
    """The github-poller CronWorkflow's schedule as seconds between polls."""
    for d in props.docs(props.engine('github-poller.yaml')):
        if d.get('kind') == 'CronWorkflow':
            spec = d['spec']
            sched = (spec.get('schedules') or [spec.get('schedule')])[0]
            m = re.fullmatch(r'(\*|\*/(\d+)) \* \* \* \*', sched.strip())
            if not m:
                # Fail rather than skip: a skip counts as OK and the rotation
                # rule would quietly stop being checked.
                raise AssertionError(f'schedule {sched!r} is not every N minutes; teach this test to read it')
            return 60 * int(m.group(2) or 1)
    raise KeyError('no CronWorkflow in github-poller.yaml')


def rotation_snippet():
    """The poll step's line that starts at a different repo each poll."""
    text = props.engine('github-poller.yaml').read_text()
    m = re.search(r"^[ \t]*repos=\$\(printf '%s\\n' \$repos \| awk .*?'\)$", text, re.M | re.S)
    if not m:
        raise KeyError('no repo rotation in github-poller.yaml')
    return m.group(0)


class RotationProperties(unittest.TestCase):
    """A poll that runs out of time leaves its last repos unpolled, so each
    poll starts at the next repo along."""

    @given(st.lists(st.text('abcdefghij', min_size=1, max_size=6), min_size=2, max_size=12, unique=True),
           st.integers(1_700_000_000, 1_900_000_000))
    def test_over_n_polls_each_of_n_repos_comes_first_once(self, repos, start):
        # bacd3225: the start repo moved every 120 s while the poller runs
        # every 60 s, so two polls in a row started at the same repo and half
        # the repos were never first.
        every = poll_interval_seconds()
        snippet = rotation_snippet()
        firsts = []
        for i in range(len(repos)):
            now = start + i * every
            r = props.sh(f'date() {{ echo {now}; }}\nrepos="$1"\n{snippet}\nprintf "%s\\n" "$repos"',
                         ' '.join(repos))
            order = r.stdout.split()
            self.assertEqual(sorted(order), sorted(repos), f'the poll lost or doubled a repo\n{r.stderr}')
            firsts.append(order[0])
        self.assertEqual(sorted(firsts), sorted(repos), f'every {every}s from {start}: firsts {firsts}')


if __name__ == '__main__':
    unittest.main()
