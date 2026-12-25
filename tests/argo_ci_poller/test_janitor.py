"""ci-janitor's real script against a fake Kubernetes.

run.sh runs this, in a container or in your shell; podbox.py moves the
pod's paths and ports to where any user can have them. Each test sets up
the runs, pods and volumes the cluster holds, runs engine/janitor/janitor.sh as its CronWorkflow
gives it (its env from the workflow's parameters), and judges it by what
reached Kubernetes: the Workflows patched or deleted, the pods and volumes
deleted, the Deployment patched. It never looks inside the script.

The wedge check waits a minute between its two looks: the test puts a `sleep`
that returns at once ahead of the real one. Every test but the wedge ones
turns the wedge check off (wedge-after=off), so what it judges is the rule
it is about.
"""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit
from http.server import BaseHTTPRequestHandler

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fakes  # noqa: E402
import podbox  # noqa: E402

ENGINE = HERE.parents[1] / 'engine'
CI_NS, WF_NS, CONTROLLER = 'argo-ci', 'argo-workflows', 'argo-workflows-workflow-controller'
LOCK = 'argo-ci/ConfigMap/ci-limits/repo-ci'
VM_LOCK = 'argo-ci/ConfigMap/ci-limits/vm'
WAITING = f'Waiting for {LOCK} lock'
RESTARTED_AT = 'kubectl.kubernetes.io/restartedAt'
# The pod's paths and the fakes' ports, set by setUpModule.
box = None
RECORD_PORT = PROM_PORT = None


def iso(minutes_ago):
    t = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return t.strftime('%Y-%m-%dT%H:%M:%SZ')


def epoch(minutes_ago):
    return str(int((datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)).timestamp()))


class Cluster:
    """What the fake Kubernetes holds, and every write made to it."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.workflows = {}     # (namespace, name) -> Workflow
        self.unlisted = set()   # names the list leaves out, as a list taken a moment before the run was made
        self.pods = {}          # (namespace, name) -> Pod
        self.volumes = {}       # (namespace, name) -> PersistentVolumeClaim
        self.limits = {'vm': '1', 'repo-ci': '2'}
        self.quarantine = {}    # ci-quarantine's data: key -> JSON entry
        self.controller = {'spec': {'template': {'metadata': {'annotations': {}}}}}
        self.writes = []        # (method, path, body)
        self.refuse = {}        # method -> (HTTP status, message) every request of that method is answered with
        self.refuse = {}        # method -> (HTTP status, message) every request of that method is answered with
        self.logs = {}          # (namespace, pod) -> its main container's log, Kubernetes' timestamps on; absent: 400
        self.broken_pod_lists = set()  # runs whose own pod list (labelSelector ...workflow=<run>) answers 500

    def deleted(self, kind):
        return sorted(p.split('/')[-1] for m, p, _ in self.writes if m == 'DELETE' and f'/{kind}/' in p)

    def patches(self, kind='workflows'):
        # Without the "cluster full" notes (notes()), which ride along with
        # whatever else the sweep does about a pod that waits for CPU.
        return {p.split('/')[-1]: b for m, p, b in self.writes if m == 'PATCH' and f'/{kind}/' in p
                and set((b.get('metadata') or {}).get('annotations') or ()) != {'argo-ci/pending-reason'}}

    def acts(self):
        # Every write but the notes.
        return [w for w in self.writes if not (w[0] == 'PATCH' and set((w[2].get('metadata') or {}).get('annotations') or ()) == {'argo-ci/pending-reason'})]

    def notes(self):
        return {p.split('/')[-1]: b['metadata']['annotations']['argo-ci/pending-reason'] for m, p, b in self.writes
                if m == 'PATCH' and set((b.get('metadata') or {}).get('annotations') or ()) == {'argo-ci/pending-reason'}}


cluster = Cluster()
record = fakes.RunRecord()
# What the Overlay's record-send and record-url hold for the sweep being run.
RECORD = {'send': '0', 'url': ''}
# What the fake Prometheus answers: repo -> median seconds of a vm check, or
# None for an error.
history = {}


def prometheus():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            if history is None or not self.path.startswith('/api/v1/query'):
                self.send_response(500)
                self.end_headers()
                return
            result = [{'metric': {'repo': repo}, 'value': [0, str(seconds)]} for repo, seconds in history.items()]
            data = json.dumps({'status': 'success', 'data': {'resultType': 'vector', 'result': result}}).encode()
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler


def handler():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, body=None):
            data = json.dumps(body if body is not None else {}).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def handle_any(self, method):
            if self.headers.get('Authorization') != 'Bearer ' + fakes.SA_TOKEN:
                return self.reply(401, {'message': 'Unauthorized'})
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            length = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            with cluster.lock:
                if method != 'GET':
                    cluster.writes.append((method, url.path, body))
                if method in cluster.refuse:
                    return self.reply(cluster.refuse[method][0], {'message': cluster.refuse[method][1]})
                if method in cluster.refuse:
                    return self.reply(cluster.refuse[method][0], {'message': cluster.refuse[method][1]})
                return self.route(method, url.path, query)

        def route(self, method, path, query):
            m = re.fullmatch(r'/apis/argoproj.io/v1alpha1/namespaces/([^/]+)/workflows(?:/([^/]+))?', path)
            if m and m[2] is None and method == 'GET':
                items = [w for (ns, n), w in cluster.workflows.items() if ns == m[1] and n not in cluster.unlisted]
                if 'completed!=true' in query.get('labelSelector', []):
                    items = [w for w in items if w['metadata'].get('labels', {}).get('workflows.argoproj.io/completed') != 'true']
                if 'PartialObjectMetadataList' in self.headers.get('Accept', ''):
                    items = [{'metadata': w['metadata']} for w in items]
                return self.reply(200, {'items': items})
            if m and m[2]:
                if (m[1], m[2]) not in cluster.workflows:
                    return self.reply(404, {'message': 'not found'})
                if method == 'DELETE':
                    del cluster.workflows[(m[1], m[2])]
                if method == 'GET':
                    w = cluster.workflows[(m[1], m[2])]
                    return self.reply(200, {'metadata': w['metadata']} if 'PartialObjectMetadata' in self.headers.get('Accept', '') else w)
                return self.reply(200, {})
            m = re.fullmatch(r'/api/v1/namespaces/([^/]+)/pods/([^/]+)/log', path)
            if m and method == 'GET':
                if (m[1], m[2]) not in cluster.logs or query.get('container') != ['main']:
                    return self.reply(400, {'message': 'container "main" is waiting to start'})
                lines = cluster.logs[(m[1], m[2])].splitlines()
                tail = int((query.get('tailLines') or ['0'])[0]) or len(lines)
                data = ''.join(line + '\n' for line in lines[-tail:]).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'text/plain')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)
                return
            m = re.fullmatch(r'/api/v1/namespaces/([^/]+)/pods(?:/([^/]+))?', path)
            if m and m[2] is None and method == 'GET':
                for run in cluster.broken_pod_lists:
                    if f'workflows.argoproj.io/workflow={run}' in query.get('labelSelector', []):
                        return self.reply(500, {'message': 'etcdserver: request timed out'})
                gone = [f'status.phase!={p}' for p in ('Succeeded', 'Failed')]
                items = [p for (ns, _), p in cluster.pods.items() if ns == m[1]
                         and 'workflows.argoproj.io/workflow' in p['metadata'].get('labels', {})
                         and (not query.get('fieldSelector') or p['status']['phase'] not in ('Succeeded', 'Failed'))]
                assert not query.get('fieldSelector') or query['fieldSelector'] == [','.join(gone)], query
                return self.reply(200, {'items': items})
            if m and m[2] and method == 'DELETE':
                return self.reply(200, {})
            m = re.fullmatch(r'/api/v1/namespaces/([^/]+)/persistentvolumeclaims(?:/([^/]+))?', path)
            if m and m[2] is None and method == 'GET':
                return self.reply(200, {'items': [v for (ns, _), v in cluster.volumes.items() if ns == m[1]]})
            if m and m[2] and method == 'DELETE':
                return self.reply(200, {})
            if path == f'/api/v1/namespaces/{CI_NS}/configmaps/ci-limits' and method == 'GET':
                return self.reply(200, {'data': cluster.limits})
            if path == f'/api/v1/namespaces/{CI_NS}/configmaps/ci-quarantine':
                if cluster.quarantine is None:
                    return self.reply(404, {'message': 'not found'})
                if method == 'PATCH':
                    for k, v in cluster.writes[-1][2]['data'].items():
                        cluster.quarantine.pop(k, None) if v is None else cluster.quarantine.__setitem__(k, v)
                return self.reply(200, {'data': cluster.quarantine})
            if path == f'/apis/apps/v1/namespaces/{WF_NS}/deployments/{CONTROLLER}':
                return self.reply(200, cluster.controller)
            return self.reply(404, {'message': f'not found: {method} {path}'})

        do_GET = lambda self: self.handle_any('GET')  # noqa: E731
        do_DELETE = lambda self: self.handle_any('DELETE')  # noqa: E731
        do_PATCH = lambda self: self.handle_any('PATCH')  # noqa: E731

    return Handler


def setUpModule():
    global box, RECORD_PORT, PROM_PORT
    box = podbox.Box('janitor-test', ['/ci-scripts'])
    box.serve_kube(handler())
    PROM_PORT = box.serve(prometheus())
    RECORD_PORT = box.serve(fakes.record_handler(record))
    mount_scripts(yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data'])
    box.fake_sleep()


def tearDownModule():
    box.close()


def mount_scripts(scripts):
    """Of ci-scripts' files (older Engines have fewer), those the janitor reads."""
    box.path('/ci-scripts').mkdir(exist_ok=True)
    for name in ('record.sh', 'dep-reason.sh'):
        if name in scripts:
            (box.path('/ci-scripts') / name).write_text(box.point(scripts[name]))


def fill(text):
    """The Engine's kustomize vars, as platform's Overlay fills them."""
    for var, value in [('CI_NAMESPACE', CI_NS), ('WORKFLOWS_NAMESPACE', WF_NS), ('WORKFLOWS_CONTROLLER', CONTROLLER),
                       ('TIER_URGENT', '10'), ('TIER_CI_MAIN', '9'), ('TIER_NORMAL', '1'),
                       ('CONTROL_PRIORITY_CLASS', ''), ('PROMETHEUS_URL', ''),
                       ('RECORD_SEND', RECORD['send']), ('RECORD_URL', RECORD['url'])]:
        text = text.replace('$(' + var + ')', value)
    return text


def sweep(dry_run=False, prometheus=None, **parameters):
    """One run of the janitor script, with the CronWorkflow's parameters and
    these overrides. Returns its output."""
    doc = yaml.safe_load((ENGINE / 'janitor.yaml').read_text())
    spec = doc['spec']['workflowSpec']
    params = {p['name']: fill(p['value']) for p in spec['arguments']['parameters']}
    params.update({'wedge-after': 'off', 'dry-run': 'true' if dry_run else 'false'})
    params.update({k.replace('_', '-'): v for k, v in parameters.items()})
    env = {}
    for e in spec['templates'][0]['script']['env']:
        m = re.fullmatch(r'\{\{workflow\.parameters\.([\w-]+)\}\}', e['value'])
        env[e['name']] = params[m[1]] if m else fill(e['value']) if e['value'].startswith('$(') else 'ci-janitor-test'
    result = box.run(fill((ENGINE / 'janitor/janitor.sh').read_text()), timeout=300,
                     **{**env, 'PROMETHEUS_URL': prometheus or '', 'RECORD_RETRY_DELAY': '0'})
    assert result.returncode == 0, f'janitor failed ({result.returncode}):\n{result.stderr}'
    return result.stdout + result.stderr


