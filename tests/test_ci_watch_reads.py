"""ci-watch reads only what its metrics use, so its memory follows a page of
objects, not a day of CI traffic (#868).

Finished runs and failed pods stay up to 24 h, and a vm run carries a big
node tree. ci-watch used to hold every one of them, whole, in shell
variables and jq at once, which OOMKilled it. Now:

- the lists that grow with the day (finished runs, failed pods) are read
  PAGE objects at a time, each page cut down before the next is read;
- pod lists of which only labels and times are read ask for metadata only;
- the running runs come from the unfinished runs already read, not from a
  second whole read.

The scrape runs for real against a stub Kubernetes API that applies label
and field selectors, metadata-only answers and limit/continue paging the way
the API server does, and records every request.
"""
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
NOW = 1792141200  # 2026-10-16T09:00:00Z
META = 'PartialObjectMetadataList'

# The stub API: argv is the fixture, the log, then kube()'s (the URL last).
# Continue tokens hold "+", "/" and "=", so a token sent back without URL
# encoding reads as another offset and the test fails.
API_STUB = r'''
import json, sys, urllib.parse
fixture, log, args = sys.argv[1], sys.argv[2], sys.argv[3:]
url = args[-1]
with open(log, "a") as f:
    f.write(json.dumps(args) + "\n")
u = urllib.parse.urlparse(url)
q = urllib.parse.parse_qs(u.query)
doc = json.load(open(fixture))
path = u.path
if "/configmaps/" in path:
    print(json.dumps({"data": {}}))
    sys.exit()
kind = path.rsplit("/", 1)[-1]
items = doc.get(kind, [])

def labels_keep(labels, term):
    m = __import__("re").fullmatch(r"\s*([^ !=]+)\s+in\s+\(([^)]*)\)\s*", term)
    if m:
        return labels.get(m[1]) in m[2].split(",")
    if "!=" in term:
        k, v = term.split("!=")
        return labels.get(k) != v
    if "=" in term:
        k, v = term.split("=")
        return labels.get(k) == v
    return term in labels

def split_terms(sel):
    out, depth, cur = [], 0, ""
    for ch in sel:
        depth += ch == "("
        depth -= ch == ")"
        if ch == "," and depth == 0:
            out.append(cur); cur = ""
        else:
            cur += ch
    return [t for t in out + [cur] if t]

for term in split_terms((q.get("labelSelector") or [""])[0]):
    items = [i for i in items if labels_keep(i["metadata"].get("labels") or {}, term)]
for term in split_terms((q.get("fieldSelector") or [""])[0]):
    k, op, v = (term.partition("!=") if "!=" in term else term.partition("="))
    assert k in ("status.phase", "metadata.name"), term
    if k == "metadata.name":
        items = [i for i in items if (i["metadata"]["name"] == v) == (op == "=")]
    else:
        items = [i for i in items if (i["status"]["phase"] == v) == (op == "=")]
start = 0
if q.get("continue"):
    tok = q["continue"][0]
    assert tok.startswith("o+") and tok.endswith("/=="), tok
    start = int(tok[2:-3])
answer = {"metadata": {}}
if q.get("limit"):
    n = int(q["limit"][0])
    if start + n < len(items):
        answer["metadata"]["continue"] = "o+%d/==" % (start + n)
    items = items[start:start + n]
if any("PartialObjectMetadataList" in a for a in args):
    items = [{"metadata": i["metadata"]} for i in items]
answer["items"] = items
print(json.dumps(answer))
'''


