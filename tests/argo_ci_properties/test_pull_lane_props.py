"""Properties of the Pull Lane router's route step: which Agent results are
the Check's own result and which are a host fault that falls back.

The harness is tests/test_ci_pull_router_record.py's (a stub Kubernetes API,
a stub Run Record, a fake clock); only the router and scripts it runs are
swapped for ROOT's, so prove.py can run it on older code.

Each property names the bug it would have caught (bugs.tsv); prove.py runs
it on the code from just before that bug's fix and expects it to fail."""
import importlib.util
import unittest

from hypothesis import example, given, settings, strategies as st

import props

_spec = importlib.util.spec_from_file_location('router_harness', props.HERE.parent / 'test_ci_pull_router_record.py')
harness = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(harness)
_router = props.docs(props.engine('components/pull-lane/router.yaml'))[0]
harness.ROUTER = _router
harness.SOURCE = next(t for t in _router['spec']['templates'] if t['name'] == 'route')['script']['source']
harness.SCRIPTS = props.docs(props.engine('scripts.yaml'))[0]['data']

exit_codes = st.one_of(st.sampled_from([0, 1, 2, 97, 125, 126, 127, 137]), st.integers(0, 255))
boot_seconds = st.one_of(st.integers(0, 600), st.floats(0, 600, allow_nan=False).map(lambda f: round(f, 1)))


def route(result):
    rx = harness.Receiver()
    try:
        r, out = harness.route(rx, {'result': harness.agent_result(**result)})
    finally:
        rx.close()
    return r, out, [e['type'] for e in rx.events]


class FallbackProperties(unittest.TestCase):
    """A host fault falls back (the Check runs again elsewhere); a Check's own
    exit code never does, or one failing Check runs twice."""

    @settings(max_examples=25)
    @given(exit_codes.filter(lambda c: c != 97), boot_seconds)
    @example(125, 11.2)
    def test_a_booted_vms_exit_code_is_always_the_checks_own_result(self, rc, boot):
        # 8e62dd17: a guest script's own exit 125 (a docker run inside the VM)
        # was read as Podman failing to start, so the Check ran again in the
        # cluster and the first run counted as a host fault.
        r, out, events = route({'exit_code': rc, 'log': 'guest log\n', 'boot_seconds': boot})
        self.assertEqual(out.get('fallback', '').strip(), '', f'exit {rc} after a {boot}s boot fell back\n{r.stderr}')
        self.assertEqual(out.get('rc', '').strip(), str(rc))
        self.assertEqual(events[-1], 'passed' if rc == 0 else 'failed')

    @settings(max_examples=25)
    @given(exit_codes, st.sampled_from([None, 'soon', '', '1.2.3', '.']))
    def test_without_a_boot_time_only_97_and_125_are_the_hosts(self, rc, boot):
        result = {'exit_code': rc, 'log': 'log\n'}
        if boot is not None:
            result['boot_seconds'] = boot
        r, out, events = route(result)
        want = {97: 'download', 125: 'podman'}.get(rc, '')
        self.assertEqual(out.get('fallback', '').strip(), want, f'exit {rc}, boot {boot!r}\n{r.stderr}')
        if not want:
            self.assertEqual(out.get('rc', '').strip(), str(rc))


if __name__ == '__main__':
    unittest.main()