def workflow(name, ns=CI_NS, started=None, created=None, priority=0, shutdown=None, phase='Running',
             message=None, nodes=None, holding=(), done=False, annotations=None, template='repo-ci', repo=None,
             ref=None, sha=None, labels=None, extra=None):
    """A Workflow as Argo records it. started/created: minutes ago."""
    status = {'phase': 'Succeeded' if done else phase}
    if started is not None:
        status['startedAt'] = iso(started)
    if message:
        status['message'] = message
    if nodes:
        status['nodes'] = nodes
    if holding:
        status['synchronization'] = {'semaphore': {'holding': [{'semaphore': s, 'holders': [h]} for s, h in holding]}}
    spec = {'priority': priority, 'workflowTemplateRef': {'name': template}}
    if shutdown:
        spec['shutdown'] = shutdown
    if repo:
        spec['arguments'] = {'parameters': [{'name': 'repo', 'value': repo}] + (
            [{'name': 'sha', 'value': sha}, {'name': 'ref', 'value': ref}] if ref else []) + [
            {'name': k, 'value': v} for k, v in (extra or {}).items()]}
    labels = dict(labels or {})
    if done:
        labels['workflows.argoproj.io/completed'] = "true"
    cluster.workflows[(ns, name)] = {
        'metadata': {'name': name, 'namespace': ns, 'uid': name + '-uid', 'resourceVersion': '7',
                     'creationTimestamp': iso(created if created is not None else (started or 0) + 1),
                     'labels': labels, 'annotations': annotations or {}},
        'spec': spec, 'status': status}


def waiting(name, minutes, priority=0, **kw):
    """A run that has waited for the repo-ci slot for this many minutes."""
    workflow(name, created=minutes, priority=priority, phase='Pending', message=WAITING, **kw)


def holder(name, started, priority=0, **kw):
    workflow(name, started=started, priority=priority, holding=[(LOCK, name)], **kw)


def pod(name, run, phase='Running', age=1, ns=CI_NS, nocpu=False):
    status = {'phase': phase}
    if nocpu:
        status['conditions'] = [{'type': 'PodScheduled', 'status': 'False', 'reason': 'Unschedulable',
                                 'message': '0/3 nodes are available: 2 Insufficient cpu, 1 volume node affinity conflict.'}]
    cluster.pods[(ns, name)] = {
        'metadata': {'name': name, 'labels': {'workflows.argoproj.io/workflow': run}, 'creationTimestamp': iso(age)},
        'status': status}


def failed_pod(name, run, finished=15, reason='StartError', check='unit', image='registry/cimg/node@sha256:aa', keep=False, ns=CI_NS):
    """A pod that ended: reason is the terminated reason of its main container."""
    pod(name, run, phase='Failed', age=finished + 1, ns=ns)
    p = cluster.pods[(ns, name)]
    p['metadata']['annotations'] = {'argo-ci/check': check}
    if keep:
        p['metadata']['labels']['argo-ci/keep-logs'] = 'true'
    p['spec'] = {'containers': [{'name': 'main', 'image': image}]}
    p['status']['containerStatuses'] = [{'name': 'main', 'state': {'terminated': {
        'reason': reason, 'finishedAt': iso(finished)}}}]


def waiting_pod(name, run, age=1, reason=None, scheduled=None, check='unit', image='registry/cimg/node@sha256:aa', claims=(), ns=CI_NS):
    """A Pending pod: waiting on a container reason, or not scheduled for this scheduler message."""
    pod(name, run, phase='Pending', age=age, ns=ns)
    p = cluster.pods[(ns, name)]
    p['metadata']['annotations'] = {'argo-ci/check': check}
    p['spec'] = {'containers': [{'name': 'main', 'image': image}],
                 'volumes': [{'name': c, 'persistentVolumeClaim': {'claimName': c}} for c in claims]}
    if reason:
        p['status']['containerStatuses'] = [{'name': 'main', 'state': {'waiting': {'reason': reason}}}]
    if scheduled:
        p['status']['conditions'] = [{'type': 'PodScheduled', 'status': 'False', 'message': scheduled}]


def quarantined(check, image, minutes_ago=10, release='none', cause='StartError on the image'):
    key = f'{check}--{re.sub("[^A-Za-z0-9._-]", "_", image)[-60:]}'
    cluster.quarantine[key] = json.dumps({'check': check, 'image': image, 'cause': 'start-error', 'why': cause,
                                          'release': release, 'since': int(epoch(minutes_ago))})
    return key


def volume(name, run, ns=CI_NS):
    cluster.volumes[(ns, name)] = {'metadata': {'name': name, 'ownerReferences': [{'kind': 'Workflow', 'name': run}]}}


