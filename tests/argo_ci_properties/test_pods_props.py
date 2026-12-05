"""Properties of what ci-janitor does about pods and the runs they belong to
(engine/janitor/janitor.sh, also run every minute by ci-reconciler), and of
how the Pull Lane router counts a route pod that ended.

The janitor runs against test_janitor_props.py's harness: the fake
Kubernetes of tests/argo_ci_poller/test_janitor.py on a high localhost port.
This module gives it its own temp folder and port, so it can run before or
after test_janitor_props.py in one process.

Each property names the bug it would have caught (tests/bugs.tsv); the ledger runs
it on the code from just before that bug's fix and expects it to fail."""
import json
import re
import socket
import tempfile
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from hypothesis import assume, example, given, settings, strategies as st

import props
import test_janitor_props as JP

J = JP.J
cluster = JP.cluster
_saved = None
PROM_PORT = None
# What the fake Prometheus answers every query with: (HTTP status, body).
PROM = {'answer': (200, '{"status":"success","data":{"resultType":"vector","result":[]}}')}


def prometheus():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            code, body = PROM['answer']
            data = body.encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    return Handler


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def setUpModule():
    # test_janitor_props's own folder may already be set up or removed by
    # its tests in this process: this module's sweeps get a folder of their
    # own, and the harness's paths are put back afterwards.
    global _saved, PROM_PORT
    _saved = (JP.TMP, JP.SA, JP.SCRIPTS, JP.PORT)
    JP.TMP = Path(tempfile.mkdtemp(prefix='pods-props-'))
    JP.SA, JP.SCRIPTS = JP.TMP / 'sa', JP.TMP / 'ci-scripts'
    JP.setUpModule()
    PROM_PORT = free_port()
    JP.fakes.serve(prometheus(), PROM_PORT)


def tearDownModule():
    JP.tearDownModule()
    JP.TMP, JP.SA, JP.SCRIPTS, JP.PORT = _saved


@contextmanager
def prometheus_at(url):
    """JP.sweep runs the janitor with PROMETHEUS_URL empty; inside this, the
    shell it runs is started with PROMETHEUS_URL=url instead."""
    real = props.shells
    props.shells = lambda: [['env', f'PROMETHEUS_URL={url}', *real()[0]]]
    try:
        yield
    finally:
        props.shells = real


def sweep(**parameters):
    """One sweep, or none at all where the tree has no janitor (before #129
    nothing cleared a run: no write ever reached the cluster)."""
    try:
        props.engine('janitor.yaml')
    except FileNotFoundError:
        return ''
    return JP.sweep(**parameters)


def parameter(name, default=None):
    """A janitor parameter's value; DEFAULT (the value its rule was written
    with) where the tree's janitor has no such parameter yet."""
    spec = JP.janitor()[0]
    found = [int(p['value']) for p in spec['arguments']['parameters'] if p['name'] == name]
    if not found and default is None:
        raise KeyError(name)
    return found[0] if found else default


def limits():
    """stop-after and delete-after; before there was a janitor, the first
    one's (300, 480), the limits the rule was written with."""
    try:
        props.engine('janitor.yaml')
    except FileNotFoundError:
        return 300, 480
    return parameter('stop-after'), parameter('delete-after')


def stops():
    """{run: patch body} of every Workflow patch that tells a run to stop."""
    return {p.split('/')[-1]: b for m, p, b in cluster.writes
            if m == 'PATCH' and '/workflows/' in p and ((b or {}).get('spec') or {}).get('shutdown') == 'Stop'}


class PodsProperties(unittest.TestCase):
    def setUp(self):
        cluster.reset()


class HungRunProperties(PodsProperties):

    @settings(max_examples=12)
    @given(age=st.integers(0, 2000), pod=st.booleans(), priority=st.sampled_from([0, 1, 9, 10]),
           ns=st.sampled_from([J.CI_NS, J.WF_NS]))
    def test_a_run_is_stopped_past_stop_after_and_deleted_past_delete_after_and_never_touched_before(
            self, age, pod, priority, ns):
        cluster.reset()  # once per example, not per test method
        # #129 (ecb5495b): nothing cleared a CI run that died or hung: it
        # held its run slot, VM, quota and Argo's lock until someone deleted
        # it by hand. (Ages from start, and the creation a minute before, so
        # every version's age reads the same.)
        stop_after, delete_after = limits()
        assume(all(abs(age - t) > 2 for t in (stop_after, delete_after)))
        J.workflow('ci-hung', ns=ns, started=age, priority=priority)
        if pod:
            J.pod('ci-hung-pod', 'ci-hung', ns=ns, age=age)
        sweep()
        touched = [(m, b) for m, p, b in cluster.writes if p.endswith('/workflows/ci-hung')]
        if age > delete_after:
            self.assertIn(('DELETE', None), [(m, None) for m, _ in touched],
                          f'running {age} minutes (delete-after {delete_after}), not deleted: {touched}')
        elif age > stop_after:
            self.assertEqual([m for m, _ in touched], ['PATCH'], f'running {age} minutes: {touched}')
            self.assertEqual(touched[0][1]['spec'], {'shutdown': 'Stop'})
        else:
            self.assertEqual(touched, [], f'running {age} minutes (stop-after {stop_after})')