def stamp(seconds_ago):
    return datetime.datetime.fromtimestamp(NOW - seconds_ago, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def param_list(**kv):
    return [{'name': k, 'value': v} for k, v in kv.items()]


def node(display, phase, ended, deps=None, fallback=None, **inputs):
    n = {'type': 'Pod', 'displayName': display, 'phase': phase, 'startedAt': stamp(ended + 60),
         'finishedAt': stamp(ended)}
    outs = []
    if deps is not None:
        outs.append({'name': 'deps', 'value': json.dumps(deps)})
    if fallback is not None:
        outs.append({'name': 'fallback', 'value': fallback})
    if outs:
        n['outputs'] = {'parameters': outs}
    if inputs:
        n['inputs'] = {'parameters': param_list(**inputs)}
    return n


def workflow(name, template, labels, made, nodes=(), phase=None, message=None, done=None):
    labels = dict(labels)
    if template in ('repo-ci', 'repo-ci-vm'):
        labels.setdefault('workflows.argoproj.io/workflow-template', template)
    if done is not None:
        labels['workflows.argoproj.io/completed'] = 'true'
    if phase:
        labels['workflows.argoproj.io/phase'] = phase
    status = {'startedAt': stamp(made), 'nodes': {f'{name}-{i}': n for i, n in enumerate(nodes)}}
    if done is not None:
        status.update(phase=phase or 'Succeeded', finishedAt=stamp(done))
    if message:
        status['message'] = message
    return {'metadata': {'name': name, 'uid': f'uid-{name}', 'creationTimestamp': stamp(made), 'labels': labels},
            'spec': {'workflowTemplateRef': {'name': template},
                     'arguments': {'parameters': param_list(repo='octo-org/octo-repo', ref='pull/7/head')}},
            'status': status}


def pod(name, run, phase, made, oom_at=None):
    p = {'metadata': {'name': name, 'creationTimestamp': stamp(made),
                      'labels': {'workflows.argoproj.io/workflow': run}},
         'spec': {'containers': [{'name': 'main', 'image': 'x', 'args': ['a big spec'] * 20}]},
         'status': {'phase': phase}}
    if oom_at is not None:
        p['status']['containerStatuses'] = [{'name': 'main', 'state': {'terminated': {
            'reason': 'OOMKilled', 'finishedAt': stamp(oom_at)}}}]
    return p


def cluster():
    """A day's worth of objects of every kind ci-watch reads."""
    vm = {'argo-ci/parent': 'ci-a'}
    wfs = [
        # Unfinished: a run holding its slot, a vm run waiting for the VM,
        # a vm run whose route is still being decided, a run not started.
        dict(workflow('ci-a', 'repo-ci', {}, 1800, phase='Running',
                      nodes=[node('finish', 'Succeeded', 1700, deps={'github': 'ok'}, action='finish')]),
             status={'startedAt': stamp(1800), 'nodes': {},
                     'synchronization': {'semaphore': {'holding': [{'holders': ['argo-ci/ci-a']}]}}}),
        workflow('ci-a-vm', 'repo-ci-vm', vm, 900, phase='Running', nodes=[
            dict(node('wait', 'Pending', 0), message='Waiting for argo-ci/ConfigMap/ci-limits/vm lock. Lock status: 0/1',
                 finishedAt=None),
            node('route(0)', 'Succeeded', 600, deps={'argo': 'ok'}, fallback='', name='lint', lane='pull-host-1')]),
        workflow('ci-b', 'repo-ci', {}, 300,
                 message='Waiting for argo-ci/ConfigMap/ci-limits/repo-ci lock. Lock status: 0/2'),
        workflow('ci-c', 'repo-ci', {}, 1200, phase='Running'),
    ]
    # Finished vm runs, each with route attempts; some older than 2 hours.
    for i in range(9):
        wfs.append(workflow(f'ci-v{i}-vm', 'repo-ci-vm', {'argo-ci/parent': f'ci-v{i}'}, 900 * i + 600,
                            phase='Failed' if i % 3 == 0 else 'Succeeded', done=900 * i,
                            nodes=[node('route(0)', 'Succeeded', 900 * i + 300, deps={'argo': 'ok', 'host': 'ok'},
                                        fallback='' if i % 2 else 'host-busy', name=f'check{i}', lane='pull-host-1'),
                                   node('route(1)', 'Failed', 900 * i + 200, name=f'check{i}', lane='pull-host-1-vm')]))
    # Finished runs, each with an exit handler that posted (or failed to).
    for i in range(7):
        wfs.append(workflow(f'ci-r{i}', 'repo-ci', {}, 700 * i + 500, done=700 * i,
                            nodes=[node('finish', 'Failed' if i == 1 else 'Succeeded', 700 * i + 10,
                                        deps={'github': '403' if i == 1 else 'ok'}, action='finish'),
                                   node('report(0)', 'Succeeded', 700 * i + 20, deps={'github': 'x'}, action='start')]))
    # The poller's and janitor's finished runs.
    for i in range(6):
        wfs.append(workflow(f'github-poller-{i}', 'x', {'workflows.argoproj.io/cron-workflow': 'github-poller'},
                            60 * i + 50, phase='Failed' if i == 0 else 'Succeeded', done=60 * i,
                            nodes=[node('find', 'Succeeded', 60 * i, deps={'github': 'ok' if i else 'timeout'})]))
    wfs.append(workflow('ci-janitor-0', 'x', {'workflows.argoproj.io/cron-workflow': 'ci-janitor'}, 400, done=300,
                        nodes=[node('sweep', 'Succeeded', 300, deps={'kubernetes-api': 'ok'})]))
    pods = [pod('ci-a-1', 'ci-a', 'Pending', 120), pod('ci-c-1', 'ci-c', 'Running', 600)]
    pods += [pod(f'github-poller-{i}-p', f'github-poller-{i}', 'Failed', 60 * i, oom_at=60 * i) for i in range(3)]
    pods += [pod(f'ci-r{i}-p', f'ci-r{i}', 'Failed', 700 * i, oom_at=700 * i) for i in range(7)]
    pods += [pod('ci-old-p', 'ci-old', 'Failed', 9000, oom_at=9000),
             pod('ci-r0-ok', 'ci-r0', 'Succeeded', 100)]
    crons = [{'metadata': {'name': n}, 'spec': {}, 'status': {'succeeded': 5, 'failed': 1,
                                                               'lastScheduledTime': stamp(60)}}
             for n in ('github-poller', 'ci-janitor')]
    return {'workflows': wfs, 'pods': pods, 'cronworkflows': crons}


def scrape(page, state=None, doc=None):
    """Returns (metrics lines, the requests made, each kube()'s argv).
    state: a directory whose state files are kept from an earlier scrape."""
    script = (ROOT / 'engine/watch/ci-watch.sh').read_text()
    body = re.search(r'^PAGE=.*?^scrape\(\) \{\n.*?^\}\n', script, re.S | re.M)[0]
    with tempfile.TemporaryDirectory() as tmp:
        d = state or tmp
        Path(d, 'api.py').write_text(API_STUB)
        Path(d, 'cluster.json').write_text(json.dumps(doc or cluster()))
        log = Path(d, 'log')
        log.unlink(missing_ok=True)
        stub = f'kube() {{ {sys.executable} {d}/api.py {d}/cluster.json {log} "$@"; }}\n' \
               f'date() {{ echo {NOW}; }}\n'
        env = dict(os.environ, NAMESPACE='argo-ci', RUN_TEMPLATES='repo-ci repo-ci-vm', LIMITS='ci-limits',
                   STATE=str(Path(d, 'idle.json')), LAST_OK=str(Path(d, 'last-ok.json')),
                   SVC_STATE=str(Path(d, 'svc.json')), DONE_STATE=str(Path(d, 'done.json')), API='https://api', PAGE=str(page),
                   CRON_COMPONENTS='github-poller=poller ci-janitor=janitor')
        out = subprocess.run(['sh', '-c', stub + body + 'scrape'], env=env, text=True,
                             capture_output=True, check=True).stdout
        calls = [json.loads(line) for line in log.read_text().splitlines()]
    return [line for line in out.splitlines() if not line.startswith('#') and 'watch_updated' not in line], calls


def query(argv):
    u = urllib.parse.urlparse(argv[-1])
    return u.path.rsplit('/', 1)[-1], {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}


class ReadTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.lines, cls.calls = scrape(page=3)

    def test_lists_that_grow_with_the_day_are_paged(self):
        # Finished runs and failed pods: every request asks for a page.
        grow = [(kind, q) for kind, q in map(query, self.calls)
                if 'completed=true' in q.get('labelSelector', '') or q.get('fieldSelector') == 'status.phase=Failed']
        self.assertGreaterEqual(len(grow), 4)
        for kind, q in grow:
            self.assertEqual(q.get('limit'), '3', (kind, q))
        # and later pages were asked for, by continue token.
        self.assertTrue(any('continue' in q for _, q in grow))

    def test_unfinished_pod_lists_ask_for_metadata_only(self):
        reads = [(argv, q) for argv in self.calls for kind, q in [query(argv)]
                 if kind == 'pods' and q.get('fieldSelector') != 'status.phase=Failed']
        self.assertEqual(sorted(q['fieldSelector'] for _, q in reads),
                         ['status.phase!=Succeeded,status.phase!=Failed', 'status.phase=Pending'])
        for argv, q in reads:
            self.assertTrue(any(META in a for a in argv[:-1]), argv)

    def test_no_whole_list_without_a_bound(self):
        # Whole objects without paging: only the unfinished runs (bounded by
        # the CI's slots), the CronWorkflows and the limits ConfigMap.
        whole = sorted((kind, q.get('labelSelector', '')) for argv in self.calls for kind, q in [query(argv)]
                       if 'limit' not in q and not any(META in a for a in argv[:-1]))
        self.assertEqual(whole, [('ci-limits', ''), ('cronworkflows', ''),
                                 ('workflows', 'workflows.argoproj.io/completed!=true')])

    def test_the_answer_does_not_depend_on_the_page_size(self):
        one, _ = scrape(page=1)
        all_, calls = scrape(page=1000)
        self.assertNotIn(True, ['continue' in query(c)[1] for c in calls])
        self.assertEqual(one, self.lines)
        self.assertEqual(all_, self.lines)

    def test_paged_reads_still_find_everything(self):
        m = dict(line.rsplit(' ', 1) for line in self.lines)
        # OOMKills in the last hour: 3 poller pods, and the CI pods of runs
        # ci-r0..ci-r5 (ci-r6 and ci-old ended over an hour ago).
        self.assertEqual(m['argo_ci_oomkilled_pods{cron="github-poller"}'], '3')
        self.assertEqual(m['argo_ci_oomkilled_pods{cron=""}'], '6')
        # The router's decisions from the last 2 hours, from runs in every
        # page: two attempts in each of ci-v0..ci-v7, and ci-a-vm's open one.
        decisions = [k for k in m if k.startswith('argo_ci_pull_decision_timestamp_seconds')]
        self.assertEqual(len(decisions), 17)
        self.assertIn('argo_ci_pull_decision_timestamp_seconds{run="ci-v7-vm",repo="octo-org/octo-repo",'
                      'check="check7",lane="pull-host-1",result="claimed"}', m)
        # Status reporting's latest finish and its last success (ci-r0's,
        # newer than ci-r1's 403); the router's latest deps.
        self.assertEqual(m['argo_ci_dependency_up{component="status-reporting",dependency="github",reason="ok"}'], '1')
        self.assertEqual(m['argo_ci_status_post_last_success_timestamp_seconds'], str(NOW - 10))
        self.assertEqual(m['argo_ci_dependency_up{component="router",dependency="argo",reason="ok"}'], '1')
        # The poller's latest run failed on GitHub; its last success is the
        # run before. The janitor's latest run.
        self.assertEqual(m['argo_ci_dependency_up{component="poller",dependency="github",reason="timeout"}'], '0')
        self.assertEqual(m['argo_ci_cron_last_success_timestamp_seconds{cron="github-poller"}'], str(NOW - 60))
        self.assertEqual(m['argo_ci_dependency_up{component="janitor",dependency="kubernetes-api",reason="ok"}'], '1')
        # The Pending pod of ci-a, which holds its slot.
        self.assertEqual(m['argo_ci_longest_unplaced_seconds'], '120')


def whole_finished_reads(calls):
    """The requests that read finished CI runs whole: (fieldSelector or '')."""
    return [q.get('fieldSelector', '') for argv in calls for kind, q in [query(argv)]
            if kind == 'workflows' and 'completed=true' in q.get('labelSelector', '')
            and 'cron-workflow' not in q['labelSelector'] and not any(META in a for a in argv[:-1])]


class ReadOnceTests(unittest.TestCase):
    """A finished run no longer changes, so it is read whole once (#1045).
    Reading every finished run whole on every pass was ~112 MB at busy times
    and made a read take ~90 s."""

    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.dir = t.name
        self.first, self.first_calls = scrape(page=3, state=self.dir)

    def done_state(self):
        return json.loads(Path(self.dir, 'done.json').read_text())

    def test_the_first_pass_reads_the_finished_runs_a_page_at_a_time(self):
        # More new runs than a page (as after a restart): each selector is
        # read a page at a time, as before there was anything kept: the 9
        # vm runs in 3 pages, then all 16 CI runs in 6.
        reads = whole_finished_reads(self.first_calls)
        self.assertEqual(reads, [''] * 9)
        self.assertEqual(sorted(self.done_state()),
                         sorted([f'uid-ci-v{i}-vm' for i in range(9)] + [f'uid-ci-r{i}' for i in range(7)]))

    def test_the_next_pass_reads_none_whole_and_answers_the_same(self):
        lines, calls = scrape(page=3, state=self.dir)
        self.assertEqual(whole_finished_reads(calls), [])
        self.assertEqual(lines, self.first)

    def test_a_new_finished_run_is_read_alone_by_name(self):
        doc = cluster()
        doc['workflows'].append(workflow('ci-r9', 'repo-ci', {}, 50, done=5, nodes=[
            node('finish', 'Succeeded', 5, deps={'github': 'ok', 'github-token-mint': 'ok'}, action='finish')]))
        lines, calls = scrape(page=3, state=self.dir, doc=doc)
        self.assertEqual(whole_finished_reads(calls), ['metadata.name=ci-r9'])
        self.assertIn('argo_ci_dependency_up{component="status-reporting",dependency="github-token-mint",reason="ok"} 1',
                      lines)
        self.assertEqual(lines, scrape(page=3, doc=doc)[0])

    def test_a_run_made_again_under_the_same_name_is_read_again(self):
        # ci-rerun deletes a vm run and the parent makes it again: same name,
        # new uid, new decisions.
        doc = cluster()
        old = next(w for w in doc['workflows'] if w['metadata']['name'] == 'ci-v1-vm')
        doc['workflows'].remove(old)
        doc['workflows'].append(dict(workflow('ci-v1-vm', 'repo-ci-vm', {'argo-ci/parent': 'ci-v1'}, 100, done=20,
                                              nodes=[node('route(0)', 'Succeeded', 30, deps={'argo': 'ok'},
                                                          fallback='', name='check1', lane='pull-host-1')]),
                                     metadata=dict(old['metadata'], uid='uid-ci-v1-vm-again')))
        lines, calls = scrape(page=3, state=self.dir, doc=doc)
        self.assertEqual(whole_finished_reads(calls), ['metadata.name=ci-v1-vm'])
        self.assertNotIn('uid-ci-v1-vm', self.done_state())
        self.assertIn('uid-ci-v1-vm-again', self.done_state())
        self.assertEqual(lines, scrape(page=3, doc=doc)[0])

    def test_a_run_argo_deleted_is_forgotten(self):
        doc = cluster()
        doc['workflows'] = [w for w in doc['workflows'] if w['metadata']['name'] not in ('ci-r0', 'ci-v1-vm')]
        scrape(page=3, state=self.dir, doc=doc)
        self.assertNotIn('uid-ci-r0', self.done_state())
        self.assertNotIn('uid-ci-v1-vm', self.done_state())
        self.assertEqual(len(self.done_state()), 14)


if __name__ == '__main__':
    unittest.main()