class JanitorTests(unittest.TestCase):
    def setUp(self):
        cluster.reset()

    def test_script_is_all_the_cronworkflow_runs(self):
        doc = yaml.safe_load((ENGINE / 'janitor.yaml').read_text())
        script = doc['spec']['workflowSpec']['templates'][0]['script']
        self.assertEqual(script['source'].strip(), 'exec sh /janitor/janitor.sh')
        self.assertEqual([m['mountPath'] for m in script['volumeMounts']], ['/janitor', '/ci-scripts'])

    # Rule 1: hung runs.
    def test_the_sweep_notes_what_the_kubernetes_api_answered(self):
        # Health signals (#476): the run's `deps` output, which ci-watch
        # publishes as argo_ci_dependency_up{component="janitor"}.
        deps = box.path('/tmp/deps')
        for refused, reason in [(None, 'ok'),
                                ((400, 'admission webhook "x.kyverno.svc" denied the request: policy'), 'admission_denied'),
                                ((403, 'forbidden: User cannot patch workflows'), 'forbidden_403')]:
            with self.subTest(reason=reason):
                cluster.reset()
                deps.unlink(missing_ok=True)
                box.path('/tmp/dep-notes').unlink(missing_ok=True)
                workflow('ci-hung', started=310)
                if refused:
                    cluster.refuse.update(PATCH=refused, DELETE=refused)
                sweep()
                self.assertEqual(json.loads(deps.read_text()), {'kubernetes-api': reason})

    def test_run_past_stop_after_is_stopped_and_marked(self):
        workflow('ci-hung', started=110)
        workflow('ci-fine', started=90)
        sweep()
        self.assertEqual(list(cluster.patches()), ['ci-hung'])
        body = cluster.patches()['ci-hung']
        self.assertEqual(body['spec'], {'shutdown': 'Stop'})
        self.assertIn('argo-ci/janitor-stopped', body['metadata']['annotations'])

    def test_run_past_delete_after_is_deleted(self):
        workflow('ci-ancient', started=190)
        workflow('ci-fine', started=90)
        sweep()
        self.assertEqual(cluster.deleted('workflows'), ['ci-ancient'])
        self.assertEqual(cluster.patches(), {})

    def test_run_stopped_over_an_hour_ago_is_terminated(self):
        workflow('ci-stuck', started=100, shutdown='Stop', annotations={'argo-ci/janitor-stopped': epoch(70)})
        pod('ci-stuck-pod', 'ci-stuck')
        sweep()
        self.assertEqual(cluster.patches(), {'ci-stuck': {'spec': {'shutdown': 'Terminate'}}})

    def test_run_stopped_less_than_an_hour_ago_is_left_finishing(self):
        workflow('ci-stopping', started=100, shutdown='Stop', annotations={'argo-ci/janitor-stopped': epoch(20)})
        pod('ci-stopping-pod', 'ci-stopping')
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_queued_run_told_to_stop_is_marked_for_the_poller_not_deleted(self):
        # A deleted run has no exit handler to end its GitHub Statuses, and
        # this sweep has no GitHub access: github-poller ends them, then
        # deletes the run (ADR 0014).
        waiting('ci-superseded', 10, shutdown='Stop')
        sweep()
        self.assertEqual(cluster.deleted('workflows'), [])
        self.assertEqual(list(cluster.patches()), ['ci-superseded'])
        self.assertEqual(set(cluster.patches()['ci-superseded']['metadata']['annotations']), {'argo-ci/clear'})
        self.assertEqual(cluster.patches()['ci-superseded'].get('spec'), None)

    def test_marked_run_is_left_to_the_poller_for_clear_after_minutes(self):
        waiting('ci-superseded', 40, shutdown='Stop', annotations={'argo-ci/clear': epoch(29)})
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_marked_run_the_poller_did_not_clear_is_deleted(self):
        # A hand run, with no repo or commit for the poller to end Statuses on.
        waiting('ci-hand', 90, shutdown='Stop', annotations={'argo-ci/clear': epoch(31)})
        sweep()
        self.assertEqual(cluster.deleted('workflows'), ['ci-hand'])

    def test_clear_after_is_a_parameter(self):
        waiting('ci-hand', 90, shutdown='Stop', annotations={'argo-ci/clear': epoch(11)})
        sweep(clear_after='10')
        self.assertEqual(cluster.deleted('workflows'), ['ci-hand'])

    def test_queued_run_told_to_stop_in_the_workflows_namespace_is_deleted_at_once(self):
        # No GitHub Statuses there: image builds and hand-run workflows.
        workflow('build-stopped', ns=WF_NS, created=10, phase='Pending', message=WAITING, shutdown='Stop')
        sweep()
        self.assertEqual(cluster.deleted('workflows'), ['build-stopped'])

    def test_queued_run_not_told_to_stop_is_never_stopped_on_age(self):
        waiting('ci-patient', 600, priority=2)
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_finished_runs_are_not_touched(self):
        workflow('ci-done', started=900, done=True)
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_workflows_namespace_is_swept_too(self):
        workflow('build-image', ns=WF_NS, started=310)
        sweep()
        self.assertEqual(cluster.deleted('workflows') + list(cluster.patches()), ['build-image'])

    def test_janitor_skip_leaves_every_rule_alone(self):
        skip = {'argo-ci/janitor': 'skip'}
        workflow('ci-hung', started=490, annotations=skip)
        waiting('ci-told', 10, shutdown='Stop', annotations=skip)
        waiting('ci-old', 120, priority=1, annotations=skip)
        pod('ci-hung-pod', 'ci-hung', phase='Pending', age=90)
        pod('ci-hung-dead-node', 'ci-hung', age=90)
        cluster.pods[(CI_NS, 'ci-hung-dead-node')]['metadata']['deletionTimestamp'] = iso(30)
        sweep()
        self.assertEqual(cluster.writes, [])

    # Rule 1b: stopped runs with no pod left.
    def test_stopped_run_with_no_live_pod_is_marked_then_terminated_then_deleted(self):
        workflow('ci-orphan', started=60, shutdown='Stop')
        workflow('ci-fine', started=20)
        sweep()
        self.assertEqual(list(cluster.patches()), ['ci-orphan'])
        self.assertEqual(set(cluster.patches()['ci-orphan']['metadata']['annotations']), {'argo-ci/orphan-since'})
        cluster.reset()
        workflow('ci-orphan', started=60, shutdown='Stop', annotations={'argo-ci/orphan-since': epoch(6)})
        sweep()
        self.assertEqual(cluster.patches(), {'ci-orphan': {'spec': {'shutdown': 'Terminate'}}})
        cluster.reset()
        workflow('ci-orphan', started=60, shutdown='Terminate', annotations={'argo-ci/orphan-since': epoch(16)})
        sweep()
        self.assertEqual(cluster.deleted('workflows'), ['ci-orphan'])

    def test_preempted_run_terminated_is_marked_for_the_poller_to_close_its_statuses(self):
        # #1114, 12b637a: a vm run stopped for an Urgent run, then
        # terminated with no live pod. Terminate runs no exit handler, and
        # this sweep has no GitHub access, so the run is marked for
        # github-poller to close the Statuses it left pending.
        stopped = {'argo-ci/preempted': epoch(8), 'argo-ci/janitor-stopped': epoch(8),
                   'argo-ci/orphan-since': epoch(6)}
        workflow('ci-x-12b637ad0912-vm', started=60, shutdown='Stop', annotations=stopped,
                 labels={'argo-ci/parent': 'ci-x-12b637ad0912'})
        sweep()
        patch = cluster.patches()['ci-x-12b637ad0912-vm']
        self.assertEqual(patch['spec'], {'shutdown': 'Terminate'})
        self.assertEqual(set(patch['metadata']['annotations']), {'argo-ci/close-statuses'})
        self.assertRegex(patch['metadata']['annotations']['argo-ci/close-statuses'], r'^[0-9]+$')
        # An hour after the Stop, the same.
        cluster.reset()
        workflow('ci-stuck', started=100, shutdown='Stop',
                 annotations={'argo-ci/preempted': epoch(70), 'argo-ci/janitor-stopped': epoch(70)})
        pod('ci-stuck-pod', 'ci-stuck')
        sweep()
        self.assertEqual(set(cluster.patches()['ci-stuck']['metadata']['annotations']), {'argo-ci/close-statuses'})

    def lost_vm_world(self, parent_uid=None, preempted=True, parent=True):
        """#1123, 8d5255f on owner/app#894: the parent Succeeded and
        made its vm run; ci-janitor stopped the vm run for an Urgent run,
        terminated it with no live pod, and 15 minutes after the mark rule
        1b deletes it, though it never ended."""
        name = 'ci-owner-app-8d5255f776dd'
        if parent:
            workflow(name, started=120, done=True, repo='owner/app', ref='pull/894', sha='8d5255f776dd' + 'a' * 28)
        annotations = {'argo-ci/orphan-since': epoch(16), 'argo-ci/janitor-stopped': epoch(25)}
        if preempted:
            annotations['argo-ci/preempted'] = epoch(25)
        workflow(name + '-vm', started=60, shutdown='Terminate', annotations=annotations,
                 labels={'argo-ci/parent': name}, repo='owner/app', ref='pull/894',
                 sha='8d5255f776dd' + 'a' * 28,
                 extra={'parent': f'https://workflows.example.internal/workflows/argo-ci/{name}?uid={parent_uid or name + "-uid"}'})
        return name

    def test_preempted_vm_run_deleted_by_rule_1b_hands_its_marks_to_its_parent(self):
        # The delete takes the vm run's argo-ci/preempted and
        # argo-ci/close-statuses with it, and this sweep has no GitHub
        # access: its parent, which ended and is kept, is marked first, for
        # github-poller to close the Statuses and ci-rerun to re-run it.
        name = self.lost_vm_world()
        sweep()
        acts = [(m, p.split('/')[-1]) for m, p, _ in cluster.acts()]
        self.assertEqual(acts, [('PATCH', name), ('DELETE', name + '-vm')])
        marks = cluster.patches()[name]['metadata']
        self.assertEqual(marks['uid'], name + '-uid')
        self.assertEqual(set(marks['annotations']), {'argo-ci/preempted', 'argo-ci/close-statuses', 'argo-ci/vm-lost'})
        self.assertRegex(marks['annotations']['argo-ci/preempted'], r'^[0-9]+$')
        self.assertRegex(marks['annotations']['argo-ci/close-statuses'], r'^[0-9]+$')
        self.assertEqual(marks['annotations']['argo-ci/vm-lost'], name + '-vm-uid')

    def test_lost_vm_run_whose_parent_cant_be_marked_waits_for_the_next_sweep(self):
        name = self.lost_vm_world()
        cluster.refuse['PATCH'] = (500, 'etcd is slow')
        sweep()
        self.assertEqual(cluster.deleted('workflows'), [])
        cluster.refuse.clear()
        sweep()
        self.assertEqual(cluster.deleted('workflows'), [name + '-vm'])

    def test_lost_vm_run_whose_parent_has_not_ended_waits_for_it(self):
        # The marks go on a finished run only: deleted now, the vm run would
        # take them with it, as in #1123.
        name = self.lost_vm_world()
        parent = cluster.workflows[(CI_NS, name)]
        del parent['metadata']['labels']['workflows.argoproj.io/completed']
        parent['status']['phase'] = 'Running'
        out = sweep()
        self.assertIn(f'{name}, the parent of preempted vm run {name}-vm, has not ended', out)
        self.assertEqual(cluster.deleted('workflows'), [])
        self.assertNotIn('argo-ci/vm-lost', json.dumps(cluster.patches()))
        parent['metadata']['labels']['workflows.argoproj.io/completed'] = 'true'
        parent['status']['phase'] = 'Succeeded'
        cluster.writes = []
        sweep()
        self.assertEqual(cluster.deleted('workflows'), [name + '-vm'])
        self.assertIn('argo-ci/vm-lost', cluster.patches()[name]['metadata']['annotations'])

    def test_lost_vm_run_with_no_parent_to_mark_is_deleted_as_before(self):
        # Its parent gone, a newer run of the commit, or a vm run not
        # stopped for an Urgent run: nothing is marked.
        for case in ['parent-gone', 'other-parent', 'not-preempted']:
            with self.subTest(case=case):
                cluster.reset()
                name = self.lost_vm_world(parent=case != 'parent-gone', preempted=case != 'not-preempted',
                                          parent_uid='a-newer-run' if case == 'other-parent' else None)
                sweep()
                self.assertEqual(cluster.patches(), {})
                self.assertEqual(cluster.deleted('workflows'), [name + '-vm'])

    def test_lost_vm_run_dry_run_changes_nothing(self):
        self.lost_vm_world()
        out = sweep(dry_run=True)
        self.assertEqual(cluster.writes, [])
        self.assertIn('would mark ci-owner-app-8d5255f776dd for github-poller', out)

    def test_stopped_run_with_a_live_pod_is_not_an_orphan(self):
        workflow('ci-stopping', started=60, shutdown='Stop', annotations={'argo-ci/orphan-since': epoch(40)})
        pod('ci-stopping-pod', 'ci-stopping', phase='Running')
        sweep()
        self.assertEqual(cluster.deleted('workflows'), [])
        self.assertNotIn('terminate', json.dumps(cluster.patches()))

    def test_stopped_run_with_only_dead_pods_is_an_orphan(self):
        workflow('ci-orphan', started=60, shutdown='Stop', annotations={'argo-ci/orphan-since': epoch(16)})
        pod('ci-orphan-pod', 'ci-orphan', phase='Failed')
        sweep()
        self.assertEqual(cluster.deleted('workflows'), ['ci-orphan'])

    def test_orphan_before_terminate_after_is_left_alone(self):
        workflow('ci-orphan', started=60, shutdown='Stop', annotations={'argo-ci/orphan-since': epoch(3)})
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_orphan_rule_dry_run_and_skip_change_nothing(self):
        workflow('ci-orphan', started=60, shutdown='Stop', annotations={'argo-ci/orphan-since': epoch(16)})
        workflow('ci-kept', started=60, shutdown='Stop',
                 annotations={'argo-ci/orphan-since': epoch(16), 'argo-ci/janitor': 'skip'})
        sweep(dry_run=True)
        self.assertEqual(cluster.writes, [])
        sweep()
        self.assertEqual(cluster.deleted('workflows'), ['ci-orphan'])

    def test_stopped_run_waiting_for_a_lock_is_terminated_then_deleted(self):
        # It also holds a sandbox slot (28 Oct): a stopped run must not wait.
        workflow('ci-vm-waiting', created=60, shutdown='Stop', message=WAITING,
                 holding=[('argo-ci/ConfigMap/ci-limits/sandbox', 'ci-vm-waiting')],
                 annotations={'argo-ci/orphan-since': epoch(6)})
        sweep()
        self.assertEqual(cluster.patches(), {'ci-vm-waiting': {'spec': {'shutdown': 'Terminate'}}})
        cluster.reset()
        workflow('ci-vm-waiting', created=60, shutdown='Terminate', message=WAITING,
                 annotations={'argo-ci/orphan-since': epoch(40)})
        sweep()
        self.assertEqual(cluster.deleted('workflows'), ['ci-vm-waiting'])

    def test_mark_is_removed_when_the_run_has_a_pod_again(self):
        workflow('ci-back', started=60, shutdown='Stop', annotations={'argo-ci/orphan-since': epoch(40)})
        pod('ci-back-pod', 'ci-back')
        sweep()
        self.assertEqual(cluster.patches(), {'ci-back': {'metadata': {'annotations': {'argo-ci/orphan-since': None}}}})

    def test_run_not_told_to_stop_without_a_pod_is_not_an_orphan(self):
        workflow('ci-between-steps', started=60)
        sweep()
        self.assertEqual(cluster.writes, [])

    # Rule 2 and 3: pods and volumes.
    def test_pods_of_gone_runs_and_long_pending_pods_are_deleted(self):
        workflow('ci-live', started=5)
        pod('ci-live-ok', 'ci-live', age=5)
        pod('ci-live-starting', 'ci-live', phase='Pending', age=5)
        pod('ci-live-stuck', 'ci-live', phase='Pending', age=25)
        pod('ci-gone-pod', 'ci-gone', age=40)
        pod('ci-gone-done', 'ci-gone', phase='Succeeded', age=40)
        sweep()
        self.assertEqual(cluster.deleted('pods'), ['ci-gone-pod', 'ci-live-stuck'])

    def test_pod_stuck_terminating_is_force_deleted(self):
        workflow('ci-live', started=5)
        pod('ci-live-dead-node', 'ci-live', age=30)
        pod('ci-live-leaving', 'ci-live', age=30)
        cluster.pods[(CI_NS, 'ci-live-dead-node')]['metadata']['deletionTimestamp'] = iso(8)
        cluster.pods[(CI_NS, 'ci-live-leaving')]['metadata']['deletionTimestamp'] = iso(1)
        sweep()
        self.assertEqual(cluster.deleted('pods'), ['ci-live-dead-node'])
        body = [b for m, p, b in cluster.writes if m == 'DELETE' and p.endswith('/ci-live-dead-node')][0]
        self.assertEqual(body, {'gracePeriodSeconds': 0})

    def test_stuck_terminating_is_a_parameter(self):
        workflow('ci-live', started=5)
        pod('ci-live-dead-node', 'ci-live', age=30)
        cluster.pods[(CI_NS, 'ci-live-dead-node')]['metadata']['deletionTimestamp'] = iso(8)
        sweep(stuck_terminating='15')
        self.assertEqual(cluster.deleted('pods'), [])

    def test_volumes_of_finished_or_missing_runs_are_deleted(self):
        workflow('ci-live', started=5)
        workflow('ci-done', started=50, done=True)
        volume('ci-live-vol', 'ci-live')
        volume('ci-done-vol', 'ci-done')
        volume('ci-gone-vol', 'ci-gone')
        sweep()
        self.assertEqual(cluster.deleted('persistentvolumeclaims'), ['ci-done-vol', 'ci-gone-vol'])

    # Nothing is raised by age (ADR 0014): within a Tier Argo serves the
    # oldest run first.
    def test_waiting_runs_are_never_raised_however_long_they_wait(self):
        waiting('ci-old', 900, priority=1)
        waiting('ci-older', 900, priority=0)
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_bump_after_is_gone(self):
        doc = yaml.safe_load((ENGINE / 'janitor.yaml').read_text())
        names = {p['name'] for p in doc['spec']['workflowSpec']['arguments']['parameters']}
        self.assertNotIn('bump-after', names)
        self.assertNotIn('fast-lane', names)

    # Rule 4: Urgent makes room.
    def test_urgent_run_stops_the_lowest_latest_started_holder(self):
        waiting('ci-fast', 5, priority=10)
        holder('ci-five', 90, priority=5)
        holder('ci-zero-old', 95, priority=0)
        holder('ci-zero-new', 30, priority=0)
        sweep()
        self.assertEqual(list(cluster.patches()), ['ci-zero-new'])
        body = cluster.patches()['ci-zero-new']
        self.assertEqual(body['spec'], {'shutdown': 'Stop'})
        self.assertEqual(body['metadata']['uid'], 'ci-zero-new-uid')
        self.assertEqual(set(body['metadata']['annotations']), {'argo-ci/preempted', 'argo-ci/janitor-stopped'})

    def test_urgent_never_stops_a_ci_main_or_urgent_holder(self):
        waiting('ci-fast', 5, priority=10)
        holder('ci-main', 30, priority=9)
        sweep()
        self.assertEqual(cluster.writes, [])
        cluster.reset()
        waiting('ci-fast', 5, priority=10)
        holder('ci-other-urgent', 30, priority=10)
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_an_urgent_run_waiting_for_a_turn_that_ends_with_one_check_stops_nobody(self):
        # #44: a route place or a Sandbox Lane place is one Check's, freed when that Check ends, and Argo gives
        # it to the Urgent run first. Stopping the holder's whole run for it
        # threw away every Check the run had left.
        for lock in ('route', 'route.acme.platform', 'sandbox'):
            with self.subTest(lock=lock):
                cluster.reset()
                sem = f'argo-ci/ConfigMap/ci-limits/{lock}'
                workflow('ci-fast-vm', started=8, priority=10, template='repo-ci-vm', nodes={
                    'offer': {'phase': 'Pending', 'type': 'Steps', 'startedAt': iso(8),
                              'message': f'Waiting for {sem} lock. Lock status: 0/7'}})
                workflow('ci-normal-vm', started=18, priority=1, template='repo-ci-vm',
                         holding=[(sem, 'ci-normal-vm')])
                sweep()
                self.assertEqual(cluster.writes, [])

    def test_only_urgent_makes_room(self):
        # CI Main (9) used to; ADR 0014 gives it no such right.
        waiting('ci-main', 5, priority=9)
        holder('ci-normal', 30, priority=1)
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_urgent_waits_while_a_run_it_stopped_is_still_finishing(self):
        waiting('ci-fast', 5, priority=10)
        holder('ci-finishing', 30, priority=0, shutdown='Stop', annotations={'argo-ci/preempted': epoch(1)})
        pod('ci-finishing-pod', 'ci-finishing')
        holder('ci-other', 20, priority=0)
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_urgent_leaves_a_skipped_holder(self):
        waiting('ci-fast', 5, priority=10)
        holder('ci-low', 30, priority=0, annotations={'argo-ci/janitor': 'skip'})
        sweep()
        self.assertEqual(cluster.writes, [])

    # Rule 4b: Urgent makes room for a pod.
    def starved_world(self, pending_age=10):
        workflow('ci-fast', started=12, priority=10)
        pod('ci-fast-pod', 'ci-fast', phase='Pending', age=pending_age, nocpu=True)
        for name, started, priority in [('ci-five', 90, 5), ('ci-zero-old', 95, 0), ('ci-zero-new', 30, 0)]:
            workflow(name, started=started, priority=priority)
            pod(name + '-pod', name)

    def test_urgent_pod_without_cpu_stops_the_lowest_latest_started_run(self):
        self.starved_world()
        sweep()
        self.assertEqual(list(cluster.patches()), ['ci-zero-new'])
        body = cluster.patches()['ci-zero-new']
        self.assertEqual(body['spec'], {'shutdown': 'Stop'})
        self.assertEqual(set(body['metadata']['annotations']), {'argo-ci/preempted', 'argo-ci/janitor-stopped'})

    def test_urgent_pod_pending_less_than_preempt_pending_is_given_time(self):
        self.starved_world(pending_age=1)
        sweep()
        self.assertEqual(cluster.acts(), [])

    def test_preempt_pending_is_a_parameter(self):
        self.starved_world(pending_age=1)
        sweep(preempt_pending='0')
        self.assertEqual(list(cluster.patches()), ['ci-zero-new'])

    def test_urgent_pod_pending_for_another_reason_stops_nothing(self):
        self.starved_world()
        cluster.pods[(CI_NS, 'ci-fast-pod')]['status']['conditions'][0]['message'] = '0/3 nodes: 3 node(s) had untolerated taint.'
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_normal_pod_without_cpu_stops_nothing(self):
        self.starved_world()
        cluster.workflows[(CI_NS, 'ci-fast')]['spec']['priority'] = 9
        sweep()
        self.assertEqual(cluster.acts(), [])

    def test_pod_room_never_stops_a_ci_main_or_urgent_run_or_a_skipped_one(self):
        workflow('ci-fast', started=12, priority=10)
        pod('ci-fast-pod', 'ci-fast', phase='Pending', age=10, nocpu=True)
        workflow('ci-main', started=30, priority=9)
        pod('ci-main-pod', 'ci-main')
        workflow('ci-other-urgent', started=30, priority=10)
        pod('ci-other-urgent-pod', 'ci-other-urgent')
        workflow('ci-skip', started=30, priority=0, annotations={'argo-ci/janitor': 'skip'})
        pod('ci-skip-pod', 'ci-skip')
        sweep()
        self.assertEqual(cluster.acts(), [])

    def test_pod_room_never_stops_the_janitor_itself(self):
        self.starved_world()
        workflow('ci-janitor-test', started=1, priority=0)
        pod('ci-janitor-test-pod', 'ci-janitor-test')
        sweep()
        self.assertEqual(list(cluster.patches()), ['ci-zero-new'])

    def test_pod_room_waits_while_a_run_it_stopped_still_has_a_pod(self):
        self.starved_world()
        cluster.workflows[(CI_NS, 'ci-zero-new')]['spec']['shutdown'] = 'Stop'
        cluster.workflows[(CI_NS, 'ci-zero-new')]['metadata']['annotations']['argo-ci/preempted'] = epoch(1)
        sweep()
        self.assertEqual(cluster.acts(), [])

    def test_pod_room_leaves_runs_with_no_running_pod(self):
        workflow('ci-fast', started=12, priority=10)
        pod('ci-fast-pod', 'ci-fast', phase='Pending', age=10, nocpu=True)
        workflow('ci-idle', started=30, priority=0)
        sweep()
        self.assertEqual(cluster.acts(), [])

    # Rule 4 on the VM lock: cost-aware once Prometheus is set (#402).
    def vm_world(self, held_minutes, typical_seconds, priority=0, repo='octo-org/octo-repo'):
        global history
        history = {} if typical_seconds is None else {'octo-org/octo-repo': typical_seconds}
        workflow('ci-vm-fast', created=5, priority=10, phase='Pending', message=f'Waiting for {VM_LOCK} lock')
        workflow('ci-vm-holder', started=held_minutes, priority=priority, repo=repo, holding=[(VM_LOCK, 'ci-vm-holder')])

    def prom(self):
        return f'http://127.0.0.1:{PROM_PORT}'

    def test_vm_holder_with_time_left_is_stopped(self):
        self.vm_world(held_minutes=5, typical_seconds=900)
        sweep(prometheus=self.prom())
        self.assertIn('ci-vm-holder', cluster.patches())

    def test_vm_holder_keyed_namespace_workflow_node_is_timed_from_its_node(self):
        # Under a prometheus-url Argo keys the holder "ns/workflow/node"; the
        # node (taken the VM 5 minutes ago) is timed, not the run's queue time.
        global history
        history = {'octo-org/octo-repo': 900}
        workflow('ci-vm-fast', created=5, priority=10, phase='Pending', message=f'Waiting for {VM_LOCK} lock')
        workflow('ci-vm-holder', started=30, repo='octo-org/octo-repo', nodes={'chk': {'startedAt': iso(5)}},
                 holding=[(VM_LOCK, f'{CI_NS}/ci-vm-holder/chk')])
        sweep(prometheus=self.prom())
        self.assertIn('ci-vm-holder', cluster.patches())

    def test_vm_holder_nearly_done_keeps_its_vm(self):
        self.vm_world(held_minutes=8, typical_seconds=600)
        out = sweep(prometheus=self.prom())
        self.assertEqual(cluster.patches(), {})
        self.assertIn('keeping the holder(s) of ' + VM_LOCK + ' (ci-vm-holder)', out)

    # Rule 1c: a run holding the VM whose VM step makes no progress.
    def vm_holder(self, name='ci-x-vm', quiet=25, pod_phase='Running', log_ago=None, annotations=None, shutdown=None):
        """A vm run holding ci-limits/vm through its check node chk, whose
        last step (the run-vm pod) started `quiet` minutes ago."""
        nodes = {
            'chk': {'id': 'chk', 'name': f'{name}.vm-checks(0)', 'type': 'Retry', 'phase': 'Running',
                    'startedAt': iso(quiet + 5), 'children': ['chk-1']},
            'chk-1': {'id': 'chk-1', 'name': f'{name}.vm-checks(0)(0)', 'type': 'Steps', 'phase': 'Running',
                      'startedAt': iso(quiet + 5), 'children': ['gate', 'src', 'vm']},
            'gate': {'id': 'gate', 'type': 'Pod', 'phase': 'Succeeded', 'startedAt': iso(quiet + 5), 'finishedAt': iso(quiet + 4)},
            'src': {'id': 'src', 'type': 'Pod', 'phase': 'Succeeded', 'startedAt': iso(quiet + 4), 'finishedAt': iso(quiet + 1)},
            'vm': {'id': 'vm', 'type': 'Pod', 'phase': 'Pending' if pod_phase == 'Pending' else 'Running', 'startedAt': iso(quiet)},
            # A sandbox check beside it, busy: not the VM's step.
            'sbx': {'id': 'sbx', 'type': 'Pod', 'phase': 'Running', 'startedAt': iso(1)},
        }
        workflow(name, started=quiet + 30, template='repo-ci-vm', nodes=nodes, shutdown=shutdown,
                 holding=[(VM_LOCK, f'{CI_NS}/{name}/chk')], annotations=annotations)
        pod(f'{name}-run-vm-1', name, phase=pod_phase, age=quiet)
        cluster.pods[(CI_NS, f'{name}-run-vm-1')]['metadata']['annotations'] = {'workflows.argoproj.io/node-id': 'vm'}
        pod(f'{name}-sandbox-1', name, age=1)
        cluster.pods[(CI_NS, f'{name}-sandbox-1')]['metadata']['annotations'] = {'workflows.argoproj.io/node-id': 'sbx'}
        cluster.logs[(CI_NS, f'{name}-sandbox-1')] = f'{iso(0)[:-1]}.000000001Z still testing'
        if log_ago is not None:
            cluster.logs[(CI_NS, f'{name}-run-vm-1')] = f'{iso(quiet)[:-1]}.5Z booting\n{iso(log_ago)[:-1]}.123456789Z [ 42.1] ci-vm-run[7]: step'

    def test_vm_holder_with_no_progress_is_stopped_and_its_vm_pod_deleted(self):
        self.vm_holder(quiet=25, log_ago=24)
        sweep()
        body = cluster.patches()['ci-x-vm']
        self.assertEqual(body['spec'], {'shutdown': 'Stop'})
        notes = body['metadata']['annotations']
        self.assertEqual(set(notes), {'argo-ci/vm-stalled', 'argo-ci/janitor-stopped', 'argo-ci/cause'})
        self.assertIn('no progress', notes['argo-ci/cause'])
        self.assertEqual(cluster.deleted('pods'), ['ci-x-vm-run-vm-1'])

    def test_vm_holder_stuck_booting_counts_as_silent(self):
        # The VM pod never started: no log at all.
        self.vm_holder(quiet=22, pod_phase='Pending')
        sweep()
        self.assertEqual(list(cluster.patches()), ['ci-x-vm'])
        self.assertIn('ci-x-vm-run-vm-1', cluster.deleted('pods'))

    def test_vm_holder_still_logging_is_left_running(self):
        # A long check in one step, but its VM still writes lines.
        self.vm_holder(quiet=40, log_ago=2)
        sweep()
        self.assertEqual(cluster.acts(), [])

    def test_vm_holder_whose_log_cannot_be_read_is_left_running(self):
        self.vm_holder(quiet=40)
        out = sweep()
        self.assertEqual(cluster.acts(), [])
        self.assertIn("can't read the log", out)

    def test_vm_holder_whose_pods_cannot_be_listed_is_left_running(self):
        # Codex on #27: a failed pod list must not read as "no pods", which
        # would judge the run on its steps alone.
        self.vm_holder(quiet=40, log_ago=1)
        cluster.broken_pod_lists.add('ci-x-vm')
        out = sweep()
        self.assertEqual(cluster.acts(), [])
        self.assertIn("can't list the pods of ci-x-vm", out)

    def test_vm_holder_with_recent_steps_is_left_running(self):
        self.vm_holder(quiet=10, log_ago=10)
        sweep()
        self.assertEqual(cluster.acts(), [])

    def test_vm_stall_after_is_a_parameter(self):
        self.vm_holder(quiet=25, log_ago=24)
        sweep(vm_stall_after='30')
        self.assertEqual(cluster.acts(), [])

    def test_vm_stalled_run_is_not_stopped_twice(self):
        # The next sweep sees the mark and waits for the stop to take.
        self.vm_holder(quiet=30, log_ago=30, shutdown='Stop',
                       annotations={'argo-ci/vm-stalled': epoch(3), 'argo-ci/janitor-stopped': epoch(3)})
        sweep()
        self.assertEqual(cluster.acts(), [])

    def test_vm_stalled_run_still_holding_is_terminated_and_its_vm_force_deleted(self):
        self.vm_holder(quiet=35, log_ago=35, shutdown='Stop',
                       annotations={'argo-ci/vm-stalled': epoch(12), 'argo-ci/janitor-stopped': epoch(12)})
        sweep()
        self.assertEqual(cluster.patches(), {'ci-x-vm': {'spec': {'shutdown': 'Terminate'}}})
        self.assertEqual(cluster.deleted('pods'), ['ci-x-vm-run-vm-1'])
        self.assertIn(('DELETE', f'/api/v1/namespaces/{CI_NS}/pods/ci-x-vm-run-vm-1'),
                      [(m, p) for m, p, _ in cluster.writes])

    def test_vm_holder_rule_dry_run_and_skip_change_nothing(self):
        self.vm_holder(quiet=25, log_ago=24)
        out = sweep(dry_run=True)
        self.assertEqual(cluster.writes, [])
        self.assertIn('would stop argo-ci/ci-x-vm and free its VM', out)
        cluster.reset()
        self.vm_holder(quiet=25, log_ago=24, annotations={'argo-ci/janitor': 'skip'})
        sweep()
        self.assertEqual(cluster.acts(), [])

    def test_an_infinite_median_for_one_repo_does_not_hide_the_others(self):
        # histogram_quantile gives +Inf when the median falls in the last bucket.
        global history
        self.vm_world(held_minutes=5, typical_seconds=900)
        history['other/repo'] = '+Inf'
        out = sweep(prometheus=self.prom())
        self.assertIn('ci-vm-holder', cluster.patches())
        self.assertNotIn("can't read the vm check history", out)

    def test_vm_holder_without_history_is_stopped_for_an_urgent_run(self):
        self.vm_world(held_minutes=5, typical_seconds=None)
        sweep(prometheus=self.prom())
        self.assertIn('ci-vm-holder', cluster.patches())

    def test_vm_history_unreadable_keeps_the_vm(self):
        global history
        self.vm_world(held_minutes=5, typical_seconds=900)
        history = None
        out = sweep(prometheus=self.prom())
        self.assertEqual(cluster.patches(), {})
        self.assertIn("can't read the vm check history", out)
        self.assertIn(f'prometheus {self.prom()}: HTTP 500', out)

    def test_vm_history_readable_is_said(self):
        self.vm_world(held_minutes=5, typical_seconds=900)
        out = sweep(prometheus=self.prom())
        self.assertIn('vm check history: 1 repos', out)

    def test_prometheus_not_answering_says_why(self):
        self.vm_world(held_minutes=5, typical_seconds=900)
        out = sweep(prometheus='http://127.0.0.1:1')
        self.assertEqual(cluster.patches(), {})
        self.assertIn("can't read the vm check history", out)
        self.assertIn('prometheus http://127.0.0.1:1: connection refused', out)

    def test_vm_ci_main_holder_is_never_stopped_with_history(self):
        self.vm_world(held_minutes=5, typical_seconds=900, priority=9)
        sweep(prometheus=self.prom())
        self.assertEqual(cluster.patches(), {})

    def test_vm_holder_is_stopped_without_prometheus(self):
        self.vm_world(held_minutes=8, typical_seconds=600)
        sweep()
        self.assertIn('ci-vm-holder', cluster.patches())

    # Rule 5: the wedge restart.
    def wedged_world(self):
        waiting('ci-stuck', 45, priority=5)

    def test_wedge_restarts_the_controller_when_runs_wait_and_no_ci_pod_runs(self):
        self.wedged_world()
        sweep(wedge_after='30')
        patch = cluster.patches('deployments')
        self.assertEqual(list(patch), [CONTROLLER])
        self.assertIn(RESTARTED_AT, patch[CONTROLLER]['spec']['template']['metadata']['annotations'])

    def test_no_restart_while_a_ci_pod_is_running(self):
        self.wedged_world()
        workflow('ci-working', started=20)
        pod('ci-working-pod', 'ci-working')
        sweep(wedge_after='30')
        self.assertEqual(cluster.patches('deployments'), {})

    def test_no_restart_when_the_wait_is_shorter_than_wedge_after(self):
        waiting('ci-young', 10, priority=5)
        sweep(wedge_after='30')
        self.assertEqual(cluster.patches('deployments'), {})

    def test_wedge_off_never_restarts(self):
        self.wedged_world()
        sweep(wedge_after='off')
        self.assertEqual(cluster.patches('deployments'), {})

    def test_no_second_restart_within_an_hour(self):
        self.wedged_world()
        cluster.controller['spec']['template']['metadata']['annotations'][RESTARTED_AT] = iso(10)
        out = sweep(wedge_after='30')
        self.assertEqual(cluster.patches('deployments'), {})
        self.assertIn('leaving it', out)

    def test_restart_again_after_an_hour(self):
        self.wedged_world()
        cluster.controller['spec']['template']['metadata']['annotations'][RESTARTED_AT] = iso(90)
        sweep(wedge_after='30')
        self.assertEqual(list(cluster.patches('deployments')), [CONTROLLER])

    def test_vm_waits_with_free_vm_slots_restart_the_controller(self):
        workflow('ci-vm-wait', started=100, priority=2, phase='Running', created=90,
                 nodes={'n1': {'phase': 'Pending', 'startedAt': iso(45), 'message': f'Waiting for {CI_NS}/ConfigMap/ci-limits/vm lock'}},
                 holding=[(LOCK, 'ci-vm-wait')])
        pod('ci-other-pod', 'ci-vm-wait')
        sweep(wedge_after='30')
        self.assertEqual(list(cluster.patches('deployments')), [CONTROLLER])

    # Rule 5: a lock the controller holds and no run records (a ghost). The
    # controller's count is read from the "Lock status: free/size" in the
    # message of a run that waits (Argo 3.7 has no lock metric).
    def ghost_world(self, free=0, size=1, lock=LOCK):
        workflow('ci-stuck', created=45, priority=5, phase='Pending',
                 message=f'Waiting for {lock} lock. Lock status: {free}/{size}')
        holder('ci-working', 20)
        pod('ci-working-pod', 'ci-working')

    def test_ghost_lock_in_the_waiting_message_restarts_the_controller(self):
        self.ghost_world(free=0, size=2)
        out = sweep(wedge_after='30')
        self.assertEqual(list(cluster.patches('deployments')), [CONTROLLER])
        self.assertIn('ghost lock ci-limits/repo-ci: the controller holds 2, the runs hold 1', out)

    def test_ghost_lock_read_from_a_waiting_step(self):
        workflow('ci-stuck', created=45, priority=5, phase='Running', started=45,
                 nodes={'n1': {'phase': 'Pending', 'startedAt': iso(45),
                               'message': f'Waiting for {LOCK} lock. Lock status: 0/2'}})
        holder('ci-working', 20)
        pod('ci-working-pod', 'ci-working')
        out = sweep(wedge_after='30')
        self.assertIn('ghost lock ci-limits/repo-ci: the controller holds 2, the runs hold 1', out)

    def test_controller_view_equal_to_the_runs_restarts_nothing(self):
        self.ghost_world(free=1, size=2)
        sweep(wedge_after='30')
        self.assertEqual(cluster.patches('deployments'), {})

    def test_message_from_before_the_limit_changed_is_not_a_ghost(self):
        cluster.limits['repo-ci'] = '1'
        self.ghost_world(free=0, size=2)
        sweep(wedge_after='30')
        self.assertEqual(cluster.patches('deployments'), {})

    def test_ghost_without_waiting_runs_restarts_nothing(self):
        holder('ci-working', 20)
        pod('ci-working-pod', 'ci-working')
        sweep(wedge_after='30')
        self.assertEqual(cluster.patches('deployments'), {})

    def test_ghost_in_a_lock_outside_ci_limits_is_not_judged(self):
        self.ghost_world(free=0, size=5, lock='other/ConfigMap/else/thing')
        sweep(wedge_after='30')
        self.assertEqual(cluster.patches('deployments'), {})

    def test_waiting_message_without_a_lock_status_judges_from_the_runs_alone(self):
        waiting('ci-stuck', 45, priority=5)
        holder('ci-working', 20)
        pod('ci-working-pod', 'ci-working')
        sweep(wedge_after='30')
        self.assertEqual(cluster.patches('deployments'), {})

    def test_ghost_respects_the_restart_cooldown(self):
        self.ghost_world(free=0, size=2)
        cluster.controller['spec']['template']['metadata']['annotations'][RESTARTED_AT] = iso(10)
        out = sweep(wedge_after='30')
        self.assertEqual(cluster.patches('deployments'), {})
        self.assertIn('leaving it', out)

    # Dry run.
    def test_dry_run_reports_and_writes_nothing(self):
        workflow('ci-hung', started=110)
        workflow('ci-ancient', started=190)
        waiting('ci-queued-stopped', 90, shutdown='Stop')
        waiting('ci-fast', 5, priority=10)
        holder('ci-low', 30, priority=0)
        pod('ci-orphan', 'ci-gone', age=40)
        volume('ci-gone-vol', 'ci-gone')
        out = sweep(dry_run=True, wedge_after='30')
        self.assertEqual(cluster.writes, [])
        for what in ['stop argo-ci/ci-hung', 'delete argo-ci/ci-ancient', 'mark argo-ci/ci-queued-stopped', 'stop argo-ci/ci-low',
                     'delete pod argo-ci/ci-orphan', 'delete volume argo-ci/ci-gone-vol']:
            self.assertIn('would ' + what, out)