START_ERRORS = ['StartError', 'CreateContainerConfigError', 'ErrImagePull', 'ImagePullBackOff', 'InvalidImageName']


@st.composite
def unstartable_pods(draw):
    """A pod of the run that can never start: one of the five reasons, in a
    main or init container, waiting (Pending) or ended (Failed)."""
    reason = draw(st.sampled_from(START_ERRORS))
    slot = draw(st.sampled_from(['containerStatuses', 'initContainerStatuses']))
    ended = draw(st.booleans())
    age = draw(st.integers(1, 15))
    state = ({'terminated': {'reason': reason, 'finishedAt': J.iso(age - 1)}} if ended
             else {'waiting': {'reason': reason}})
    return {'phase': 'Failed' if ended else 'Pending', 'slot': slot, 'state': state, 'reason': reason, 'age': age}


class StartErrorProperties(PodsProperties):

    # Each reason alone, in one waiting pod, so a reason the janitor stopped
    # recognising can never hide behind another drawn with it. On the old
    # code several fail: report one, as an assertion, not a group of them.
    @settings(max_examples=15, report_multiple_bugs=False)
    @example(bad=[{'phase': 'Pending', 'slot': 'containerStatuses', 'state': {'waiting': {'reason': 'StartError'}},
                     'reason': 'StartError', 'age': 5}], check='unit', image='registry/cimg/node@sha256:aa', started=5)
    @example(bad=[{'phase': 'Pending', 'slot': 'containerStatuses', 'state': {'waiting': {'reason': 'CreateContainerConfigError'}},
                     'reason': 'CreateContainerConfigError', 'age': 5}], check='unit', image='registry/cimg/node@sha256:aa', started=5)
    @example(bad=[{'phase': 'Pending', 'slot': 'containerStatuses', 'state': {'waiting': {'reason': 'ErrImagePull'}},
                     'reason': 'ErrImagePull', 'age': 5}], check='unit', image='registry/cimg/node@sha256:aa', started=5)
    @example(bad=[{'phase': 'Pending', 'slot': 'containerStatuses', 'state': {'waiting': {'reason': 'ImagePullBackOff'}},
                     'reason': 'ImagePullBackOff', 'age': 5}], check='unit', image='registry/cimg/node@sha256:aa', started=5)
    @example(bad=[{'phase': 'Pending', 'slot': 'containerStatuses', 'state': {'waiting': {'reason': 'InvalidImageName'}},
                     'reason': 'InvalidImageName', 'age': 5}], check='unit', image='registry/cimg/node@sha256:aa', started=5)
    @given(bad=st.lists(unstartable_pods(), min_size=1, max_size=3),
           check=st.text('abcdefghijklmnopqrstuvwxyz-', min_size=1, max_size=10),
           image=st.sampled_from(['registry/cimg/node@sha256:aa', 'registry.example.internal/ci/base:1', 'nope::bad']),
           started=st.integers(2, 60))
    def test_a_run_whose_pod_can_never_start_is_stopped_with_the_cause(self, bad, check, image, started):
        cluster.reset()  # once per example, not per test method
        # #419 (f2e07b42): a Check whose pod could not start (StartError,
        # ErrImagePull ...) was retried for ever: 84 StartError pods piled up
        # on 2026-10-28 and the run held its slot until stop-after.
        J.workflow('ci-loop', started=started)
        for i, b in enumerate(bad):
            J.pod(f'ci-loop-{i}', 'ci-loop', phase=b['phase'], age=b['age'])
            p = cluster.pods[(J.CI_NS, f'ci-loop-{i}')]
            p['metadata']['annotations'] = {'argo-ci/check': check}
            p['spec'] = {'containers': [{'name': 'main', 'image': image}]}
            p['status'][b['slot']] = [{'name': 'main' if b['slot'] == 'containerStatuses' else 'init',
                                       'state': b['state']}]
        sweep()
        body = stops().get('ci-loop')
        self.assertIsNotNone(body, f'never stopped; writes {cluster.writes}')
        cause = body['metadata']['annotations'].get('argo-ci/cause', '')
        self.assertTrue(any(b['reason'] in cause for b in bad), f'cause {cause!r} names no reason of {bad}')


