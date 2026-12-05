"""How a vm run's routed checks hold their locks (#1228), checked on the
Engine's repo-ci-vm.yaml.

On 3 Dec 2026 a run's three routed sandbox checks fell back to the Sandbox
Lane while pull-host-1 was not claiming. They kept their route.<share> slots and
three of the run's four routed-checks places while they queued for the
sandbox, and the run's six other routed checks and five vm checks waited
behind them for over an hour after pull-host-1 was claiming again.

Each rule names the bug it would have caught (tests/bugs.tsv); the ledger runs it on
the code from just before that bug's fix and expects it to fail."""
import re
import unittest

import props

SHARE = 'route.{{workflow.parameters.share}}'


def vm_templates():
    doc = next(d for d in props.docs(props.ROOT / 'engine/repo-ci-vm.yaml')
               if isinstance(d, dict) and d.get('kind') == 'WorkflowTemplate')
    return {t['name']: t for t in doc['spec']['templates']}


def semaphores(t):
    return [s.get('configMapKeyRef', {}).get('key') for s in (t.get('synchronization') or {}).get('semaphores') or []]


def steps(t):
    return [s for group in t.get('steps') or [] for s in group]


def calls(t):
    return [s.get('template') or (s.get('templateRef') or {}).get('template') for s in steps(t)]


def holders(ts, name, seen=()):
    """The templates under NAME's steps (NAME included) that hold the share."""
    t = ts.get(name)
    if t is None or name in seen:
        return set()
    out = {name} if SHARE in semaphores(t) else set()
    for s in steps(t):
        if 'template' in s:
            out |= holders(ts, s['template'], seen + (name,))
    return out


class RoutedLockProperties(unittest.TestCase):

    def test_a_sandbox_fallback_holds_no_route_share(self):
        ts = vm_templates()
        routed = ts['routed-check']
        self.assertNotIn(SHARE, semaphores(routed), 'routed-check holds the share around its fallback')
        sandbox = next(s for s in steps(routed) if s['name'] == 'sandbox')
        self.assertEqual(holders(ts, sandbox['template']), set(), 'the sandbox fallback takes the share')
        # The share is still taken, around the offer alone.
        route = next(s for s in steps(routed) if s['name'] == 'route')
        offer = ts[route['template']]
        self.assertIn(SHARE, semaphores(offer))
        self.assertEqual(calls(offer), ['route'], 'the share wraps more than the router')
        self.assertEqual((steps(offer)[0].get('templateRef') or {}).get('name'), 'pull-lane-router')

    def test_a_no_fallback_checks_re_offers_hold_the_route_share(self):
        # Backup review on #1232: with the share moved off routed-check, a
        # `# argo-ci fallback: none` check's re-offers went to the host with
        # no route.<share>, past the repo's share across its runs (#1052).
        ts = vm_templates()
        again = next(s for s in steps(ts['routed-check']) if s['name'] == 'again')
        self.assertTrue(holders(ts, again['template']), 'the re-offers hold no route share')
        self.assertIn('routed-vm-second-offer', calls(ts[again['template']]))
        # The share is taken once on each path: a second take of it inside
        # the first could wait forever.
        for name in ('routed-vm-check', again['template']):
            self.assertEqual(len(holders(ts, name)), 1, name)

    def test_the_offer_passes_on_every_router_output_routed_check_reads(self):
        ts = vm_templates()
        offer = ts['routed-offer']
        passed = {p['name'] for p in (offer.get('outputs') or {}).get('parameters') or []}
        read = set(re.findall(r'steps\.route\.outputs\.parameters\.([A-Za-z0-9_-]+)', str(ts['routed-check'])))
        self.assertTrue(read)
        self.assertLessEqual(read, passed)

    def test_vm_checks_have_their_own_cap_beside_the_sandbox_checks(self):
        ts = vm_templates()
        vm_checks = ts['vm-checks']
        group = next(g for g in vm_checks['steps'] if any(s.get('template') == 'routed-checks' for s in g))
        side = {s.get('template') for s in group}
        self.assertIn('routed-vm-checks', side, 'the vm checks are not offered beside the sandbox checks')
        self.assertNotIn('routed-vm-check', calls(ts['routed-checks']), 'vm checks share the sandbox loop')
        self.assertIn('routed-vm-check', calls(ts['routed-vm-checks']))
        # Together the two caps stay under a share, so another run of the
        # repo still finds a route slot (platform's share is 7).
        total = ts['routed-checks'].get('parallelism', 0) + ts['routed-vm-checks'].get('parallelism', 0)
        self.assertTrue(0 < total < 7, total)


if __name__ == '__main__':
    unittest.main()