def reconcile(janitor=None, **env):
    """One loop of the reconciler script (ONCE) as the Deployment gives it,
    with the same janitor script. Returns (exit code, metrics.txt, output)."""
    doc = next(yaml.safe_load_all((ENGINE / 'reconciler.yaml').read_text()))
    container = doc['spec']['template']['spec']['containers'][0]
    settings = {e['name']: fill(e['value']) for e in container['env']}
    settings.update(WEDGE_AFTER='off', INTERVAL='60', PORT='', ONCE='true')
    settings.update(env)
    work = Path(tempfile.mkdtemp(dir=box.root))
    if janitor is None:
        janitor = work / 'janitor.sh'
        janitor.write_text(box.point(fill((ENGINE / 'janitor/janitor.sh').read_text())))
    settings.update(JANITOR=str(janitor), WWW=str(work / 'www'))
    for name, path in [('reconciler.sh', 'reconciler/reconciler.sh'), ('dep-reason.sh', 'watch/dep-reason.sh')]:
        (work / name).write_text(box.point((ENGINE / path).read_text()))
    settings.setdefault('DEP_LIB', str(work / 'dep-reason.sh'))
    # The healer has its own test (tests/argo_ci_heal).
    settings.setdefault('HEAL', '')
    result = subprocess.run(['sh', str(work / 'reconciler.sh')], text=True, capture_output=True, timeout=300,
                            env=box.env(**settings))
    metrics = (work / 'www/metrics.txt').read_text() if (work / 'www/metrics.txt').exists() else ''
    return result.returncode, metrics, result.stdout + result.stderr


