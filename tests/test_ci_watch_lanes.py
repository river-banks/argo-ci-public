"""ci-watch's rows for the board: one argo_ci_run_seconds row per unfinished
CI run and Pull Lane Job with what it waits on, each Pull Lane's Jobs by
step (0 for a lane with none, so it never reads as no data), and the Pull
Lane router's last decisions from its route steps."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
NOW = 1792141200  # 2026-10-16T09:00:00Z


def scrape(open_runs=(), pods=(), done_vm=(), lanes='pull-host-1', vm_lanes=''):
    script = (ROOT / 'engine/watch/ci-watch.sh').read_text()
    body = re.search(r'^PAGE=.*?^scrape\(\) \{\n.*?^\}\n', script, re.S | re.M)[0]
    with tempfile.TemporaryDirectory() as d:
        docs = {'open': {'items': list(open_runs)}, 'pods': {'items': list(pods)},
                'pending': {'items': [p for p in pods if p['status']['phase'] == 'Pending']},
                'done': {'items': list(done_vm)}, 'empty': {'items': []},
                'limits': {'data': {'repo-ci': '2', 'vm': '1', 'run-on-lanes': lanes, 'vm-run-on': vm_lanes}}}
        for name, doc in docs.items():
            Path(d, name).write_text(json.dumps(doc))
        stub = f'''
kube() {{
  case "$*" in
    *completed%21%3Dtrue*) cat {d}/open ;;
    *completed%3Dtrue,argo-ci%2Fparent*) cat {d}/done ;;
    *status.phase%21%3DSucceeded*) cat {d}/pods ;;
    *status.phase%3DPending*) cat {d}/pending ;;
    *configmaps/ci-limits*) cat {d}/limits ;;
    *) cat {d}/empty ;;
  esac
}}
date() {{ echo {NOW}; }}
'''
        env = dict(os.environ, NAMESPACE='argo-ci', RUN_TEMPLATES='repo-ci repo-ci-vm', LIMITS='ci-limits',
                   STATE=str(Path(d, 'idle.json')), LAST_OK=str(Path(d, 'last-ok.json')), SVC_STATE=str(Path(d, 'svc.json')), DONE_STATE=str(Path(d, 'done.json')),
                   CRON_COMPONENTS='github-poller=poller ci-janitor=janitor', API='https://api')
        out = subprocess.run(['sh', '-c', stub + body + 'scrape'], env=env, text=True,
                             capture_output=True, check=True).stdout
    return dict(line.rsplit(' ', 1) for line in out.splitlines() if not line.startswith('#'))


def run(name, template='repo-ci', phase='Running', made='2026-10-16T08:00:00Z', labels=None,
        nodes=None, message=None, annotations=None, repo='acme/platform', ref='pull/7/head'):
    meta = {'name': name, 'creationTimestamp': made,
            'labels': dict({'workflows.argoproj.io/phase': phase} if phase else {}, **(labels or {}))}
    if annotations:
        meta['annotations'] = annotations
    status = {'startedAt': made, 'nodes': nodes or {}}
    if message:
        status['message'] = message
    return {'metadata': meta, 'status': status,
            'spec': {'workflowTemplateRef': {'name': template},
                     'arguments': {'parameters': [{'name': 'repo', 'value': repo}, {'name': 'ref', 'value': ref}]}}}


def job(name, parent, claim_phase='Running', lane='pull-host-1', made='2026-10-16T08:50:00Z', check_file='lint.sh'):
    return {'metadata': {'name': name, 'creationTimestamp': made,
                         'annotations': {'ci-pull-agent/job': json.dumps({'env': {'CHECK_FILE': check_file}})},
                         'labels': {'ci-pull-agent/lane': lane, 'workflows.argoproj.io/phase': 'Running'},
                         'ownerReferences': [{'name': parent}]},
            'spec': {'workflowTemplateRef': {'name': 'pull-job'}},
            'status': {'nodes': {'c': {'displayName': 'claim', 'phase': claim_phase,
                                       'finishedAt': '2026-10-16T08:55:00Z'}}}}


def pod(workflow, phase='Running', made='2026-10-16T08:40:00Z'):
    return {'metadata': {'labels': {'workflows.argoproj.io/workflow': workflow}, 'creationTimestamp': made},
            'status': {'phase': phase}}


def route(phase, fallback, finished, attempt=0, lane='pull-host-1', check='lint'):
    node = {'type': 'Pod', 'displayName': f'route({attempt})', 'phase': phase, 'finishedAt': finished,
            'inputs': {'parameters': [{'name': 'name', 'value': check}, {'name': 'lane', 'value': lane}]}}
    if fallback is not None:
        node['outputs'] = {'parameters': [{'name': 'fallback', 'value': fallback}]}
    return node


def rows(m):
    return {k: v for k, v in m.items() if k.startswith('argo_ci_run_seconds')}


class RunRowTests(unittest.TestCase):
    def test_running_run_with_a_pod(self):
        m = scrape([run('ci-a')], pods=[pod('ci-a')])
        self.assertEqual(rows(m), {
            'argo_ci_run_seconds{run="ci-a",repo="acme/platform",ref="pull/7/head",lane="repo-ci",'
            'check="",kind="run",state="running",waiting_on=""}': '3600'})

    def test_whole_run_waits_for_its_slot(self):
        m = scrape([run('ci-b', phase=None, made='2026-10-16T08:30:00Z',
                        message='Waiting for argo-ci/ConfigMap/ci-limits/repo-ci lock. Lock status: 0/2')])
        self.assertIn('argo_ci_run_seconds{run="ci-b",repo="acme/platform",ref="pull/7/head",lane="repo-ci",'
                      'check="",kind="run",state="waiting",waiting_on="repo-ci"}', m)

    def test_vm_step_waits_for_the_vm_from_when_it_began(self):
        nodes = {'b': {'phase': 'Pending', 'startedAt': '2026-10-16T08:45:00Z',
                       'message': 'Waiting for argo-ci/ConfigMap/ci-limits/vm lock. Lock status: 0/1'}}
        m = scrape([run('ci-c-vm', template='repo-ci-vm', labels={'argo-ci/parent': 'ci-c'}, nodes=nodes)])
        self.assertEqual(list(rows(m).items()), [(
            'argo_ci_run_seconds{run="ci-c-vm",repo="acme/platform",ref="pull/7/head",lane="vm",'
            'check="",kind="vm-run",state="waiting",waiting_on="vm"}', '900')])

    def test_pod_with_no_node_says_the_janitors_note(self):
        m = scrape([run('ci-d', annotations={'argo-ci/pending-reason': '0/3 nodes: insufficient memory'})],
                   pods=[pod('ci-d', phase='Pending', made='2026-10-16T08:50:00Z')])
        self.assertIn('argo_ci_run_seconds{run="ci-d",repo="acme/platform",ref="pull/7/head",lane="repo-ci",'
                      'check="",kind="run",state="waiting",waiting_on="0/3 nodes: insufficient memory"}', m)
        self.assertEqual(m['argo_ci_run_seconds{run="ci-d",repo="acme/platform",ref="pull/7/head",'
                           'lane="repo-ci",check="",kind="run",state="waiting",waiting_on="0/3 nodes: insufficient memory"}'], '600')

    def test_pod_with_no_node_and_no_note(self):
        m = scrape([run('ci-e')], pods=[pod('ci-e', phase='Pending')])
        self.assertTrue(any('run="ci-e"' in k and 'waiting_on="node"' in k for k in m))

    def test_running_run_with_no_pod_is_idle(self):
        m = scrape([run('ci-f')])
        self.assertTrue(any('run="ci-f"' in k and 'state="idle"' in k for k in m))

    def test_other_workflows_have_no_row(self):
        m = scrape([run('github-poller-1', template='github-poller')])
        self.assertEqual(rows(m), {})


class PullLaneTests(unittest.TestCase):
    def test_a_vm_lane_reads_zero_and_its_job_names_check_and_kind(self):
        # 31 Oct 2026: pull-host-1-vm was in vm-run-on, not run-on-lanes, so it had
        # no series while idle and the board read it as can't see.
        m = scrape(lanes='pull-host-1', vm_lanes='pull-host-1-vm')
        self.assertEqual(m['argo_ci_pull_jobs{lane="pull-host-1-vm",step="claim"}'], '0')
        parent = run('ci-h-vm', template='repo-ci-vm', labels={'argo-ci/parent': 'ci-h'})
        m = scrape([parent, job('ci-h-vm-route-1-job', 'ci-h-vm', lane='pull-host-1-vm', check_file='openbao_e2e.sh', claim_phase='Succeeded'),
                    job('ci-h-vm-route-2-job', 'ci-h-vm', lane='pull-host-1', claim_phase='Pending')],
                   pods=[pod('ci-h-vm')], vm_lanes='pull-host-1-vm')
        self.assertTrue(any('check="openbao_e2e",kind="vm",state="running"' in k and 'lane="pull-host-1-vm"' in k for k in m))
        self.assertTrue(any('check="lint",kind="sandbox",state="waiting"' in k and 'lane="pull-host-1"' in k for k in m))

    def test_a_lane_with_nothing_reads_zero(self):
        m = scrape(lanes='pull-host-1 other')
        for lane in ('pull-host-1', 'other'):
            for step in ('claim', 'report'):
                self.assertEqual(m[f'argo_ci_pull_jobs{{lane="{lane}",step="{step}"}}'], '0')
                self.assertEqual(m[f'argo_ci_pull_oldest_seconds{{lane="{lane}",step="{step}"}}'], '0')

    def test_unclaimed_job_waits_on_a_host_with_its_parents_repo(self):
        parent = run('ci-g-vm', template='repo-ci-vm', labels={'argo-ci/parent': 'ci-g'}, ref='main')
        m = scrape([parent, job('ci-g-vm-route-1-job', 'ci-g-vm')], pods=[pod('ci-g-vm')])
        self.assertEqual(m['argo_ci_pull_jobs{lane="pull-host-1",step="claim"}'], '1')
        self.assertEqual(m['argo_ci_pull_jobs{lane="pull-host-1",step="report"}'], '0')
        self.assertEqual(m['argo_ci_pull_oldest_seconds{lane="pull-host-1",step="claim"}'], '600')
        self.assertIn('argo_ci_run_seconds{run="ci-g-vm-route-1-job",repo="acme/platform",ref="main",'
                      'lane="pull-host-1",check="lint",kind="sandbox",state="waiting",waiting_on="host claim"}', m)

    def test_claimed_job_runs_from_its_claim(self):
        m = scrape([job('x-job', 'gone', claim_phase='Succeeded')])
        self.assertEqual(m['argo_ci_pull_jobs{lane="pull-host-1",step="report"}'], '1')
        self.assertEqual(m['argo_ci_pull_oldest_seconds{lane="pull-host-1",step="report"}'], '300')
        self.assertIn('argo_ci_run_seconds{run="x-job",repo="",ref="",lane="pull-host-1",check="lint",kind="sandbox",state="running",waiting_on=""}', m)

    def test_a_lane_not_in_the_limits_still_counts(self):
        m = scrape([job('y-job', 'gone', lane='newhost')], lanes='')
        self.assertEqual(m['argo_ci_pull_jobs{lane="newhost",step="claim"}'], '1')


class DecisionTests(unittest.TestCase):
    def decisions(self, m):
        return {k: v for k, v in m.items() if k.startswith('argo_ci_pull_decision_timestamp_seconds')}

    def test_each_attempt_is_a_decision_newest_first(self):
        nodes = {'1': route('Succeeded', 'no-claim', '2026-10-16T08:10:00Z', 0),
                 '2': route('Failed', None, '2026-10-16T08:20:00Z', 1),
                 '3': route('Succeeded', '', '2026-10-16T08:30:00Z', 2),
                 'x': {'type': 'Pod', 'displayName': 'sandbox', 'phase': 'Succeeded',
                       'finishedAt': '2026-10-16T08:40:00Z'}}
        done = run('ci-h-vm', template='repo-ci-vm', phase='Succeeded', labels={'argo-ci/parent': 'ci-h'},
                   nodes=nodes)
        d = self.decisions(scrape(done_vm=[done]))
        base = 'argo_ci_pull_decision_timestamp_seconds{run="ci-h-vm",repo="acme/platform",check="lint",lane="pull-host-1",'
        self.assertEqual(d, {base + 'result="no-claim"}': str(NOW - 3000),
                             base + 'result="router-failed"}': str(NOW - 2400),
                             base + 'result="claimed"}': str(NOW - 1800)})

    def test_a_route_still_in_an_open_run_counts(self):
        nodes = {'1': route('Succeeded', 'refused', '2026-10-16T08:55:00Z')}
        m = scrape([run('ci-i-vm', template='repo-ci-vm', labels={'argo-ci/parent': 'ci-i'}, nodes=nodes)])
        self.assertTrue(any('result="refused"' in k for k in self.decisions(m)))

    def test_older_than_two_hours_is_dropped(self):
        # A passed vm run is deleted 2 h after it passes, so an older
        # decision could only come from a failed run.
        nodes = {'1': route('Succeeded', 'no-claim', '2026-10-16T06:30:00Z')}
        done = run('ci-j-vm', template='repo-ci-vm', phase='Succeeded', labels={'argo-ci/parent': 'ci-j'},
                   nodes=nodes)
        self.assertEqual(self.decisions(scrape(done_vm=[done])), {})

    def test_at_most_twenty(self):
        nodes = {str(i): route('Succeeded', 'no-claim', f'2026-10-16T08:{i:02d}:00Z', i) for i in range(30)}
        done = run('ci-k-vm', template='repo-ci-vm', phase='Succeeded', labels={'argo-ci/parent': 'ci-k'},
                   nodes=nodes)
        d = self.decisions(scrape(done_vm=[done]))
        # One series per run, check, lane and result, so the newest of the
        # twenty is the one kept for these labels.
        self.assertEqual(list(d.values()), [str(NOW - 3600 + 29 * 60)])


if __name__ == '__main__':
    unittest.main()
