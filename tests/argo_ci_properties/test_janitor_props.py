"""Properties of ci-janitor (engine/janitor/janitor.sh, also run every minute
by ci-reconciler): over many sweeps with time passing between them, what it
always ends up doing and what it never does.

The fake Kubernetes and the Box the script runs in (its paths and ports,
moved to where any user can have them: tests/argo_ci_poller/podbox.py) are
tests/argo_ci_poller/test_janitor.py's (its cluster, handler and object
builders). Between sweeps the Workflow PATCHes the script made are applied
(JSON merge patch), deleted pods go, and every timestamp moves back, as if
minutes had passed.

Each property names the bug it would have caught (bugs.tsv); prove.py runs
it on the code from just before that bug's fix and expects it to fail."""
import importlib.util
import json
import re
import sys
import unittest
from datetime import datetime, timedelta

from hypothesis import assume, example, given, settings, strategies as st

import props

sys.path.insert(0, str(props.HERE.parent / 'argo_ci_poller'))
_spec = importlib.util.spec_from_file_location('janitor_harness', props.HERE.parent / 'argo_ci_poller/test_janitor.py')
J = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(J)

cluster = J.cluster
ISO = re.compile(r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
EPOCH_MARKS = ('argo-ci/orphan-since', 'argo-ci/stalled-since', 'argo-ci/clear')


# The fakes and their Box, new for each module that sweeps (this one,
# test_pods_props and test_queue_props can all run in one process).
setUpModule, tearDownModule = J.setUpModule, J.tearDownModule


def deps_file():
    """The sweep's `deps` output (janitor.yaml's /tmp/deps)."""
    return J.box.path('/tmp/deps')


def janitor():
    """The janitor's file, its script and its template env, from ROOT. Before
    janitor.sh existed (Oct 2026) the script was inline in janitor.yaml."""
    path = props.engine('janitor.yaml')
    spec = props.docs(path)[0]['spec']['workflowSpec']
    script = spec['templates'][0]['script']
    try:
        text = props.engine('janitor/janitor.sh').read_text()
    except FileNotFoundError:
        text = script['source']
    return spec, script, text


def sweep(prometheus='', **parameters):
    """One run of the janitor with its CronWorkflow's parameters and these
    overrides (wedge check off, as test_janitor.py's sweeps do)."""
    J.mount_scripts(props.docs(props.engine('scripts.yaml'))[0]['data'])
    spec, script, text = janitor()
    params = {p['name']: J.fill(str(p.get('value', ''))) for p in spec.get('arguments', {}).get('parameters', [])}
    params.update({'wedge-after': 'off', 'dry-run': 'false'})
    params.update({k.replace('_', '-'): str(v) for k, v in parameters.items()})
    env = {}
    for e in script.get('env', []):
        m = re.fullmatch(r'\{\{workflow\.parameters\.([\w-]+)\}\}', str(e.get('value', '')))
        env[e['name']] = params.get(m[1], '') if m else J.fill(str(e.get('value', ''))) \
            if str(e.get('value', '')).startswith('$(') else 'ci-janitor-props'
    # A pod starts with no notes and no deps output of its own.
    for f in (J.box.path('/tmp/dep-notes'), deps_file()):
        f.unlink(missing_ok=True)
    r = J.box.run(J.fill(text), timeout=300, **{**env, 'PROMETHEUS_URL': prometheus, 'RECORD_RETRY_DELAY': '0'})
    if r.returncode != 0:
        # An error, not a failed property: a janitor that crashed proves nothing.
        raise RuntimeError(f'janitor exited {r.returncode}:\n{r.stderr[-3000:]}')
    return r.stdout + r.stderr


def merge(target, patch):
    for k, v in patch.items():
        if v is None:
            target.pop(k, None)
        elif isinstance(v, dict) and isinstance(target.get(k), dict):
            merge(target[k], v)
        else:
            target[k] = json.loads(json.dumps(v))


def settle():
    """Make the cluster what the sweep's writes left: patched Workflows, pods
    gone. Returns the names of the Workflows deleted."""
    gone = []
    for method, path, body in cluster.writes:
        name = path.rstrip('/').split('/')[-1]
        ns = (re.search(r'/namespaces/([^/]+)/', path) or [None, None])[1]
        if '/workflows/' in path and method == 'PATCH' and (ns, name) in cluster.workflows:
            merge(cluster.workflows[(ns, name)], body or {})
        elif '/workflows/' in path and method == 'DELETE':
            gone.append(name)
        elif '/pods/' in path and method == 'DELETE':
            cluster.pods.pop((ns, name), None)
    cluster.writes.clear()
    return gone


def shift(obj, minutes, key=None):
    """Every timestamp in OBJ moved MINUTES into the past."""
    if isinstance(obj, dict):
        for k, v in obj.items():
            obj[k] = shift(v, minutes, k)
        return obj
    if isinstance(obj, list):
        return [shift(v, minutes) for v in obj]
    if isinstance(obj, str) and ISO.match(obj):
        t = datetime.strptime(obj, '%Y-%m-%dT%H:%M:%SZ') - timedelta(minutes=minutes)
        return t.strftime('%Y-%m-%dT%H:%M:%SZ')
    if key in EPOCH_MARKS and isinstance(obj, str) and obj.isdigit():
        return str(int(obj) - 60 * minutes)
    return obj


def let_time_pass(minutes):
    for store in (cluster.workflows, cluster.pods):
        for k in store:
            shift(store[k], minutes)


def sweeps(count, every, **parameters):
    """COUNT sweeps, EVERY minutes apart. Returns {name: sweep it was deleted
    in (1-based)}."""
    deleted = {}
    for i in range(1, count + 1):
        sweep(**parameters)
        for name in settle():
            deleted.setdefault(name, i)
        let_time_pass(every)
    return deleted


class JanitorProperties(unittest.TestCase):
    def setUp(self):
        cluster.reset()


class StoppedRunProperties(JanitorProperties):
    """Rule 1b: a run told to stop with no pod left is never ended by Argo,
    and holds its slot, VM and lock until something deletes it."""

    def stopped_run_is_deleted(self, shutdown, started, waiting_on_lock, dead_pods, marked, every):
        cluster.reset()  # once per example, not per test method
        ann = {'argo-ci/orphan-since': J.epoch(marked)} if marked is not None else None
        if waiting_on_lock:
            # A vm run holding its sandbox slot while its step waits for the
            # vm lock says Running; one queued for its first slot, Pending.
            J.workflow('ci-orphan', created=started, shutdown=shutdown, message=J.WAITING, phase=waiting_on_lock,
                       holding=[('argo-ci/ConfigMap/ci-limits/sandbox', 'ci-orphan')], annotations=ann)
        else:
            J.workflow('ci-orphan', started=started, shutdown=shutdown, annotations=ann)
        for i, phase in enumerate(dead_pods):
            J.pod(f'ci-orphan-{i}', 'ci-orphan', phase=phase, age=started)
        # Long enough for the slowest path: a queued run told to stop is left
        # clear-after (30) minutes for the poller before it is deleted.
        deleted = sweeps(45 // every + 2, every)
        self.assertIn('ci-orphan', deleted, f'never deleted; left as {cluster.workflows.get((J.CI_NS, "ci-orphan"))}')

    @settings(max_examples=12)
    @given(shutdown=st.sampled_from(['Stop', 'Terminate']), started=st.integers(1, 120),
           dead_pods=st.lists(st.sampled_from(['Failed', 'Succeeded']), max_size=2),
           marked=st.one_of(st.none(), st.integers(0, 30)), every=st.integers(3, 10))
    def test_a_stopped_run_with_no_live_pod_is_always_deleted_in_the_end(self, shutdown, started, dead_pods,
                                                                         marked, every):
        # #407 (a0a444fe): two vm runs told to stop with no pod held the VM
        # slot for hours.
        self.stopped_run_is_deleted(shutdown, started, None, dead_pods, marked, every)

    @settings(max_examples=12)
    @example(shutdown='Stop', started=60, waiting_on_lock='Running', marked=None, every=5)
    @given(shutdown=st.sampled_from(['Stop', 'Terminate']), started=st.integers(1, 120),
           waiting_on_lock=st.sampled_from(['Running', 'Pending']),
           marked=st.one_of(st.none(), st.integers(0, 30)), every=st.integers(3, 10))
    def test_a_stopped_run_waiting_on_a_lock_is_always_deleted_in_the_end(self, shutdown, started, waiting_on_lock,
                                                                          marked, every):
        # #506 (82377ab6): a stopped run waiting on the vm lock while holding
        # its sandbox slot was never deleted, so it kept the slot.
        self.stopped_run_is_deleted(shutdown, started, waiting_on_lock, [], marked, every)

    @settings(max_examples=8)
    @given(shutdown=st.sampled_from(['Stop', 'Terminate']), started=st.integers(1, 100),
           marked=st.one_of(st.none(), st.integers(0, 60)))
    def test_a_stopped_run_with_a_live_pod_is_never_deleted_as_an_orphan(self, shutdown, started, marked):
        cluster.reset()  # once per example, not per test method
        ann = {'argo-ci/orphan-since': J.epoch(marked)} if marked is not None else None
        J.workflow('ci-stopping', started=started, shutdown=shutdown, annotations=ann)
        J.pod('ci-stopping-pod', 'ci-stopping', phase='Running', age=started)
        deleted = sweeps(5, 5)
        self.assertNotIn('ci-stopping', deleted)


class QueuedRunProperties(JanitorProperties):

    @settings(max_examples=15)
    @given(created=st.integers(0, 100000), priority=st.sampled_from([0, 1, 9, 10]))
    def test_a_queued_run_not_told_to_stop_is_never_touched_however_long_it_waits(self, created, priority):
        cluster.reset()  # once per example, not per test method
        # #134 (90d0e3cd): runs were aged from their creation, so a run that
        # queued for a slot for 100 minutes was stopped before it started.
        J.workflow('ci-queued', created=created, priority=priority, phase='Pending', message=J.WAITING)
        sweep()
        touched = [(m, p) for m, p, _ in cluster.writes if p.endswith('/ci-queued')]
        self.assertEqual(touched, [], f'queued {created} minutes')


class PodProperties(JanitorProperties):

    @settings(max_examples=15)
    @given(leaving=st.integers(0, 120), stuck=st.integers(1, 30))
    def test_a_pod_stuck_terminating_is_force_deleted_after_stuck_terminating_and_never_before(self, leaving, stuck):
        cluster.reset()  # once per example, not per test method
        # #487 (1f99b806): a NotReady node left the poll's pod Terminating for
        # ever and concurrencyPolicy Forbid skipped every later poll.
        assume(abs(leaving - stuck) >= 1)
        J.workflow('ci-live', started=leaving + 5)
        J.pod('ci-live-pod', 'ci-live', age=leaving + 5)
        cluster.pods[(J.CI_NS, 'ci-live-pod')]['metadata']['deletionTimestamp'] = J.iso(leaving)
        sweep(stuck_terminating=stuck)
        forced = [b for m, p, b in cluster.writes if m == 'DELETE' and p.endswith('/pods/ci-live-pod')]
        if leaving > stuck:
            self.assertEqual(forced, [{'gracePeriodSeconds': 0}], f'Terminating {leaving} min, limit {stuck}')
        else:
            self.assertEqual(forced, [], f'Terminating {leaving} min, limit {stuck}')


POLLER = {'workflows.argoproj.io/cron-workflow': 'github-poller'}


def poll(name, started, deadline=100000, **kw):
    J.workflow(name, started=started, template='', labels=dict(POLLER), **kw)
    cluster.workflows[(J.CI_NS, name)]['spec']['activeDeadlineSeconds'] = deadline


def ended_pod(name, run, finished):
    J.pod(name, run, phase='Succeeded', age=finished + 1)
    cluster.pods[(J.CI_NS, name)]['status']['containerStatuses'] = [
        {'name': 'main', 'state': {'terminated': {'reason': 'Completed', 'finishedAt': J.iso(finished)}}}]


class LostPollProperties(JanitorProperties):
    """Rule 2d: a github-poller run the workflow controller lost says Running
    for ever, and concurrencyPolicy Forbid holds every later poll."""

    @settings(max_examples=12)
    @given(ended=st.lists(st.integers(0, 30), min_size=1, max_size=3), every=st.integers(1, 3))
    def test_a_lost_poll_is_always_deleted_in_the_end(self, ended, every):
        cluster.reset()  # once per example, not per test method
        # 0c8593e2: on 24 Nov a reset connection lost a finished poll's write;
        # it said Running for 22 minutes and no poll ran.
        poll('github-poller-lost', started=max(ended) + 1)
        for i, e in enumerate(ended):
            ended_pod(f'github-poller-lost-{i}', 'github-poller-lost', e)
        deleted = sweeps(10 // every + 3, every)
        self.assertIn('github-poller-lost', deleted)

    @settings(max_examples=12)
    @given(why=st.sampled_from([
        'pods "github-poller-w-start-1" is forbidden: exceeded quota: argo-ci, requested: pods=1, used: pods=26, limited: pods=26',
        'Internal error occurred: failed calling webhook "validate.kyverno.svc-fail"']),
        ended=st.integers(0, 30), marked=st.one_of(st.none(), st.integers(0, 10)), every=st.integers(1, 3))
    def test_a_poll_waiting_for_kubernetes_to_take_its_pod_is_never_deleted(self, why, ended, marked, every):
        cluster.reset()  # once per example, not per test method
        # e6b7f49c: a poll whose next pod Kubernetes refused (quota, webhook)
        # has no live pod while Argo retries it: waiting, not lost.
        poll('github-poller-w', started=ended + 1,
             annotations={'argo-ci/stalled-since': J.epoch(marked)} if marked is not None else None,
             nodes={'github-poller-w-1': {'phase': 'Pending', 'message': why}})
        ended_pod('github-poller-w-find', 'github-poller-w', ended)
        deleted = sweeps(6, every)
        self.assertNotIn('github-poller-w', deleted)

# What dep-reason.sh calls an answer the API server sent (its status and
# message), for these tests' refusals.
ADMISSION = 'admission webhook "validate.kyverno.svc" denied the request: blocked'


def reason(code, message):
    if code in (400, 403, 422) and 'admission webhook' in message:
        return 'admission_denied'
    return {401: 'unauthorized_401', 403: 'forbidden_403', 404: 'not_found_404'}.get(
        code, 'server_5xx' if code >= 500 else 'other')




class VmLockLeakProperties(JanitorProperties):
    """Rule 6, the wedge restart, for the vm lock: runs hold fewer vm slots
    than ci-limits/vm while vm checks wait (#153)."""

    def leak_world(self, limit, held, waiters, waited, phase):
        cluster.reset()  # once per example, not per test method
        cluster.limits['vm'] = str(limit)
        for i in range(held):
            J.workflow(f'ci-vm-held-{i}', started=20, priority=2, holding=[(J.VM_LOCK, f'ci-vm-held-{i}')])
            J.pod(f'ci-vm-held-{i}-pod', f'ci-vm-held-{i}')
        # Each waiting run holds its repo-ci slot and has a pod running, so
        # CI pods run and the no-pod-at-all rule says nothing. WAITED stays
        # under 90 minutes: past stop-after (100) the run itself is stopped.
        for i in range(waiters):
            name = f'ci-vm-wait-{i}'
            J.workflow(name, started=waited + 5, created=waited + 5, priority=2, phase='Running',
                       nodes={'n1': {'phase': phase, 'startedAt': J.iso(waited),
                                     'message': f'Waiting for {J.VM_LOCK} lock'}},
                       holding=[(J.LOCK, name)])
            J.pod(f'{name}-pod', name)

    @settings(max_examples=10)
    @given(limit=st.integers(1, 3), data=st.data(), waiters=st.integers(1, 3), waited=st.integers(31, 85),
           phase=st.sampled_from(['Pending', 'Running']))
    @example(limit=2, data=None, waiters=1, waited=45, phase='Pending')
    def test_a_vm_lock_slot_no_run_holds_is_won_back_by_a_controller_restart(self, limit, data, waiters, waited,
                                                                          phase):
        # #153 (29c21eef): 15 Oct 2026, the vm lock showed 0 of 2 free with
        # one VM running: a stopped run's slot was never released, every vm
        # check waited and their runs held repo-ci slots doing nothing. The
        # janitor only judged the repo-ci lock with no CI pod at all. While
        # vm checks have waited over wedge-after and the runs hold fewer vm
        # slots than ci-limits/vm, a sweep restarts the workflow controller
        # (whose restart rebuilds the lock from the runs).
        held = data.draw(st.integers(0, limit - 1), label='held') if data else limit - 1
        self.leak_world(limit, held, waiters, waited, phase)
        sweep(wedge_after='30')
        self.assertEqual(list(cluster.patches('deployments')), [J.CONTROLLER],
                         f'{waiters} vm checks waited {waited} min ({phase}); runs hold {held} of {limit} vm slots')

    @settings(max_examples=6)
    @given(limit=st.integers(1, 3), waiters=st.integers(1, 3), waited=st.integers(31, 85))
    def test_vm_waits_while_the_runs_hold_every_vm_slot_never_restart_the_controller(self, limit, waiters, waited):
        # The other side of #153: a full vm lock, every slot held by a run
        # whose VM works, is a queue, not a leak.
        self.leak_world(limit, limit, waiters, waited, 'Pending')
        sweep(wedge_after='30')
        self.assertEqual(cluster.patches('deployments'), {}, f'{waiters} wait; runs hold all {limit} vm slots')



LIMITS = 'argo-ci/ConfigMap/ci-limits/'
NAME = st.from_regex(r'[a-z][a-z0-9-]{0,8}[a-z0-9]', fullmatch=True)
# Every lock but the two rule 4 makes room at: the ones the Engine has, a
# share of the route for any repo (one named like the two included), any other
# ci-limits key, and a run's own mutex.
OTHER_LOCKS = st.one_of(
    st.sampled_from(['route', 'sandbox', 'route.vm', 'route.repo-ci', 'vm-lane']).map(LIMITS.__add__),
    st.tuples(NAME, NAME | st.sampled_from(['vm', 'repo-ci'])).map(lambda r: f'{LIMITS}route.{r[0]}.{r[1]}'),
    NAME.filter(lambda n: n not in ('vm', 'repo-ci')).map(LIMITS.__add__),
    NAME.map('argo-ci/Mutex/'.__add__))
# Holders: (priority, minutes since it started, annotated skip), each started
# at another minute and none old enough for the hung-run rules.
HOLDERS = st.lists(st.tuples(st.sampled_from([0, 1, 5, 9, 10]), st.integers(1, 80), st.booleans()),
                   min_size=1, max_size=4, unique_by=lambda h: h[1])


class UrgentRoomProperties(JanitorProperties):
    """Rule 4: an Urgent run waiting for a repo-ci slot or the VM stops one
    Normal run that holds it; for any other lock it waits its turn."""

    def hold(self, lock, holders, prefix):
        for i, (priority, started, skip) in enumerate(holders):
            J.workflow(f'{prefix}-{i}', started=started, priority=priority, holding=[(lock, f'{prefix}-{i}')],
                       annotations={'argo-ci/janitor': 'skip'} if skip else None)
            J.pod(f'{prefix}-{i}-pod', f'{prefix}-{i}', age=started)

    def urgent(self, name, lock, waited, whole_run):
        message = f'Waiting for {lock} lock. Lock status: 0/7'
        if whole_run:
            J.workflow(name, created=waited, priority=10, phase='Pending', message=message)
        else:  # one step of a run that has started
            J.workflow(name, started=waited + 1, priority=10,
                       nodes={'n1': {'phase': 'Pending', 'startedAt': J.iso(waited), 'message': message}})
            J.pod(f'{name}-pod', name, age=waited)

    def stopped(self):
        return [name for name, body in cluster.patches().items() if 'shutdown' in (body.get('spec') or {})]

    @settings(max_examples=15)
    @given(lock=OTHER_LOCKS, holders=HOLDERS, waited=st.integers(0, 80), whole_run=st.booleans())
    @example(lock=LIMITS + 'route', holders=[(1, 18, False)], waited=8, whole_run=False)
    def test_no_run_is_stopped_for_a_lock_other_than_a_repo_ci_slot_or_the_vm(self, lock, holders, waited, whole_run):
        # #44: rule 4 took any lock an Urgent run waited for, so a Normal vm
        # run holding a route or Sandbox place (one Check's, freed when that
        # Check ends) was stopped whole, with every Check it had left.
        cluster.reset()  # once per example, not per test method
        self.hold(lock, holders, 'ci-holder')
        self.urgent('ci-urgent', lock, waited, whole_run)
        sweep()
        self.assertEqual(self.stopped(), [], f'an Urgent run waits for {lock}')

    @settings(max_examples=15)
    @given(lock=st.sampled_from([J.LOCK, J.VM_LOCK]), holders=HOLDERS, waited=st.integers(0, 80),
           whole_run=st.booleans(), other=st.none() | OTHER_LOCKS)
    @example(lock=J.LOCK, holders=[(1, 30, False), (0, 60, False), (0, 20, False)], waited=5, whole_run=True,
             other=LIMITS + 'route')
    @example(lock=J.VM_LOCK, holders=[(1, 30, False), (1, 20, False)], waited=5, whole_run=False, other=None)
    def test_a_repo_ci_slot_or_the_vm_is_freed_by_the_lowest_latest_started_run_below_ci_main(
            self, lock, holders, waited, whole_run, other):
        # The other side of #44: for these two the choice of holder stays as
        # it was, whatever other lock an Urgent run waits for beside them.
        cluster.reset()  # once per example, not per test method
        self.hold(lock, holders, 'ci-holder')
        self.urgent('ci-urgent', lock, waited, whole_run)
        if other:
            self.hold(other, [(0, 1, False)], 'ci-other')
            self.urgent('ci-urgent-other', other, waited, whole_run)
        sweep()
        may_stop = [(priority, started, f'ci-holder-{i}') for i, (priority, started, skip) in enumerate(holders)
                    if priority < 9 and not skip]
        self.assertEqual(self.stopped(), [min(may_stop)[2]] if may_stop else [], f'an Urgent run waits for {lock}')


class DependencyProperties(JanitorProperties):
    """The sweep's `deps` output: what the Kubernetes API answered it
    (health signals #476, through dep-reason.sh), which ci-watch publishes
    as argo_ci_dependency_up{component="janitor"}."""

    def deps(self):
        try:
            log = sweep()
        except RuntimeError as e:
            log = str(e)  # a sweep the refusals ended still writes its deps
        if not deps_file().exists():
            return None, log
        return json.loads(deps_file().read_text()), log

    @settings(max_examples=15)
    @example(refused='writes', code=403, admission=False, marked=60)
    @given(refused=st.sampled_from(['none', 'lists', 'writes']),
           code=st.sampled_from([400, 401, 403, 404, 409, 422, 500, 503]), admission=st.booleans(),
           marked=st.sampled_from([None, 60]))
    def test_a_sweep_says_what_the_api_answered_a_gone_object_is_ok_and_a_refusal_sticks(
            self, refused, code, admission, marked):
        # #751 (612efeec): a janitor sweep whose calls to the Kubernetes API
        # failed (an expired service account token, RBAC taken away, an
        # API server answering 5xx) left nothing that said so, so a janitor
        # that cleared nothing read the same as one with nothing to clear.
        # Now every call is noted and the sweep's deps output says what the
        # API answered: ok when every call worked; a failed list's reason,
        # sticking whatever later calls did; and for a call about one
        # object (a read, a patch, a delete) a 404 or 409 is still ok, since
        # the server let the janitor in and the object was only gone or
        # changed (any 4xx that is not a refusal). A refused write's reason
        # (401, 403, an admission webhook, 5xx) is the sweep's.
        cluster.reset()  # once per example, not per test method
        ann = {'argo-ci/orphan-since': J.epoch(marked)} if marked is not None else None
        # A run told to stop with no pod: the sweep marks or deletes it.
        J.workflow('ci-orphan', started=90, shutdown='Stop', annotations=ann)
        J.workflow('ci-busy', started=5)
        J.pod('ci-busy-pod', 'ci-busy', phase='Running', age=5)
        # The API server words an admission refusal into a 400, 403 or 422.
        message = ADMISSION if admission and code in (400, 403, 422) else 'refused'
        if refused == 'lists':
            cluster.refuse['GET'] = (code, message)
        elif refused == 'writes':
            for method in ('PATCH', 'DELETE', 'POST', 'PUT'):
                cluster.refuse[method] = (code, message)
        deps, log = self.deps()
        self.assertIsNotNone(deps, f'the sweep said nothing about the Kubernetes API:\n{log[-2000:]}')
        if refused == 'writes':
            self.assertTrue(cluster.writes, f'the sweep wrote nothing, so no write was refused:\n{log[-2000:]}')
        want = 'ok' if refused == 'none' else reason(code, message)
        if refused == 'writes' and want in ('not_found_404', 'other'):
            want = 'ok'  # gone or changed (404, 409, a 4xx that is not a refusal): the server let it in
        self.assertEqual(deps, {'kubernetes-api': want}, f'{refused} answered {code} {message!r}:\n{log[-2000:]}')

if __name__ == '__main__':
    unittest.main()