class CauseTests(unittest.TestCase):
    """Rule 2b: pods by cause (the cases of 2026-10-28 are the fixtures)."""

    def setUp(self):
        cluster.reset()

    def test_start_error_loop_stops_the_run_with_the_cause_and_quarantines_the_check(self):
        workflow('ci-loop', started=30)
        for i in range(4):
            failed_pod(f'ci-loop-{i}', 'ci-loop', finished=3 + i)
        sweep()
        body = cluster.patches()['ci-loop']
        self.assertEqual(body['spec'], {'shutdown': 'Stop'})
        self.assertRegex(body['metadata']['annotations']['argo-ci/cause'], r'^unit: StartError, not retried \(image registry/cimg/node@sha256:aa\)$')
        self.assertIn('argo-ci/janitor-stopped', body['metadata']['annotations'])
        self.assertEqual(len(cluster.quarantine), 1)
        entry = json.loads(next(iter(cluster.quarantine.values())))
        self.assertEqual((entry['check'], entry['image'], entry['cause']), ('unit', 'registry/cimg/node@sha256:aa', 'start-error'))

    def test_other_waits_and_failures_are_left_to_argos_retry(self):
        workflow('ci-ok', started=5)
        waiting_pod('ci-ok-1', 'ci-ok', reason='ContainerCreating')
        failed_pod('ci-ok-2', 'ci-ok', finished=2, reason='OOMKilled')
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_a_stopped_run_is_not_stopped_again_and_a_known_entry_is_not_rewritten(self):
        workflow('ci-loop', started=30, shutdown='Stop')
        pod('ci-loop-live', 'ci-loop')
        failed_pod('ci-loop-1', 'ci-loop', finished=3)
        quarantined('unit', 'registry/cimg/node@sha256:aa')
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_a_pod_without_a_check_is_stopped_but_not_quarantined(self):
        workflow('ci-loop', started=30)
        failed_pod('ci-loop-1', 'ci-loop', finished=3, check='')
        sweep()
        self.assertIn('ci-loop', cluster.patches())
        self.assertEqual(cluster.quarantine, {})

    def test_later_run_of_a_quarantined_check_and_image_fails_at_once(self):
        key = quarantined('unit', 'registry/cimg/node@sha256:aa', minutes_ago=10)
        workflow('ci-next', started=2)
        waiting_pod('ci-next-1', 'ci-next', reason='ContainerCreating')
        workflow('ci-other', started=2)
        waiting_pod('ci-other-1', 'ci-other', check='lint', image='registry/other:1')
        sweep()
        self.assertEqual(list(cluster.patches()), ['ci-next'])
        why = cluster.patches()['ci-next']['metadata']['annotations']['argo-ci/cause']
        self.assertIn('quarantined: StartError on the image, 10 minutes ago', why)
        self.assertIn('tried again 20 minutes from now', why)
        self.assertEqual(cluster.deleted('pods'), ['ci-next-1'])
        self.assertIn(key, cluster.quarantine)

    def test_entry_older_than_quarantine_for_is_dropped_and_the_check_is_tried_again(self):
        key = quarantined('unit', 'registry/cimg/node@sha256:aa', minutes_ago=31)
        workflow('ci-next', started=2)
        waiting_pod('ci-next-1', 'ci-next', reason='ContainerCreating')
        sweep()
        self.assertEqual(cluster.patches(), {})
        self.assertEqual(cluster.deleted('pods'), [])
        self.assertNotIn(key, cluster.quarantine)

    def test_entry_from_another_engine_release_is_dropped(self):
        key = quarantined('unit', 'registry/cimg/node@sha256:aa', minutes_ago=2, release='old')
        sweep()
        self.assertNotIn(key, cluster.quarantine)

    def test_quarantine_for_is_a_parameter(self):
        quarantined('unit', 'registry/cimg/node@sha256:aa', minutes_ago=10)
        workflow('ci-next', started=2)
        waiting_pod('ci-next-1', 'ci-next', reason='ContainerCreating')
        sweep(quarantine_for='5')
        self.assertEqual(cluster.patches(), {})

    def test_volume_affinity_conflict_deletes_pod_and_volume(self):
        workflow('ci-vol', started=10)
        msg = "0/6 nodes are available: 1 node(s) had volume node affinity conflict, 5 node(s) didn't match pod anti-affinity rules."
        waiting_pod('ci-vol-1', 'ci-vol', age=4, scheduled=msg, claims=['ci-vol-docker-data', 'shared-cache'])
        sweep()
        self.assertEqual(cluster.deleted('pods'), ['ci-vol-1'])
        self.assertEqual(cluster.deleted('persistentvolumeclaims'), ['ci-vol-docker-data'])
        self.assertEqual(cluster.patches(), {})

    def test_the_workspace_volume_is_kept_and_the_run_stopped_with_the_cause(self):
        workflow('ci-vol', started=10)
        waiting_pod('ci-vol-1', 'ci-vol', age=4, scheduled='0/6 nodes are available: 1 node(s) had volume node affinity conflict.', claims=['ci-vol-work'])
        sweep()
        self.assertEqual(cluster.deleted('persistentvolumeclaims'), [])
        self.assertEqual(cluster.patches()['ci-vol']['spec'], {'shutdown': 'Stop'})
        self.assertIn('run the commit again', cluster.patches()['ci-vol']['metadata']['annotations']['argo-ci/cause'])

    def test_a_pod_waiting_for_a_deleted_workspace_volume_is_deleted_and_its_run_stopped(self):
        # 29 Oct: #427's run held a repo-ci slot for 30 minutes, its only pod
        # Pending on a workspace volume that something had deleted.
        workflow('ci-vol', started=10)
        waiting_pod('ci-vol-1', 'ci-vol', age=4, scheduled='persistentvolumeclaim "ci-vol-work" not found', claims=['ci-vol-work'])
        sweep()
        self.assertEqual(cluster.deleted('pods'), ['ci-vol-1'])
        self.assertEqual(cluster.deleted('persistentvolumeclaims'), [])
        self.assertEqual(cluster.patches()['ci-vol']['spec'], {'shutdown': 'Stop'})
        self.assertIn('run the commit again', cluster.patches()['ci-vol']['metadata']['annotations']['argo-ci/cause'])

    def test_a_run_made_since_the_sweep_listed_runs_keeps_its_volume_and_pod(self):
        # 29 Oct: the reconciler deleted the workspace volume of every new run
        # 10 seconds after it was made, because the list it took a moment
        # before did not hold the run.
        workflow('ci-new', started=0, phase='Running')
        cluster.unlisted.add('ci-new')
        volume('ci-new-work', 'ci-new')
        pod('ci-new-1', 'ci-new')
        sweep()
        self.assertEqual(cluster.deleted('persistentvolumeclaims'), [])
        self.assertEqual(cluster.deleted('pods'), [])

    def test_the_volume_and_pod_of_a_run_that_is_gone_are_still_deleted(self):
        volume('ci-old-work', 'ci-old')
        pod('ci-old-1', 'ci-old')
        sweep()
        self.assertEqual(cluster.deleted('persistentvolumeclaims'), ['ci-old-work'])
        self.assertEqual(cluster.deleted('pods'), ['ci-old-1'])

    def test_a_young_pod_waiting_for_its_volume_gets_a_moment(self):
        workflow('ci-vol', started=10)
        waiting_pod('ci-vol-1', 'ci-vol', age=1, scheduled='persistentvolumeclaim "ci-vol-work" not found', claims=['ci-vol-work'])
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_a_container_that_started_after_a_start_error_is_healthy(self):
        workflow('ci-ok', started=10)
        pod('ci-ok-1', 'ci-ok')
        cluster.pods[(CI_NS, 'ci-ok-1')]['status']['containerStatuses'] = [{'name': 'main', 'state': {'running': {}},
            'lastState': {'terminated': {'reason': 'StartError'}}}]
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_a_young_affinity_conflict_gets_a_moment_to_clear(self):
        workflow('ci-vol', started=10)
        waiting_pod('ci-vol-1', 'ci-vol', age=1, scheduled='0/6 nodes are available: 1 node(s) had volume node affinity conflict.', claims=['ci-vol-docker-data'])
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_insufficient_cpu_is_reported_as_cluster_full_with_node_numbers_and_not_deleted(self):
        workflow('ci-full', started=10)
        msg = '0/7 nodes are available: 4 Insufficient cpu, 3 node(s) had untolerated taint {node-role.kubernetes.io/control-plane: }.'
        waiting_pod('ci-full-1', 'ci-full', age=30, scheduled=msg)
        sweep()
        self.assertEqual(cluster.deleted('pods'), [])
        note = cluster.notes()['ci-full']
        self.assertEqual(note, 'cluster full: ' + msg)
        self.assertEqual(cluster.patches(), {})
        # Said once: the same message again writes nothing.
        cluster.writes.clear()
        cluster.workflows[(CI_NS, 'ci-full')]['metadata']['annotations']['argo-ci/pending-reason'] = note
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_the_cluster_full_note_goes_when_the_run_no_longer_waits_for_room(self):
        workflow('ci-full', started=10, annotations={'argo-ci/pending-reason': 'cluster full: 0/7 nodes'})
        pod('ci-full-1', 'ci-full')
        sweep()
        self.assertEqual(cluster.notes(), {'ci-full': None})

    def test_dead_pods_are_deleted_ten_minutes_after_they_failed(self):
        # 28 Oct: 84 StartError pods piled up in argo-ci.
        workflow('ci-loop', started=200, shutdown='Stop', annotations={'argo-ci/cause': 'StartError'})
        pod('ci-loop-live', 'ci-loop')
        for i in range(84):
            failed_pod(f'ci-loop-dead-{i}', 'ci-loop', finished=11 + i)
        failed_pod('ci-loop-fresh', 'ci-loop', finished=9)
        sweep()
        self.assertEqual(len(cluster.deleted('pods')), 84)
        self.assertNotIn('ci-loop-fresh', cluster.deleted('pods'))
        self.assertNotIn('ci-loop-live', cluster.deleted('pods'))

    def test_a_start_error_with_no_finish_time_is_not_buried_at_once(self):
        # The kubelet records 1970-01-01 as the finish of a container that never started.
        workflow('ci-x', started=20)
        failed_pod('ci-x-1', 'ci-x', finished=2)
        cluster.pods[(CI_NS, 'ci-x-1')]['status']['containerStatuses'][0]['state']['terminated']['finishedAt'] = '1970-01-01T00:00:00Z'
        sweep()
        self.assertEqual(cluster.deleted('pods'), [])

    def test_waiting_for_room_and_a_volume_conflict_is_cluster_full_not_deleted(self):
        workflow('ci-vol', started=10)
        waiting_pod('ci-vol-1', 'ci-vol', age=9, scheduled='0/6 nodes are available: 1 Insufficient cpu, 3 node(s) had volume node affinity conflict.', claims=['ci-vol-work'])
        sweep()
        self.assertEqual(cluster.deleted('pods'), [])
        self.assertEqual(cluster.deleted('persistentvolumeclaims'), [])

    def test_dead_pod_after_is_a_parameter(self):
        workflow('ci-x', started=20)
        failed_pod('ci-x-1', 'ci-x', finished=6, reason='Error', check='')
        sweep(dead_pod_after='5')
        self.assertEqual(cluster.deleted('pods'), ['ci-x-1'])

    def test_a_failed_pod_that_ran_keeps_its_logs_but_one_that_never_started_does_not(self):
        workflow('ci-x', started=60)
        failed_pod('ci-x-ran', 'ci-x', finished=30, reason='Error', keep=True)
        failed_pod('ci-x-never', 'ci-x', finished=30, reason='StartError', keep=True)
        sweep()
        self.assertEqual(cluster.deleted('pods'), ['ci-x-never'])

    def test_failed_pods_of_a_skipped_run_are_left_alone(self):
        workflow('ci-hand', started=60, annotations={'argo-ci/janitor': 'skip'})
        failed_pod('ci-hand-1', 'ci-hand', finished=30)
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_dry_run_reports_and_writes_nothing(self):
        workflow('ci-loop', started=30)
        failed_pod('ci-loop-1', 'ci-loop', finished=30)
        out = sweep(dry_run=True)
        self.assertEqual(cluster.writes, [])
        self.assertIn('would stop', out)
        self.assertIn('would quarantine', out)

    def test_unreadable_quarantine_turns_it_off_but_not_the_rest(self):
        cluster.quarantine = None
        workflow('ci-loop', started=30)
        failed_pod('ci-loop-1', 'ci-loop', finished=3)
        out = sweep()
        self.assertIn('ci-loop', cluster.patches())
        self.assertIn('argo-ci/cause', json.dumps(cluster.patches()['ci-loop']))
        self.assertIn("can't read ci-quarantine; skipping", out)