@st.composite
def lower_runs(draw):
    """Runs below CI Main that could make room: (priority, started, kind),
    unique start times. kind: normal (a running pod), idle (no pod), skip
    (argo-ci/janitor=skip) or cron (a CronWorkflow's run)."""
    n = draw(st.integers(1, 5))
    starts = draw(st.lists(st.integers(1, 90), min_size=n, max_size=n, unique=True))
    out = [(draw(st.integers(0, 8)), s, draw(st.sampled_from(['normal', 'normal', 'idle', 'skip', 'cron'])))
           for s in starts]
    return out


class PodRoomProperties(PodsProperties):

    @settings(max_examples=15)
    @given(others=lower_runs(), urgent=st.sampled_from([10, 11]), waited=st.integers(0, 15))
    # The only run below is a CronWorkflow's: nothing is stopped.
    @example(others=[(0, 1, 'cron')], urgent=10, waited=15)
    def test_an_urgent_pod_waiting_for_cpu_stops_exactly_the_lowest_latest_started_run(self, others, urgent, waited):
        cluster.reset()  # once per example, not per test method
        # #408 (ec1b59a7): an Urgent run's pod waited for CPU behind a Normal
        # run ("preemption: no victims"); nothing stopped a lower run for it.
        # Latest started: the fewest minutes ago.
        wait = parameter('preempt-pending', default=3)
        assume(waited != wait)
        J.workflow('ci-fast', started=waited + 1, priority=urgent)
        J.pod('ci-fast-pod', 'ci-fast', phase='Pending', age=waited, nocpu=True)
        for i, (priority, started, kind) in enumerate(others):
            name = f'ci-low-{i}'
            J.workflow(name, started=started, priority=priority,
                       annotations={'argo-ci/janitor': 'skip'} if kind == 'skip' else None,
                       labels={'workflows.argoproj.io/cron-workflow': 'ci-rerun'} if kind == 'cron' else None)
            if kind != 'idle':
                J.pod(name + '-pod', name)
        sweep()
        stopped = sorted(stops())
        if waited < wait:
            self.assertEqual(stopped, [], f'pod waited {waited} of {wait} minutes')
            return
        normal = [(p, s, f'ci-low-{i}') for i, (p, s, k) in enumerate(others) if k == 'normal']
        # With no normal run below (only cron, skip or idle ones), nothing is
        # stopped: a CronWorkflow's run is never the one that makes room.
        self.assertEqual(stopped, [min(normal)[2]] if normal else [], f'runs {others}')


class PrometheusProperties(PodsProperties):

    @settings(max_examples=15)
    @given(answer=st.one_of(
        st.tuples(st.just('refused'), st.just(0), st.just('')),
        st.tuples(st.just('http'), st.sampled_from([400, 404, 429, 500, 502, 503]),
                  st.text(st.characters(min_codepoint=32, max_codepoint=126), max_size=60)),
        st.tuples(st.just('body'), st.just(200), st.one_of(
            st.sampled_from(['', '<html>502 Bad Gateway</html>', 'null', '[]',
                             '{"status":"error","errorType":"bad_data","error":"parse error"}']),
            st.text(st.characters(min_codepoint=32, max_codepoint=126), max_size=40))),
        st.tuples(st.just('good'), st.just(200), st.dictionaries(
            st.text('abcdefghijklmnopqrstuvwxyz/-', min_size=1, max_size=12), st.integers(1, 5000), max_size=3))))
    def test_an_unreadable_prometheus_is_named_with_why_and_a_readable_one_is_not_blamed(self, answer):
        cluster.reset()  # once per example, not per test method
        # #433 (c1c11d17): the janitor said "can't read the vm check history"
        # and nothing else: not where it asked, nor what came back (refused,
        # an HTTP error, a body that was no query answer, which it even read
        # as an empty history and said nothing).
        kind, code, body = answer
        if kind == 'body':
            try:
                assume(json.loads(body).get('status') != 'success')
            except (ValueError, AttributeError):
                pass
        if kind == 'good':
            body = json.dumps({'status': 'success', 'data': {'resultType': 'vector', 'result': [
                {'metric': {'repo': r}, 'value': [0, str(s)]} for r, s in body.items()]}})
        PROM['answer'] = (code, body)
        url = 'http://127.0.0.1:1' if kind == 'refused' else f'http://127.0.0.1:{PROM_PORT}'
        with prometheus_at(url):
            out = sweep()
        said = [l for l in out.splitlines() if f'prometheus {url}' in l]
        if kind == 'good':
            self.assertNotIn("can't read the vm check history", out)
            self.assertEqual(said, [])
            return
        self.assertIn("can't read the vm check history", out)
        self.assertTrue(said, f'{answer}: the log never names {url}:\n{out[-1500:]}')
        why = {'refused': 'connection refused', 'http': f'HTTP {code}', 'body': 'not a successful query answer'}[kind]
        self.assertTrue(any(why in l for l in said), f'{answer}: {said}')


