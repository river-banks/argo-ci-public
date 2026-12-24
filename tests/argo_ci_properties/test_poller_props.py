"""Properties of the github-poller: how its scripts open FIFOs, and the order
it visits the Watched Repos in.

Each property names the bug it would have caught (bugs.tsv); prove.py runs
it on the code from just before that bug's fix and expects it to fail."""
import time
import json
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
            # Since #34 the schedule is the Overlay's poller-schedule: read
            # the Engine's default for it.
            if sched.strip() == '$(POLLER_SCHEDULE)':
                values = next(v for v in props.docs(props.engine('overlay-values.yaml')) if v.get('kind') == 'ConfigMap')
                sched = values['data']['poller-schedule']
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
           st.integers(1_700_000_000, 1_900_000_000),
           st.sampled_from([None, 1, 2, 3, 5, 10, 15]))
    def test_over_n_polls_each_of_n_repos_comes_first_once(self, repos, start, minutes):
        # bacd3225: the start repo moved every 120 s while the poller runs
        # every 60 s, so two polls in a row started at the same repo and half
        # the repos were never first. Since #34 the schedule is the
        # Overlay's poller-schedule: the Engine's default (None), and
        # slower ones an Overlay may set, where a start that moved once a
        # minute left most repos never first (*/5 and 10 repos: two).
        if minutes is None:
            every = poll_interval_seconds()
            sched = '* * * * *' if every == 60 else f'*/{every // 60} * * * *'
        else:
            every = 60 * minutes
            sched = '* * * * *' if minutes == 1 else f'*/{minutes} * * * *'
        snippet = rotation_snippet()
        firsts = []
        for i in range(len(repos)):
            now = start + i * every
            r = props.sh(f'POLLER_SCHEDULE="{sched}"\ndate() {{ echo {now}; }}\nrepos="$1"\n{snippet}\nprintf "%s\\n" "$repos"',
                         ' '.join(repos))
            order = r.stdout.split()
            self.assertEqual(sorted(order), sorted(repos), f'the poll lost or doubled a repo\n{r.stderr}')
            firsts.append(order[0])
        self.assertEqual(sorted(firsts), sorted(repos), f'{sched!r}, every {every}s from {start}: firsts {firsts}')

TAKEN = re.compile(r"""^\s*if printf '%s(\\n)?' "\$(runs|run_names)" \| """
                   r"""(grep -qxF "\$name"|jq -e --arg n "\$name" 'any\(\.\[\]; \.name == \$n\)' >/dev/null); then$""")


def taken_name_branch():
    """The poller's shell between "this commit's run name is taken" and the
    supersede it falls through to: empty before #257."""
    lines = props.engine('github-poller.yaml').read_text().splitlines()
    starts = [i for i, l in enumerate(lines) if TAKEN.match(l)]
    assert len(starts) == 1, 'the name-taken branch moved; update this test'
    end = next(i for i in range(starts[0] + 1, len(lines)) if lines[i].strip() == 'supersede')
    return '\n'.join(lines[starts[0] + 1:end])


def refused_run_deleted(item, run):
    """Whether the name-taken branch deletes the run (item: its entry in the
    poller's runs list; run: the object kube returns for it), and the body
    of the DELETE."""
    with tempfile.TemporaryDirectory() as t:
        Path(t, 'run.json').write_text(json.dumps(run))
        script = (f'T={t}\n'
                  'kube() { [ "$1" = -X ] || { cat "$T/run.json"; return; }\n'
                  '  while [ $# -gt 0 ]; do [ "$1" = -d ] && printf "%s" "$2" >"$T/deleted"; shift; done; }\n'
                  'supersede() { :; }\nraise_fast() { :; }\n'
                  'for _ in 1; do\n' + taken_name_branch() + '\ndone\n')
        r = props.sh(script, env={'PATH': '/usr/bin:/bin', 'runs': json.dumps([item]),
                                  'name': item['name'], 'url': 'https://k/runs'})
        assert r.returncode == 0, r.stderr
        p = Path(t, 'deleted')
        return (True, json.loads(p.read_text())) if p.exists() else (False, None)


@st.composite
def ended_runs(draw):
    # Half the runs have a refused run's shape, so both sides are met often.
    shaped = draw(st.booleans())
    phase = draw(st.sampled_from(['Failed', 'Error'] if shaped else ['Failed', 'Error', 'Succeeded', 'Running']))
    completed = shaped or draw(st.booleans())
    skip = not shaped and draw(st.booleans())
    pods = 0 if shaped else draw(st.integers(0, 2))
    compressed = '' if shaped else draw(st.sampled_from(['', '', 'H4sIAAAA']))
    offload = '' if shaped else draw(st.sampled_from(['', '', 'v1']))
    age = draw(st.integers(0, 3600))
    created = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - age))
    nodes = {f'n{i}': {'type': 'Pod'} for i in range(pods)}
    nodes['root'] = {'type': draw(st.sampled_from(['DAG', 'Steps']))}
    item = {'name': 'repo-ci-abc', 'skip': skip,
            'labels': {'workflows.argoproj.io/completed': 'true' if completed else 'false',
                       'workflows.argoproj.io/phase': phase}}
    run = {'metadata': {'name': 'repo-ci-abc', 'uid': 'u-1', 'resourceVersion': '42', 'creationTimestamp': created},
           'status': {'nodes': nodes, 'compressedNodes': compressed, 'offloadNodeStatusVersion': offload,
                      'message': 'spec refused'}}
    refused = (completed and phase in ('Failed', 'Error') and not skip and pods == 0
               and not compressed and not offload and age >= 610)
    kept = not (completed and phase in ('Failed', 'Error') and not skip and pods == 0
                and not compressed and not offload and age >= 590)
    return item, run, refused, kept




class RefusedRunProperties(unittest.TestCase):
    # #257: a run Argo refused (it failed before any step ran: an invalid
    # spec, a template missing in an outage) posted nothing, and its name was
    # taken, so the poller never started the commit again (17 Oct 2026: eight
    # PR heads stuck). The poller now deletes such a run, 10 minutes old or
    # more, with uid and resourceVersion preconditions, and starts it afresh.
    @given(ended_runs())
    def test_a_refused_run_ten_minutes_old_is_deleted_and_no_other_run_is(self, case):
        item, run, refused, kept = case
        deleted, body = refused_run_deleted(item, run)
        if refused:
            self.assertTrue(deleted, 'a run that failed before any step ran is never started again')
            self.assertEqual(body, {'preconditions': {'uid': 'u-1', 'resourceVersion': '42'}})
        if kept:
            self.assertFalse(deleted)

if __name__ == '__main__':
    unittest.main()
