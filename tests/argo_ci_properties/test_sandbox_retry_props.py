"""A sandbox check gets its one CI retry unless a Pull Lane host already ran
it (#1218; pull-host-1-runner#143 on 3 Dec 2026: no-claim, then the Sandbox Lane
pod was pre-empted on a full cluster and never ran again).

repo-ci-vm.yaml's sandbox-check retries once when its input `fallback` is
empty (never offered) or a code the router gives before an Agent claimed the
Job: no host started the Check, so the Sandbox Lane's run is its first.
After a claim the host's run was the first try and there is no retry (one
automatic CI retry per Check, spec #817). The codes are read from the
router's own script, so a new one can't drift from the list."""
import re
import unittest

from hypothesis import given, strategies as st

import props

CLAIM_LINE = '[ -n "$claimed" ] || fallback no-claim'
CALL = re.compile(r'(?<![\w-])fallback ([a-z][a-z-]*) "')
TERM = re.compile(r"inputs\.parameters\.fallback == '([a-z-]*)'")


def router_codes():
    """The router's fallback codes: those given before the claim, and after it."""
    src = props.template('components/pull-lane/router.yaml', 'route')['script']['source']
    assert src.count(CLAIM_LINE) == 1, 'the no-claim line moved; update this test'
    head, tail = src.split(CLAIM_LINE)
    return set(CALL.findall(head)) | {'no-claim'}, set(CALL.findall(tail))


def retried():
    """The fallbacks sandbox-check's retry limit gives 1 for, read from its
    expression (an || of == tests, then `? 1 : 0`, as expr-lang reads it)."""
    expr = props.template('repo-ci-vm.yaml', 'sandbox-check')['retryStrategy']['limit']
    m = re.fullmatch(r'\{\{=(.*) \? 1 : 0\}\}', expr)
    assert m, expr
    values = set()
    for term in m.group(1).split(' || '):
        t = TERM.fullmatch(term)
        assert t, f'unexpected term {term!r} in {expr!r}'
        values.add(t.group(1))
    return values


def retry_limit(fallback):
    return 1 if fallback in retried() else 0


BEFORE, AFTER = router_codes()


class SandboxRetryProperties(unittest.TestCase):
    def test_the_codes_before_and_after_the_claim_are_apart(self):
        self.assertGreater(len(BEFORE), 1)
        self.assertTrue({'download', 'podman', 'agent-error', 'no-result'} <= AFTER, AFTER)
        self.assertFalse(BEFORE & AFTER)

    def test_a_check_never_offered_gets_one_retry(self):
        self.assertEqual(retry_limit(''), 1)

    @given(st.sampled_from(sorted(BEFORE)))
    def test_a_check_no_host_started_gets_one_retry(self, code):
        self.assertEqual(retry_limit(code), 1)

    @given(st.sampled_from(sorted(AFTER | {'router-died'})))
    def test_a_check_a_host_may_have_run_gets_no_retry(self, code):
        # router-died: finish() saw the script stop at an unknown point,
        # maybe after the host ran the Check.
        self.assertEqual(retry_limit(code), 0)

    @given(st.text(alphabet='abcdefghijklmnopqrstuvwxyz-', min_size=1, max_size=20))
    def test_only_the_codes_before_the_claim_get_a_retry(self, code):
        self.assertEqual(retry_limit(code), int(code in BEFORE))


if __name__ == '__main__':
    unittest.main()
