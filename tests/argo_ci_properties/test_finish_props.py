"""How a run's exit handler (finish) names the end of a run, as rules.

Each test names the bug it would have caught."""
import json
import re
import unittest

from hypothesis import given, strategies as st

import props

STOP_TEST = 'Stopped with strategy|exit code 143'


def finish_text():
    """The Engine file whose finish holds the stop test: ci-report.yaml's
    github template today, repo-ci.yaml's finish before it moved."""
    for name in ('ci-report.yaml', 'repo-ci.yaml'):
        try:
            text = props.engine(name).read_text()
        except FileNotFoundError:
            continue
        if STOP_TEST in text:
            return text
    raise AssertionError('no finish with the stop test')


def says_stopped(labels, annotations, failures='[]'):
    """True when finish's stop branch (or ci-janitor's cause branch, which
    also says Stopped) is taken for a run with these labels, annotations and
    workflow.failures, run in the Engine's own shell text."""
    text = finish_text()
    line = next(l for l in text.splitlines() if STOP_TEST in l and l.rstrip().endswith('; then'))
    cond = re.sub(r'^\s*(el)?if ', '', line.rstrip())[:-len('; then')]
    try:
        fn = props.function(text, 'stopped_on_purpose')
    except KeyError:
        fn = ''  # before #414: there was no such test
    script = (fn + 'f=$(printf %s "$FAILURES" | jq -c .)\n'
              'cause=$(printf %s "$ANNOTATIONS" | jq -r \'.["argo-ci/cause"] // empty\' 2>/dev/null || true)\n'
              '[ -n "$cause" ] && exit 0\n'
              f'if {cond}; then exit 0; fi\nexit 1\n')
    r = props.sh(script, env={'PATH': '/usr/bin:/bin', 'LABELS': labels,
                              'ANNOTATIONS': annotations, 'FAILURES': failures})
    assert r.returncode in (0, 1), r.stderr
    return r.returncode == 0


KEY = st.text(alphabet='abcdefghijklmnopqrstuvwxyz-/.', min_size=1, max_size=20)
VAL = st.text(alphabet='abcdefghijklmnopqrstuvwxyz0123456789-', max_size=12)
OTHER = st.dictionaries(KEY.filter(lambda k: not k.startswith('argo-ci/')), VAL, max_size=5)
STOP_MARK = st.sampled_from([('label', 'argo-ci/stopped'), ('annotation', 'argo-ci/janitor-stopped'),
                             ('annotation', 'argo-ci/preempted')])


class StopMessageProperties(unittest.TestCase):
    # #414: a run the poller (argo-ci/stopped label) or ci-janitor
    # (janitor-stopped / preempted annotation) told to Stop has no failed
    # steps in workflow.failures, so finish said "CI broke: see the run" and
    # ci-rerun spent the run's one retry on it.
    @given(STOP_MARK, OTHER, OTHER, VAL)
    def test_a_run_told_to_stop_is_never_called_broken(self, mark, labels, annotations, value):
        kind, key = mark
        (labels if kind == 'label' else annotations)[key] = value or '1792083600'
        self.assertTrue(says_stopped(json.dumps(labels), json.dumps(annotations)))

    @given(OTHER, OTHER)
    def test_a_run_with_no_stop_mark_and_no_stopped_step_is_not_called_stopped(self, labels, annotations):
        self.assertFalse(says_stopped(json.dumps(labels), json.dumps(annotations)))


if __name__ == '__main__':
    unittest.main()
