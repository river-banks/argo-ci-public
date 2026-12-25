"""How a vm run's routed checks hold their locks (#1228), checked on the
Engine's repo-ci-vm.yaml.

On 3 Dec 2026 a run's three routed sandbox checks fell back to the Sandbox
Lane while pull-host-1 was not claiming. They kept their route.<share> slots and
three of the run's four routed-checks places while they queued for the
sandbox, and the run's six other routed checks and five vm checks waited
behind them for over an hour after pull-host-1 was claiming again.

Each rule names the bug it would have caught (tests/bugs.tsv); the ledger runs it on
the code from just before that bug's fix and expects it to fail."""
import functools
import re
import sys
import unittest

from hypothesis import given, strategies as st

import props

sys.path.insert(0, str(props.HERE.parent / 'argo_ci_vm_lane'))
import argo_walk  # noqa: E402

SHARE = 'route.{{workflow.parameters.share}}'


@functools.cache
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


# ------------------------------------------------ shares of the Sandbox Lane

@functools.cache
def create_vm_run():
    return props.template('repo-ci.yaml', 'create-vm-run')


def handed_over(repo, limits):
    """The parameters repo-ci's create-vm-run gives REPO's vm run, as far as
    they are its share buckets, with LIMITS as ci-limits."""
    t = create_vm_run()
    scope = {'workflow.parameters.repo': repo}
    for p in t['inputs']['parameters']:
        ref = (p.get('valueFrom') or {}).get('configMapKeyRef')
        if ref:
            scope[f"inputs.parameters.{p['name']}"] = limits.get(ref['key'], p['valueFrom'].get('default'))
    named = re.findall(r'- name: ([\w-]*share)\n\s+value: "(.*)"\n', t['script']['source'])
    return {name: argo_walk.subst(value, scope) for name, value in named}


@functools.cache
def shipped_limits():
    """ci-limits as the Engine ships it."""
    return next(d['data'] for d in props.docs(props.engine('limits.yaml'))
                if d.get('kind') == 'ConfigMap' and d['metadata']['name'] == 'ci-limits')


def locks_to(ts, name, params, target='run-sandbox'):
    """The ci-limits keys a check takes, in order, one tuple per template
    that takes any, on its way from template NAME to TARGET, with the vm
    run's PARAMS; None if NAME doesn't lead there."""
    if name == target:
        return []
    if name not in ts:
        return None
    scope = {f'workflow.parameters.{k}': v for k, v in params.items()}
    own = tuple(argo_walk.subst(k, scope) for k in semaphores(ts[name]))
    for s in steps(ts[name]):
        if 'workflow.parameters' in s.get('when', '') and 'steps.' not in s['when'] \
                and not argo_walk.when(s['when'], scope):
            continue
        rest = locks_to(ts, s.get('template'), params, target)
        if rest is not None:
            return ([own] if own else []) + rest
    return None


class Locks:
    """Argo v3.7's semaphores: each key has a queue, a check takes a
    template's keys together or none, and only from the front of each."""

    def __init__(self, sizes):
        self.sizes, self.held, self.queue = sizes, {k: [] for k in sizes}, {k: [] for k in sizes}
        self.checks = {}

    def add(self, check, chain):
        self.checks[check] = list(chain)
        for k in chain[0]:
            self.queue[k].append(check)
        self.settle()

    def settle(self):
        moved = True
        while moved:
            moved = False
            for c, left in self.checks.items():
                if left and all(self.queue[k][0] == c and len(self.held[k]) < self.sizes[k] for k in left[0]):
                    for k in left.pop(0):
                        self.queue[k].remove(c)
                        self.held[k].append(c)
                    for k in left[0] if left else ():
                        self.queue[k].append(c)
                    moved = True

    def finish(self, check):
        for who in self.held.values():
            if check in who:
                who.remove(check)
        del self.checks[check]
        self.settle()

    def running(self):
        return [c for c, left in self.checks.items() if not left]


# The two ways into the Sandbox Lane: a check that starts there, and one that
# fell back from the Pull Lane.
WAYS_IN = {'starts there': 'vm-checks', 'fallback': 'routed-check'}


def way_in(ts, name):
    """The template the step called `sandbox` of template NAME calls."""
    return next(s for s in steps(ts[name]) if s['name'] == 'sandbox')['template']


class SandboxShareProperties(unittest.TestCase):

    def chain(self, repo, limits, way):
        ts = vm_templates()
        chain = locks_to(ts, way_in(ts, WAYS_IN[way]), handed_over(repo, limits))
        self.assertIsNotNone(chain, f'{way}: never reaches run-sandbox')
        return chain

    def lane(self, limits):
        return Locks({k: int(v) for k, v in limits.items() if re.match(r'sandbox($|\.)', k) and v})

    @given(st.lists(st.sampled_from(sorted(WAYS_IN)), min_size=8, max_size=8), st.sampled_from(sorted(WAYS_IN)),
           st.booleans())
    def test_one_repos_long_checks_leave_the_places_past_its_share(self, ways, other, listed):
        # #50: on 24 Dec 2026 one repo's fallbacks held all three places for
        # most of an hour, and another repo's checks of a few seconds waited
        # behind them.
        limits = {'sandbox': '3'}
        if listed:
            limits.update({'sandbox-shares': 'x/y octo-org/long', 'sandbox.x.y': '1', 'sandbox.octo-org.long': '2'})
        else:
            limits.update({'sandbox-shares': 'octo-org/short', 'sandbox.octo-org.short': '3', 'sandbox.default': '2'})
        lane = self.lane(limits)
        for i, way in enumerate(ways):
            lane.add(f'long-{i}', self.chain('octo-org/long', limits, way))
        self.assertEqual(lane.running(), ['long-0', 'long-1'])
        lane.add('short', self.chain('octo-org/short', limits, other))
        self.assertIn('short', lane.running())
        # The share caps, and holds nothing up for good: each long check
        # gets its turn, two at a time.
        lane.finish('short')
        for i in range(8):
            self.assertIn(f'long-{i}', lane.running())
            self.assertLessEqual(len(lane.running()), 2)
            lane.finish(f'long-{i}')
        self.assertEqual(lane.checks, {})

    @given(st.integers(1, 6), st.sampled_from(sorted(WAYS_IN)))
    def test_with_no_share_set_a_repo_may_hold_the_whole_lane(self, places, way):
        # An Install that sets nothing sees no change, whatever size it gave
        # the lane.
        limits = {**shipped_limits(), 'sandbox': str(places)}
        lane = self.lane(limits)
        for i in range(places + 2):
            lane.add(i, self.chain('octo-org/long', limits, way))
        self.assertEqual(lane.running(), list(range(places)))

    @given(st.sampled_from(sorted(WAYS_IN)), st.sampled_from(['octo-org/long', 'octo-org/other']))
    def test_a_check_takes_its_share_once_and_before_its_place(self, way, repo):
        # Beside sandbox on one template, a check at its share would stand at
        # the front of sandbox's queue; taken twice, it could wait forever.
        limits = {'sandbox': '3', 'sandbox-shares': 'octo-org/long', 'sandbox.octo-org.long': '1',
                  'sandbox.default': '1'}
        share = 'sandbox.octo-org.long' if repo == 'octo-org/long' else 'sandbox.default'
        self.assertEqual(self.chain(repo, limits, way), [(share,), ('sandbox',)])


if __name__ == '__main__':
    unittest.main()