POLLER = {'workflows.argoproj.io/cron-workflow': 'github-poller'}
STALLED = 'argo-ci/stalled-since'


def poll(name, started=5, deadline=1000, **kw):
    """A github-poller run as its CronWorkflow makes it."""
    workflow(name, started=started, template='', labels={**POLLER, **kw.pop('labels', {})}, **kw)
    cluster.workflows[(kw.get('ns', CI_NS), name)]['spec']['activeDeadlineSeconds'] = deadline


def ended_pod(name, run, finished, phase='Succeeded', ns=CI_NS):
    """A pod whose main container ended this many minutes ago."""
    pod(name, run, phase=phase, age=finished + 1, ns=ns)
    cluster.pods[(ns, name)]['status']['containerStatuses'] = [
        {'name': 'main', 'state': {'terminated': {'reason': 'Completed', 'finishedAt': iso(finished)}}}]


class LostRunTests(unittest.TestCase):
    """Rule 2d: a run of a CronWorkflow the workflow controller lost (24 Nov
    2026, github-poller-1795489440: its write of Succeeded failed on a reset
    connection, the run stayed Running, and Forbid held every later poll)."""

    def setUp(self):
        cluster.reset()

    def test_lost_poll_is_marked_so_the_controller_looks_again(self):
        poll('github-poller-lost', started=6)
        ended_pod('github-poller-lost-find', 'github-poller-lost', finished=5)
        ended_pod('github-poller-lost-start-1', 'github-poller-lost', finished=4)
        sweep()
        self.assertEqual(cluster.deleted('workflows'), [])
        body = cluster.patches()['github-poller-lost']
        self.assertEqual(set(body), {'metadata'})
        self.assertEqual(set(body['metadata']['annotations']), {STALLED})

    def test_lost_poll_still_lost_after_the_mark_is_deleted(self):
        poll('github-poller-lost', started=9, annotations={STALLED: epoch(3)})
        ended_pod('github-poller-lost-start-1', 'github-poller-lost', finished=6)
        out = sweep()
        self.assertEqual(cluster.deleted('workflows'), ['github-poller-lost'])
        self.assertIn('delete argo-ci/github-poller-lost: Running, but its last pod ended 6 minutes ago', out)

    def test_lost_poll_is_given_stall_delete_after_minutes_from_the_mark(self):
        poll('github-poller-lost', started=8, annotations={STALLED: epoch(1)})
        ended_pod('github-poller-lost-start-1', 'github-poller-lost', finished=5)
        sweep()
        self.assertEqual(cluster.writes, [])
        sweep(stall_delete_after='1')
        self.assertEqual(cluster.deleted('workflows'), ['github-poller-lost'])

    def test_healthy_poll_is_never_touched(self):
        # A step still running, a pod waiting to start, and the gap between
        # one step's end and the next step's pods.
        poll('github-poller-finding', started=3)
        pod('github-poller-finding-find', 'github-poller-finding', phase='Running', age=3)
        poll('github-poller-starting', started=4)
        ended_pod('github-poller-starting-find', 'github-poller-starting', finished=3)
        pod('github-poller-starting-start-1', 'github-poller-starting', phase='Pending', age=3)
        poll('github-poller-between', started=3)
        ended_pod('github-poller-between-find', 'github-poller-between', finished=2)
        poll('github-poller-new', started=0)
        sweep()
        self.assertEqual(cluster.writes, [])

    def test_poll_waiting_for_kubernetes_to_take_its_pod_is_left_alone(self):
        # Quota full or a webhook refusing the pod: Argo leaves the step
        # Pending with no pod and tries again. That poll is waiting, not lost.
        for name, why in (('quota', 'pods "github-poller-quota-start-1" is forbidden: exceeded quota: argo-ci, '
                                    'requested: pods=1, used: pods=26, limited: pods=26'),
                          ('webhook', 'Internal error occurred: failed calling webhook "validate.kyverno.svc-fail"')):
            run = f'github-poller-{name}'
            poll(run, started=8, annotations={STALLED: epoch(4)} if name == 'webhook' else None,
                 nodes={f'{run}-1': {'phase': 'Pending', 'message': why}})
            ended_pod(f'{run}-find', run, finished=6)
        sweep()
        self.assertEqual(cluster.deleted('workflows'), [])
        # The waiting poll's old mark comes off.
        self.assertEqual(cluster.patches(), {'github-poller-webhook': {'metadata': {'annotations': {STALLED: None}}}})

    def test_terminating_pod_counts_as_live(self):
        poll('github-poller-ending', started=8, annotations={STALLED: epoch(3)})
        ended_pod('github-poller-ending-find', 'github-poller-ending', finished=6)
        cluster.pods[(CI_NS, 'github-poller-ending-find')]['metadata']['deletionTimestamp'] = iso(1)
        poll('github-poller-overdue', started=21, deadline=1000)
        pod('github-poller-overdue-start-1', 'github-poller-overdue', phase='Running', age=1)
        sweep()
        self.assertEqual(cluster.deleted('workflows'), [])
        self.assertEqual(list(cluster.patches()), ['github-poller-ending'])

    def test_a_mark_that_is_not_a_number_is_replaced(self):
        poll('github-poller-lost', started=8, annotations={STALLED: 'yesterday'})
        ended_pod('github-poller-lost-find', 'github-poller-lost', finished=6)
        sweep()
        self.assertEqual(cluster.deleted('workflows'), [])
        self.assertRegex(cluster.patches()['github-poller-lost']['metadata']['annotations'][STALLED], r'^\d+$')

    def test_mark_on_a_run_that_is_moving_again_is_removed(self):
        poll('github-poller-back', started=8, annotations={STALLED: epoch(4)})
        ended_pod('github-poller-back-find', 'github-poller-back', finished=6)
        pod('github-poller-back-start-1', 'github-poller-back', phase='Running', age=1)
        sweep()
        self.assertEqual(cluster.deleted('workflows'), [])
        self.assertEqual(cluster.patches(), {'github-poller-back': {'metadata': {'annotations': {STALLED: None}}}})

    def test_run_past_its_deadline_is_lost_even_with_no_pod(self):
        poll('github-poller-overdue', started=21, deadline=1000)
        poll('github-poller-due', started=18, deadline=1000)
        sweep()
        self.assertEqual(list(cluster.patches()), ['github-poller-overdue'])
        self.assertEqual(set(cluster.patches()['github-poller-overdue']['metadata']['annotations']), {STALLED})

    def test_only_the_stall_crons_runs(self):
        # A repo-ci run and another CronWorkflow's run, left like the lost poll.
        workflow('ci-repo', started=8)
        ended_pod('ci-repo-pod', 'ci-repo', finished=6)
        workflow('ci-janitor-1', started=8, template='', labels={'workflows.argoproj.io/cron-workflow': 'ci-janitor'})
        ended_pod('ci-janitor-1-pod', 'ci-janitor-1', finished=6)
        sweep()
        self.assertEqual(cluster.writes, [])
        cluster.reset()
        poll('github-poller-lost', started=8)
        ended_pod('github-poller-lost-find', 'github-poller-lost', finished=6)
        sweep(stall_crons='')
        self.assertEqual(cluster.writes, [])

    def test_stopped_skipped_queued_and_finished_runs_are_left_alone(self):
        # A stopped one is rule 1b's; Pending is still queued; a finished one
        # is its ttlStrategy's.
        poll('github-poller-stopped', started=8, shutdown='Stop')
        ended_pod('github-poller-stopped-find', 'github-poller-stopped', finished=6)
        poll('github-poller-skip', started=8, annotations={'argo-ci/janitor': 'skip'})
        ended_pod('github-poller-skip-find', 'github-poller-skip', finished=6)
        poll('github-poller-queued', started=8, phase='Pending')
        ended_pod('github-poller-queued-find', 'github-poller-queued', finished=6)
        poll('github-poller-done', started=8, done=True, annotations={STALLED: epoch(5)})
        ended_pod('github-poller-done-find', 'github-poller-done', finished=6)
        sweep()
        self.assertEqual(cluster.deleted('workflows'), [])
        self.assertNotIn(STALLED, json.dumps(cluster.patches()))

    def test_dry_run_only_reports(self):
        poll('github-poller-lost', started=8)
        ended_pod('github-poller-lost-find', 'github-poller-lost', finished=6)
        out = sweep(dry_run=True)
        self.assertEqual(cluster.writes, [])
        self.assertIn('would mark argo-ci/github-poller-lost, so the controller looks at it again', out)

    def test_the_reconciler_clears_a_lost_poll(self):
        poll('github-poller-lost', started=9, annotations={STALLED: epoch(3)})
        ended_pod('github-poller-lost-start-1', 'github-poller-lost', finished=6)
        code, _, out = reconcile()
        self.assertEqual(code, 0, out)
        self.assertEqual(cluster.deleted('workflows'), ['github-poller-lost'])


