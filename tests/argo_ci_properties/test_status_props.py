"""Properties of what a commit's GitHub Statuses say: the argo-ci/all sum
(github.sh's sum_summary), the line a failed Check's status quotes and the
case-seconds lines a passing Check keeps (check-result.sh).

Each property names the bug it would have caught (bugs.tsv); prove.py runs
it on the code from just before that bug's fix and expects it to fail."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from hypothesis import assume, given, strategies as st

import props

RUN = 'https://argo/run-1'
PARENT = 'https://argo/parent'


def sum_summary(stdin, run='Succeeded', parent='', broke='CI broke: see the run', shell=None):
    src = props.function(props.configmap('scripts.yaml', 'github.sh'), 'sum_summary')
    r = props.sh(src + 'sum_summary "$1" "$2" "$3"', run, parent, broke, stdin=stdin, shell=shell)
    lines = r.stdout.split('\n')
    return (lines[0], lines[1] if len(lines) > 1 else '', r)


names = st.text('abcdefghijklmnopqrstuvwxyz0123456789-_', min_size=1, max_size=12)
states = st.sampled_from(['success', 'failure', 'error', 'pending'])
descriptions = st.one_of(
    st.just(''),
    st.sampled_from(['Passed', 'Did not finish. CI broke at clone: x', 'CI broke at checks: y',
                     'Stopped before it finished (newer commit)', 'superseded by abc', 'Not passed: z']),
    st.text(st.characters(min_codepoint=32, max_codepoint=126), max_size=40))


@st.composite
def status_lists(draw, max_size=8):
    ctx = draw(st.lists(names, max_size=max_size, unique=True))
    if draw(st.booleans()):
        ctx = ['setup'] + [c for c in ctx if c != 'setup']
    return [{'context': f'argo-ci/{c}', 'state': draw(states), 'description': draw(descriptions),
             'target_url': draw(st.sampled_from([RUN, RUN, PARENT, 'https://argo/other'])),
             'id': i} for i, c in enumerate(ctx)]


@st.composite
def unreadable(draw):
    """What a failed or cut-off Statuses read leaves on the pipe."""
    good = json.dumps(draw(status_lists(max_size=4)))
    return draw(st.one_of(
        st.just(''),
        st.just('\n'),
        # Cut off part way (a dropped connection): never the whole list.
        st.integers(0, max(0, len(good) - 1)).map(lambda n: good[:n]),
        st.sampled_from(['{"message":"Bad credentials"}', '{"message":"API rate limit exceeded"}', 'null',
                         '<html>502 Bad Gateway</html>', 'curl: (28) Operation timed out', '[1, 2]',
                         '["argo-ci/a"]', good + good]),
        st.text(max_size=30).filter(lambda t: not t.strip().startswith('[')),
    ))


class SummaryProperties(unittest.TestCase):
    """sum_summary: the one Status that gates a merge."""

    @given(unreadable(), st.sampled_from(['Succeeded', 'Failed', 'Error']), st.sampled_from(props.shells()))
    def test_a_read_that_is_not_one_list_of_statuses_is_never_green(self, stdin, run, shell):
        # #275: an empty read summed to "All  checks passed", a green argo-ci/all.
        try:
            parsed = json.loads(stdin)
            assume(not (isinstance(parsed, list) and all(isinstance(x, dict) for x in parsed)))
        except ValueError:
            pass
        state, message, r = sum_summary(stdin, run=run, shell=shell)
        self.assertNotEqual(state, 'success', f'{stdin!r} summed to {state} {message!r}\n{r.stderr}')

    @given(status_lists(), st.sampled_from(['Succeeded', 'Failed', 'Error']),
           st.sampled_from(['', PARENT]), st.sampled_from(props.shells()))
    def test_green_exactly_when_the_run_succeeded_and_every_status_passed(self, statuses, run, parent, shell):
        state, message, r = sum_summary(json.dumps(statuses), run=run, parent=parent, shell=shell)
        all_passed = all(s['state'] == 'success' for s in statuses)
        self.assertEqual(state == 'success', run == 'Succeeded' and all_passed, (statuses, run, message, r.stderr))
        if state == 'success':
            n = len([s for s in statuses if s['context'] != 'argo-ci/setup'])
            self.assertEqual(message, f'All {n} checks passed' if n else 'No checks needed for this change')

    @given(status_lists(), st.sampled_from(['Succeeded', 'Failed', 'Error']),
           st.sampled_from(['', PARENT]), st.sampled_from(props.shells()))
    def test_a_failed_check_is_always_the_prs_to_fix(self, statuses, run, parent, shell):
        # A check that ran and failed is never hidden behind "CI broke":
        # ci-rerun would retry a real failure.
        assume(any(s['state'] == 'failure' for s in statuses))
        state, message, _ = sum_summary(json.dumps(statuses), run=run, parent=parent, shell=shell)
        self.assertEqual(state, 'failure')
        self.assertTrue(message.startswith('Not passed: '), message)

    @given(status_lists(), st.sampled_from(['Succeeded', 'Failed']), st.text(min_size=0, max_size=300),
           st.sampled_from(props.shells()))
    def test_the_description_is_one_line_of_at_most_140_characters(self, statuses, run, broke, shell):
        broke = broke.replace('\n', ' ').replace('\x00', '')
        state, message, r = sum_summary(json.dumps(statuses), run=run, broke=broke, shell=shell)
        self.assertIn(state, ('success', 'failure', 'error'), r.stderr)
        self.assertLessEqual(len(message.encode()), 140)
        self.assertEqual(r.stdout.count('\n'), 2, r.stdout)


def why_block():
    """The few lines that pick a failed Check's status line: check-result.sh
    now, an inline block of repo-ci.yaml before 18 Oct. Both read
    /tmp/check.log and write /tmp/why."""
    try:
        src = props.configmap('scripts.yaml', 'check-result.sh')
    except KeyError:
        src = props.engine('repo-ci.yaml').read_text()
    lines = src.split('\n')
    start = next(i for i, l in enumerate(lines) if "sed 's/[^[:print:]]//g" in l and '/tmp/lines' in l)
    end = next(i for i in range(start, len(lines)) if '>/tmp/why' in lines[i])
    block = lines[start:end + 1]
    pad = min(len(l) - len(l.lstrip()) for l in block if l.strip())
    return '\n'.join(l[pad:] for l in block) + '\n'


def why(log, shell=None):
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / 'check.log').write_text(log, newline='')
        r = props.sh(why_block().replace('/tmp/', f'{d}/'), stdin='', shell=shell)
        return (Path(d) / 'why').read_text().rstrip('\n'), r


# Log lines with no error word and no level: what most of a log is.
quiet = st.text('abcdghjkmpqsvwxyz0123456789 .:-', min_size=1, max_size=40).filter(
    lambda t: t.strip() and not re.search(r'fail|error|denied|not found|no such|cannot|unable|timed out|refused', t, re.I))
words = st.text('abcdghjkmpqsvwxyz', min_size=1, max_size=10)
ident = st.from_regex(r'\A[a-z][a-z0-9_]{0,12}\Z')


class FailedLineProperties(unittest.TestCase):
    """The line a failed Check's GitHub status quotes."""

    @given(st.lists(quiet, max_size=6), words, st.lists(quiet, max_size=4),
           st.sampled_from(['WARN', 'WARNING', 'INFO', 'DEBUG', 'warn', 'info']),
           st.sampled_from(['denied_parameters', 'no such key', 'error count 0', 'unable to', 'refused']),
           st.booleans(), st.lists(quiet, max_size=4), st.sampled_from(props.shells()))
    def test_a_fail_line_beats_a_later_log_warning(self, before, what, mid, level, word, bracket, after, shell):
        # #130: a Check's status quoted a harmless [WARN] line from the tool
        # it ran (it named denied_parameters) instead of the FAIL line.
        fail = f'FAIL: {what}'
        warn = f'2026-10-14T12:00:00Z [{level}] {word}' if bracket else f'{level}: {word}'
        log = '\n'.join(before + [fail] + mid + [warn] + after) + '\n'
        got, r = why(log, shell)
        self.assertEqual(got, fail, (log, r.stderr))

    @given(st.lists(quiet, max_size=5), st.lists(st.tuples(ident, ident, words), min_size=1, max_size=3, unique_by=lambda t: t[0]),
           st.integers(1, 40), st.sampled_from(['FAIL', 'ERROR']), st.sampled_from(props.shells()))
    def test_a_failed_unittest_names_its_first_failing_test_and_that_tests_own_exception(
            self, before, failing, ran, kind, shell):
        # #151: the status said only "FAILED (failures=1)", which names no test.
        out = list(before)
        for test, cls, msg in failing:
            out += ['=' * 70, f'{kind}: test_{test} (tests.test_{cls}.T.test_{test})', '-' * 70,
                    'Traceback (most recent call last):', f'  File "tests/test_{cls}.py", line 9, in test_{test}',
                    f'AssertionError: {msg}']
        out += ['-' * 70, f'Ran {ran} tests in 0.1s', '', f'FAILED (failures={len(failing)})']
        got, r = why('\n'.join(out) + '\n', shell)
        test, _, msg = failing[0]
        self.assertEqual(got, f'{kind}: test_{test}: AssertionError: {msg}', ('\n'.join(out), r.stderr))

    @given(st.lists(st.text(max_size=60), min_size=1, max_size=8), st.sampled_from(props.shells()))
    def test_the_line_is_safe_inside_argo_templating(self, lines, shell):
        # Argo substitutes the status into a parameter: no quotes, backslashes,
        # braces or control characters, and at most 200 characters.
        log = '\n'.join(l.replace('\x00', '') for l in lines) + '\n'
        got, r = why(log, shell)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('\n', got)
        self.assertLessEqual(len(got.encode()), 200)
        self.assertFalse(re.search(r'["\\{}\x00-\x1f\x7f]', got), got)


