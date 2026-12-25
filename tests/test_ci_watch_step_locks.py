"""ci-watch counts a vm run waiting for the VM between checks as waiting,
not as holding a lock or idle: repo-ci-vm.yaml takes the VM per check."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
NOW = '2026-10-16T09:00:00Z'
WAIT = 'Waiting for argo-ci/ConfigMap/ci-limits/vm lock. Lock status: 0/1'


def scrape(runs, pods=(), pending=()):
    script = (ROOT / 'engine/watch/ci-watch.sh').read_text()
    body = re.search(r'^PAGE=.*?^scrape\(\) \{\n.*?^\}\n', script, re.S | re.M)[0]
    pod_list = {'items': [{'metadata': {'labels': {'workflows.argoproj.io/workflow': p}}} for p in pods]
                + [{'metadata': {'labels': {'workflows.argoproj.io/workflow': p}, 'creationTimestamp': at},
                    'status': {'phase': 'Pending'}} for p, at in pending]}
    pending_list = {'items': [i for i in pod_list['items'] if i.get('status', {}).get('phase') == 'Pending']}
    with tempfile.TemporaryDirectory() as d:
        for name, doc in {'full': {'items': list(runs)}, 'pods': pod_list, 'pending': pending_list,
                          'empty': {'items': []}}.items():
            Path(d, name).write_text(json.dumps(doc))
        stub = f'''
kube() {{
  case "$*" in
    *completed%21%3Dtrue*) cat {d}/full ;;
    *status.phase%21%3DSucceeded*) cat {d}/pods ;;
    *status.phase%3DPending*) cat {d}/pending ;;
    *) cat {d}/empty ;;
  esac
}}
date() {{ echo 1792141200; }}
'''
        env = dict(os.environ, NAMESPACE='argo-ci', RUN_TEMPLATES='repo-ci repo-ci-vm', LIMITS='',
                   STATE=str(Path(d, 'idle.json')), LAST_OK=str(Path(d, 'last-ok.json')), SVC_STATE=str(Path(d, 'svc.json')), DONE_STATE=str(Path(d, 'done.json')),
                   CRON_COMPONENTS='github-poller=poller ci-janitor=janitor', API='https://api')
        out = subprocess.run(['sh', '-c', stub + body + 'scrape'], env=env, text=True,
                             capture_output=True, check=True).stdout
    return dict(line.rsplit(' ', 1) for line in out.splitlines() if not line.startswith('#'))


def vm_run(name, nodes, holders=()):
    status = {'phase': 'Running', 'startedAt': '2026-10-16T06:00:00Z', 'nodes': nodes}
    if holders:
        status['synchronization'] = {'semaphore': {'holding': [
            {'semaphore': 'argo-ci/ConfigMap/ci-limits/vm', 'holders': list(holders)}]}}
    return {'metadata': {'name': name, 'creationTimestamp': '2026-10-16T05:59:00Z',
                         'labels': {'workflows.argoproj.io/phase': 'Running', 'argo-ci/parent': 'p'}},
            'spec': {'workflowTemplateRef': {'name': 'repo-ci-vm'}},
            'status': status}


class WatchTests(unittest.TestCase):
    def test_vm_run_between_checks_is_waiting_from_its_check(self):
        nodes = {'a': {'phase': 'Succeeded', 'startedAt': '2026-10-16T06:00:00Z'},
                 'b': {'phase': 'Pending', 'startedAt': '2026-10-16T08:30:00Z', 'message': WAIT}}
        m = scrape([vm_run('ci-x-vm', nodes)])
        self.assertEqual(m['argo_ci_vm_runs{phase="Pending"}'], '1')
        self.assertEqual(m['argo_ci_vm_runs{phase="Running"}'], '0')
        self.assertEqual(m['argo_ci_oldest_vm_pending_seconds'], '1800')
        self.assertEqual(m['argo_ci_idle_runs'], '0')
        self.assertEqual(m['argo_ci_longest_held_seconds'], '0')

    def test_a_run_with_only_a_sandbox_share_is_waiting_for_its_place(self):
        # #50: a check takes its repo's share of the Sandbox Lane first, then
        # waits for its place with no pod: not a held slot, and not idle.
        nodes = {'share': {'phase': 'Running', 'startedAt': '2026-10-16T06:00:00Z', 'children': ['b']},
                 'b': {'phase': 'Pending', 'startedAt': '2026-10-16T06:30:00Z',
                       'message': 'Waiting for argo-ci/ConfigMap/ci-limits/sandbox lock. Lock status: 0/3'}}
        r = vm_run('ci-x-vm', nodes, ['argo-ci/ci-x-vm/share'])
        r['status']['synchronization']['semaphore']['holding'][0]['semaphore'] = \
            'argo-ci/ConfigMap/ci-limits/sandbox.octo-org.octo-repo'
        m = scrape([r])
        self.assertEqual(m['argo_ci_vm_runs{phase="Pending"}'], '1')
        self.assertEqual(m['argo_ci_oldest_vm_pending_seconds'], '9000')
        self.assertEqual(m['argo_ci_idle_runs'], '0')
        self.assertEqual(m['argo_ci_longest_held_seconds'], '0')

    def test_check_holds_the_vm_from_its_first_step(self):
        # The check began waiting at 08:00, got the VM at 08:40; a sibling
        # waits for this run's own mutex meanwhile.
        nodes = {'chk': {'phase': 'Running', 'startedAt': '2026-10-16T08:00:00Z', 'children': ['att']},
                 'att': {'phase': 'Running', 'startedAt': '2026-10-16T08:40:00Z'},
                 'sib': {'phase': 'Pending', 'startedAt': '2026-10-16T08:41:00Z',
                         'message': 'Waiting for argo-ci/Mutex/ci-x-vm-vm lock'}}
        m = scrape([vm_run('ci-x-vm', nodes, ['argo-ci/ci-x-vm/chk'])], pods=['ci-x-vm'])
        self.assertEqual(m['argo_ci_vm_runs{phase="Running"}'], '1')
        self.assertEqual(m['argo_ci_longest_held_seconds'], '1200')
        self.assertEqual(m['argo_ci_idle_runs'], '0')

    def test_pending_pod_of_a_lock_holder_is_unplaced(self):
        # The check holds the VM since 08:00 but its pod, made at 08:10,
        # has had no node for 50 minutes; another run's pending pod
        # (waiting, not holding) doesn't count.
        nodes = {'chk': {'phase': 'Running', 'startedAt': '2026-10-16T08:10:00Z', 'children': []}}
        m = scrape([vm_run('ci-x-vm', nodes, ['argo-ci/ci-x-vm/chk'])], pods=['ci-x-vm'],
                   pending=[('ci-x-vm', '2026-10-16T08:10:00Z'), ('ci-other', '2026-10-16T06:00:00Z')])
        self.assertEqual(m['argo_ci_longest_unplaced_seconds'], '3000')

    def test_pending_pod_of_a_run_without_a_holder_is_not_unplaced(self):
        # A vm run's first or exit step runs outside the VM's lock.
        m = scrape([vm_run('ci-z-vm', {}, ())], pods=['ci-z-vm'],
                   pending=[('ci-z-vm', '2026-10-16T08:10:00Z')])
        self.assertEqual(m['argo_ci_longest_unplaced_seconds'], '0')

    def test_no_pending_pod_is_zero_unplaced(self):
        m = scrape([vm_run('ci-y', {}, ['argo-ci/ci-y'])], pods=['ci-y'])
        self.assertEqual(m['argo_ci_longest_unplaced_seconds'], '0')

    def test_whole_run_holder_holds_from_its_start(self):
        run = vm_run('ci-y', {}, ['argo-ci/ci-y'])
        run['metadata']['labels'].pop('argo-ci/parent')
        m = scrape([run], pods=['ci-y'])
        self.assertEqual(m['argo_ci_longest_held_seconds'], str(3 * 3600))


if __name__ == '__main__':
    unittest.main()