class ReconcilerTests(unittest.TestCase):
    def setUp(self):
        cluster.reset()

    def test_deployment_has_the_cronworkflows_settings(self):
        cron = yaml.safe_load((ENGINE / 'janitor.yaml').read_text())['spec']['workflowSpec']['arguments']['parameters']
        want = {p['name'].upper().replace('-', '_'): p['value'] for p in cron
                if p['name'] not in ('namespaces', 'dry-run', 'wedge-after', 'tier-normal')}
        deployment = next(yaml.safe_load_all((ENGINE / 'reconciler.yaml').read_text()))
        have = {e['name']: e['value'] for e in deployment['spec']['template']['spec']['containers'][0]['env'] if 'value' in e}
        for name, value in want.items():
            self.assertEqual(have.get(name), value, name)

    def test_stopped_run_with_no_live_pod_is_terminated_then_deleted(self):
        workflow('ci-orphan-young', started=60, shutdown='Stop', annotations={'argo-ci/orphan-since': epoch(6)})
        workflow('ci-orphan-old', started=60, shutdown='Terminate', annotations={'argo-ci/orphan-since': epoch(16)})
        workflow('ci-stopping', started=60, shutdown='Stop', annotations={'argo-ci/orphan-since': epoch(40)})
        pod('ci-stopping-pod', 'ci-stopping', phase='Running')
        code, _, out = reconcile()
        self.assertEqual(code, 0, out)
        # The run with a live pod is only unmarked, never terminated or deleted.
        self.assertEqual(cluster.patches()['ci-orphan-young'], {'spec': {'shutdown': 'Terminate'}})
        self.assertNotIn('spec', cluster.patches().get('ci-stopping', {}))
        self.assertEqual(cluster.deleted('workflows'), ['ci-orphan-old'])

    def test_good_sweep_exports_when_it_finished(self):
        before = int(epoch(0))
        code, metrics, out = reconcile()
        self.assertEqual(code, 0, out)
        stamp = re.search(r'^argo_ci_reconciler_last_successful_sweep_timestamp_seconds (\d+)$', metrics, re.M)
        self.assertTrue(stamp, metrics)
        self.assertTrue(before <= int(stamp[1]) <= before + 60)
        self.assertIn('argo_ci_reconciler_sweeps_total{result="ok"} 1', metrics)
        self.assertIn('argo_ci_reconciler_sweeps_total{result="failed"} 0', metrics)

    def test_a_good_sweep_is_published_before_the_healer_pass(self):
        # A slow healer pass must not hold back the sweep's timestamp and
        # fire ArgoCIReconcilerStale (Claude review of #1109).
        work = Path(tempfile.mkdtemp(dir=box.root))
        heal = work / 'heal.sh'
        heal.write_text(f'#!/bin/sh\ncp "$WWW/metrics.txt" {work}/seen.txt\n')
        code, metrics, out = reconcile(HEAL=str(heal))
        self.assertEqual(code, 0, out)
        seen = (work / 'seen.txt').read_text()
        self.assertRegex(seen, r'(?m)^argo_ci_reconciler_last_successful_sweep_timestamp_seconds \d+$')
        self.assertIn('argo_ci_reconciler_sweeps_total{result="ok"} 1', seen)

    def test_failed_sweep_exports_no_timestamp(self):
        broken = Path(tempfile.mkdtemp(dir=box.root)) / 'janitor.sh'
        broken.write_text('echo boom >&2\nexit 1\n')
        code, metrics, out = reconcile(janitor=broken)
        self.assertEqual(code, 0, out)
        self.assertNotRegex(metrics, r'(?m)^argo_ci_reconciler_last_successful_sweep_timestamp_seconds ')
        self.assertIn('argo_ci_reconciler_sweeps_total{result="failed"} 1', metrics)
        self.assertIn('sweep failed', out)

    def test_a_sweep_that_skipped_a_rule_is_not_a_good_one(self):
        degraded = Path(tempfile.mkdtemp(dir=box.root)) / 'janitor.sh'
        degraded.write_text('echo "argo-ci: can\'t list pods; skipping rule 1b" >&2\nexit 0\n')
        code, metrics, out = reconcile(janitor=degraded)
        self.assertEqual(code, 0, out)
        self.assertNotRegex(metrics, r'(?m)^argo_ci_reconciler_last_successful_sweep_timestamp_seconds ')
        self.assertIn('argo_ci_reconciler_sweeps_total{result="failed"} 1', metrics)

    def test_a_sweep_that_cannot_read_the_cluster_is_not_a_good_one(self):
        code, metrics, out = reconcile(API='https://127.0.0.1:1')
        self.assertEqual(code, 0, out)
        self.assertNotRegex(metrics, r'(?m)^argo_ci_reconciler_last_successful_sweep_timestamp_seconds ')
        self.assertIn('argo_ci_reconciler_sweeps_total{result="failed"} 1', metrics)

    def test_a_sweep_past_its_limit_is_a_failed_one(self):
        slow = Path(tempfile.mkdtemp(dir=box.root)) / 'janitor.sh'
        slow.write_text('exec /bin/sleep 30\n')
        code, metrics, _ = reconcile(janitor=slow, SWEEP_LIMIT='1', PATH='/usr/bin:/bin')
        self.assertEqual(code, 0)
        self.assertIn('argo_ci_reconciler_sweeps_total{result="failed"} 1', metrics)