# The Pull Lane router's route counter: ci_pull_routes_total, one result per
# offer, picked by Argo `when` expressions on the route template.
ROUTER = 'components/pull-lane/router.yaml'
PLACEHOLDER = re.compile(r'\{\{\s*([^{}]*?)\s*\}\}')
STOPPED = "=workflow.labels['argo-ci/stopped'] ?? ''"


def route_counters():
    for d in props.docs(props.engine(ROUTER)):
        spec = (d.get('spec') or {})
        for t in spec.get('templates', []):
            ms = ((t.get('metrics') or {}).get('prometheus') or [])
            found = [m for m in ms if m.get('name') == 'ci_pull_routes_total']
            if found:
                return found
    raise KeyError(f'ci_pull_routes_total in {ROUTER}')


def fill(text, values):
    def one(m):
        ref = m.group(1)
        if ref in values:
            return values[ref]
        if ref.startswith(('outputs.parameters.', 'inputs.parameters.')):
            return values.get(ref, '')
        raise KeyError(f'{{{{{ref}}}}}: not known to this test')
    return PLACEHOLDER.sub(one, text)


def holds(when, values):
    """An Argo `when` of quoted comparisons joined by && and ||, with every
    placeholder filled (values never hold a quote)."""
    expr = fill(when, values).replace('&&', ' and ').replace('||', ' or ')
    assert re.fullmatch(r"[\s()'a-zA-Z0-9/_.-]*(?:(?:==|!=)[\s()'a-zA-Z0-9/_.-]*)*", expr), expr
    return eval(expr, {'__builtins__': {}}, {})  # noqa: S307 - quoted literals and and/or only


class RouteCounterProperties(unittest.TestCase):

    @settings(max_examples=60)
    @given(status=st.sampled_from(['Succeeded', 'Failed', 'Error']),
           stopped=st.sampled_from(['', 'true', 'newer-commit-abc123']),
           fallback=st.sampled_from(['', 'no-claim', 'download', 'podman', 'refused', 'router-died']),
           final=st.sampled_from(['', 'true']), reoffer=st.sampled_from(['', 'stop', 'again']),
           rc=st.sampled_from(['0', '1', '']))
    def test_every_route_counts_once_and_a_stopped_run_is_never_router_failed(self, status, stopped, fallback,
                                                                             final, reoffer, rc):
        # 3e2a2e3e: a route pod ended because a newer push stopped its Run
        # counted result=router-failed, so stopped runs were most of
        # router-failed and kept pull-host-1 Degraded on the board while it claimed
        # every Check. (The same fix's ArgoCICronNotRunning change is PromQL,
        # not checked here.)
        values = {'status': status, STOPPED: stopped, 'outputs.parameters.fallback': fallback,
                  'inputs.parameters.final': final, 'outputs.parameters.reoffer': reoffer,
                  'outputs.parameters.rc': rc, 'inputs.parameters.lane': 'pull-host-1'}
        results = [fill(next(l['value'] for l in m['labels'] if l['key'] == 'result'), values)
                   for m in route_counters() if holds(m.get('when', "'' == ''"), values)]
        self.assertEqual(len(results), 1, f'{values}: counted {results}')
        if status != 'Succeeded':
            self.assertEqual(results, ['stopped' if stopped else 'router-failed'], values)


if __name__ == '__main__':
    unittest.main()
