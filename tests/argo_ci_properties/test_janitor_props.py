"""Properties of ci-janitor (engine/janitor/janitor.sh, also run every minute
by ci-reconciler): over many sweeps with time passing between them, what it
always ends up doing and what it never does.

The fake Kubernetes is tests/argo_ci_poller/test_janitor.py's (its cluster,
handler and object builders). Here it listens on localhost on a high port
with its own certificate, so no root, no port 443 and no /etc/hosts entry
are needed; the script's API address, service account folder and
/ci-scripts are pointed at it and at temp folders. Between sweeps the
Workflow PATCHes the script made are applied (JSON merge patch), deleted
pods go, and every timestamp moves back, as if minutes had passed.

Each property names the bug it would have caught (bugs.tsv); prove.py runs
it on the code from just before that bug's fix and expects it to fail."""
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from hypothesis import assume, example, given, settings, strategies as st

import props

sys.path.insert(0, str(props.HERE.parent / 'argo_ci_poller'))
_spec = importlib.util.spec_from_file_location('janitor_harness', props.HERE.parent / 'argo_ci_poller/test_janitor.py')
J = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(J)
import fakes  # noqa: E402

cluster = J.cluster
TMP = Path(tempfile.mkdtemp(prefix='janitor-props-'))
SA = TMP / 'sa'
SCRIPTS = TMP / 'ci-scripts'
PORT = None
ISO = re.compile(r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')
EPOCH_MARKS = ('argo-ci/orphan-since', 'argo-ci/stalled-since', 'argo-ci/clear')


def tearDownModule():
    # The fake service account token and key: never leave them behind.
    shutil.rmtree(TMP, ignore_errors=True)


def setUpModule():
    global PORT
    SA.mkdir()
    SCRIPTS.mkdir()
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-keyout', str(TMP / 'kube.key'), '-out', str(SA / 'ca.crt'), '-subj', '/CN=localhost',
                    '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1'], check=True, capture_output=True)
    (SA / 'token').write_text(fakes.SA_TOKEN)
    (SA / 'namespace').write_text(J.CI_NS)
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        PORT = s.getsockname()[1]
    fakes.serve(J.handler(), PORT, str(SA / 'ca.crt'), str(TMP / 'kube.key'))
    (TMP / 'bin').mkdir()
    (TMP / 'bin/sleep').write_text('#!/bin/sh\nexit 0\n')
    (TMP / 'bin/sleep').chmod(0o755)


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


def sweep(**parameters):
    """One run of the janitor with its CronWorkflow's parameters and these
    overrides (wedge check off, as test_janitor.py's sweeps do)."""
    for name in ('record.sh', 'dep-reason.sh'):
        data = props.docs(props.engine('scripts.yaml'))[0]['data']
        if name in data:
            (SCRIPTS / name).write_text(data[name])
    spec, script, text = janitor()
    params = {p['name']: J.fill(str(p.get('value', ''))) for p in spec.get('arguments', {}).get('parameters', [])}
    params.update({'wedge-after': 'off', 'dry-run': 'false'})
    params.update({k.replace('_', '-'): str(v) for k, v in parameters.items()})
    env = {}
    for e in script.get('env', []):
        m = re.fullmatch(r'\{\{workflow\.parameters\.([\w-]+)\}\}', str(e.get('value', '')))
        env[e['name']] = params.get(m[1], '') if m else J.fill(str(e.get('value', ''))) \
            if str(e.get('value', '')).startswith('$(') else 'ci-janitor-props'
    # The pod installs curl and jq; here they are on PATH. Every version's
    # install line goes, however it was worded.
    text = re.sub(r'^.*\bapk add\b.*$', ':', text, flags=re.M)
    text = (text.replace('https://kubernetes.default.svc', f'https://localhost:{PORT}')
            .replace('/var/run/secrets/kubernetes.io/serviceaccount', str(SA))
            .replace('/ci-scripts/', f'{SCRIPTS}/'))
    # The janitor pod is stock Alpine: busybox ash where it is installed (#827).
    r = subprocess.run(props.shells()[0], input=J.fill(text), text=True, capture_output=True, timeout=300,
                       env={'PATH': f'{TMP}/bin:{os.environ["PATH"]}', 'HOME': str(TMP), **env,
                            'PROMETHEUS_URL': '', 'RECORD_RETRY_DELAY': '0', 'DEP_NOTES': str(TMP / 'notes')})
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


if __name__ == '__main__':
    unittest.main()