class RecordTests(unittest.TestCase):
    """A run the janitor deletes has no exit handler, so its open Entries close as Stopped here (ADR 0018)."""
    HEAD = 'd' * 40

    def setUp(self):
        cluster.reset()
        record.reset()
        RECORD.update(send='1', url=f'http://127.0.0.1:{RECORD_PORT}')
        box.path('/tmp/record-failures').unlink(missing_ok=True)
        self.addCleanup(RECORD.update, send='0', url='')

    def entries(self, run='ci-ancient'):
        entry = lambda check, state, r, attempt: {'check': check, 'state': state, 'run': r, 'attempts': [{'attempt': attempt}]}
        record.heads['octo-org/octo-repo', 7, self.HEAD] = [
            entry('lint', 'Running', run, 5), entry('unit', 'Queued', run, 5), entry('docs', 'Passed', run, 5),
            entry('other', 'Running', 'ci-another-run', 5)]

    def stopped(self):
        return {e['check']: e for e in record.events if e['type'] == 'stopped'}

    def test_a_hung_run_deleted_after_its_time_closes_its_open_entries_as_stopped_hung(self):
        workflow('ci-ancient', started=490, repo='octo-org/octo-repo', ref='pull/7', sha=self.HEAD)
        self.entries()
        sweep()
        self.assertEqual(cluster.deleted('workflows'), ['ci-ancient'])
        got = self.stopped()
        self.assertEqual(sorted(got), ['lint', 'unit'])
        e = got['lint']
        self.assertEqual((e['repo'], e['pr'], e['head'], e['run'], e['attempt'], e['reason_code']),
                         ('octo-org/octo-repo', 7, self.HEAD, 'ci-ancient', 5, 'hung'))
        self.assertEqual(e['key'], 'ci-ancient/lint/5/stopped')

    def test_a_vm_run_closes_the_entries_of_its_checks_that_carry_its_parents_run_name(self):
        workflow('ci-ancient-vm', started=490, repo='octo-org/octo-repo', ref='pull/7', sha=self.HEAD,
                 labels={'argo-ci/parent': 'ci-ancient'},
                 extra={'checks': '[{"name": "lint"}]', 'sandbox': '[{"name": "unit"}]'})
        self.entries()
        sweep()
        self.assertEqual(cluster.deleted('workflows'), ['ci-ancient-vm'])
        got = self.stopped()
        self.assertEqual(sorted(got), ['lint', 'unit'])
        self.assertEqual({e['run'] for e in got.values()}, {'ci-ancient'})

    def test_the_cause_comes_from_the_run(self):
        for labels, annotations, code in [
                ({'argo-ci/stopped': 'true'}, {}, 'newer_commit'),
                ({}, {'argo-ci/preempted': '1'}, 'preempted'),
                ({}, {'argo-ci/cause': 'quarantined: lint: image pull failed'}, 'quarantined'),
                ({}, {'argo-ci/cause': 'workspace volume gone'}, 'pod_fault')]:
            with self.subTest(code=code):
                cluster.reset()
                record.reset()
                workflow('ci-ancient', started=490, repo='octo-org/octo-repo', ref='pull/7', sha=self.HEAD,
                         labels=labels, annotations=annotations)
                self.entries()
                sweep()
                self.assertEqual({e['reason_code'] for e in self.stopped().values()}, {code})

    def test_a_stopped_run_with_no_live_pod_that_is_deleted_closes_its_entries(self):
        workflow('ci-orphan', started=60, shutdown='Stop', annotations={'argo-ci/orphan-since': epoch(16)},
                 repo='octo-org/octo-repo', ref='pull/7', sha=self.HEAD)
        self.entries('ci-orphan')
        sweep()
        self.assertEqual(cluster.deleted('workflows'), ['ci-orphan'])
        self.assertEqual(sorted(self.stopped()), ['lint', 'unit'])

    def test_a_run_of_a_branch_commit_or_a_hand_run_records_nothing(self):
        workflow('ci-ancient', started=490, repo='octo-org/octo-repo', ref='main', sha=self.HEAD)
        workflow('ci-hand', started=490)
        sweep()
        self.assertEqual((cluster.deleted('workflows'), record.events), (['ci-ancient', 'ci-hand'], []))

    def test_off_by_default_nothing_is_sent_and_the_sweep_is_unchanged(self):
        RECORD.update(send='0', url='')
        workflow('ci-ancient', started=490, repo='octo-org/octo-repo', ref='pull/7', sha=self.HEAD)
        self.entries()
        sweep()
        self.assertEqual((cluster.deleted('workflows'), record.events), (['ci-ancient'], []))

    def test_dry_run_sends_nothing(self):
        workflow('ci-ancient', started=490, repo='octo-org/octo-repo', ref='pull/7', sha=self.HEAD)
        self.entries()
        sweep(dry_run=True)
        self.assertEqual(record.events, [])

    def test_a_service_that_is_down_never_stops_the_sweep_and_is_counted(self):
        RECORD.update(send='1', url='http://127.0.0.1:1')
        workflow('ci-ancient', started=490, repo='octo-org/octo-repo', ref='pull/7', sha=self.HEAD)
        workflow('ci-fine', started=100)
        sweep()
        self.assertEqual(cluster.deleted('workflows'), ['ci-ancient'])
        self.assertEqual(box.path('/tmp/record-failures').read_text().strip(), '1')

    def test_the_failure_count_is_an_output_and_a_metric_of_the_sweep(self):
        spec = yaml.safe_load((ENGINE / 'janitor.yaml').read_text())['spec']['workflowSpec']
        template = spec['templates'][0]
        self.assertEqual(template['outputs']['parameters'][0]['valueFrom'], {'path': '/tmp/record-failures', 'default': '0'})
        [m] = template['metrics']['prometheus']
        self.assertEqual((m['name'], m['counter']['value']), ('ci_record_send_failures_total', '{{outputs.parameters.record-failures}}'))
        self.assertIn('ci-scripts', {v['name'] for v in spec['volumes']})


if __name__ == '__main__':
    unittest.main(verbosity=2)