def kept(log, shell=None):
    """The case-seconds lines check-result.sh keeps for a passing Check."""
    src = props.configmap('scripts.yaml', 'check-result.sh')
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / 'check.log').write_bytes(log)
        r = props.sh(src.replace('/tmp/', f'{d}/'), '0', shell=shell)
        assert r.returncode == 0, r.stderr
        return [tuple(l.split()[1:3]) for l in (Path(d) / 'log').read_text(errors='replace').splitlines()]


entries = st.lists(st.tuples(st.from_regex(r'\A[A-Za-z0-9_.-]{1,20}\Z'), st.integers(0, 99999).map(str)),
                   min_size=1, max_size=12)
noise = st.text('abcdefghijklmnopqrstuvwxyz0123456789 .:=-', max_size=30).filter(lambda t: 'case' not in t)
console = st.tuples(st.integers(0, 99999), st.integers(0, 999999), st.integers(1, 99999)).map(
    lambda t: f'[{t[0]:>5}.{t[1]:06d}] ci-vm-run[{t[2]}]: ')


def lines_of(draw, ents, prefix=lambda d: '', eol=lambda d: '\n', junk=lambda d: ''):
    out = []
    for name, secs in ents:
        out += [draw(noise) + eol(draw) for _ in range(draw(st.integers(0, 2)))]
        out.append(junk(draw) + prefix(draw) + f'case-seconds {name} {secs}' + eol(draw))
    out += [draw(noise) + eol(draw) for _ in range(draw(st.integers(0, 2)))]
    return ''.join(out).encode()


class CaseSecondsProperties(unittest.TestCase):
    """A passing sharded Check's case-seconds lines, which rebalance its
    shards, all come back whatever the host's log did to them."""

    @given(entries, st.data(), st.sampled_from(props.shells()))
    def test_lines_with_crlf_ends_are_kept(self, ents, data, shell):
        # #610: a host's container log had CRLF line ends; nothing was kept.
        log = lines_of(data.draw, ents, eol=lambda d: d(st.sampled_from(['\n', '\r\n'])))
        self.assertEqual(kept(log, shell), ents[-60:], log)

    @given(entries, st.data(), st.sampled_from(props.shells()))
    def test_lines_with_the_vm_console_prefix_are_kept(self, ents, data, shell):
        # #623: the VM console puts "[ 422.98] ci-vm-run[1088]: " on a line.
        log = lines_of(data.draw, ents, prefix=lambda d: d(st.one_of(st.just(''), console)))
        self.assertEqual(kept(log, shell), ents[-60:], log)

    @given(entries, st.data(), st.sampled_from(props.shells()))
    def test_nul_bytes_and_junk_before_the_line_are_skipped(self, ents, data, shell):
        # #639: a NUL made grep call the log binary and print nothing, and
        # bytes before the console prefix hid the line.
        junk = st.sampled_from(['', '\x00', '\x1b[0m', '\x1b[0m\x00', 'xx ', '\x00\x00 '])
        log = lines_of(data.draw, ents, prefix=lambda d: d(st.one_of(st.just(''), console)),
                       junk=lambda d: d(junk))
        self.assertEqual(kept(log, shell), ents[-60:], log)


if __name__ == '__main__':
    unittest.main()
