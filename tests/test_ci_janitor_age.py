"""ci-janitor rule 1 ages a run from its newest step, and never while a step
waits for a lock: a vm run takes the VM for each check (repo-ci-vm.yaml)."""
import json
from pathlib import Path
import re
import subprocess
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def source():
    return (ROOT / 'engine/janitor/janitor.sh').read_text()


def unfinished(items):
    match = re.search(r"jq -cn --stream '(.+?)'\) \|\| unfinished=", source(), re.S)
    if match is None:
        raise AssertionError('rule 1 reduce not found in janitor.sh')
    result = subprocess.run(['jq', '-cn', '--stream', match[1]], input=json.dumps({'items': items}),
                            text=True, capture_output=True, check=True)
    return json.loads(result.stdout)


def ages(items):
    return {name: v['start'] for name, v in unfinished(items).items()}


def wedge_waiting(items, now, after=30):
    since = re.search(r"WAITING_SINCE='(.+?)'\n", source(), re.S)
    match = re.search(r"--argjson w \"\$WEDGE_AFTER\" --argjson lim \"\$limits\" \"\$WAITING_SINCE\"'(.+?)'\n", source(), re.S)
    if since is None or match is None:
        raise AssertionError('rule 6 count not found in janitor.sh')
    result = subprocess.run(['jq', '--argjson', 'now', str(now), '--argjson', 'w', str(after), '--argjson', 'lim', '{}', since[1] + match[1]],
                            input=json.dumps({'items': items}), text=True, capture_output=True, check=True)
    return json.loads(result.stdout)['waiting']


def run(name, started, message=None, nodes=None, phase='Running', created='2026-10-16T05:00:00Z', holds=False):
    status = {'phase': phase, 'startedAt': started, 'nodes': nodes or {}}
    if holds:
        status['synchronization'] = {'semaphore': {'holding': [
            {'semaphore': 'argo-ci/ConfigMap/ci-limits/vm', 'holders': [f'argo-ci/{name}/n1']}]}}
    if message:
        status['message'] = message
    return {'metadata': {'name': name, 'creationTimestamp': created}, 'spec': {}, 'status': status}


WAIT = 'Waiting for argo-ci/ConfigMap/ci-limits/vm lock. Lock status: 0/1'


class JanitorAgeTests(unittest.TestCase):
    def test_run_waiting_at_workflow_level_is_not_started(self):
        self.assertEqual(ages([run('a', '2026-10-16T06:00:00Z', message=WAIT)]), {'a': None})

    def test_step_waiting_for_a_lock_stops_the_clock(self):
        nodes = {'n1': {'phase': 'Succeeded', 'startedAt': '2026-10-16T06:10:00Z'},
                 'n2': {'phase': 'Pending', 'startedAt': '2026-10-16T08:00:00Z', 'message': WAIT}}
        self.assertEqual(ages([run('vm', '2026-10-16T06:00:00Z', nodes=nodes)]), {'vm': None})

    def test_age_runs_from_the_newest_step(self):
        nodes = {'n1': {'phase': 'Succeeded', 'startedAt': '2026-10-16T06:10:00Z'},
                 'n2': {'phase': 'Running', 'startedAt': '2026-10-16T09:00:00Z'}}
        self.assertEqual(ages([run('vm', '2026-10-16T06:00:00Z', nodes=nodes)]), {'vm': '2026-10-16T09:00:00Z'})

    def test_old_wait_message_on_a_finished_step_is_ignored(self):
        nodes = {'n1': {'phase': 'Succeeded', 'startedAt': '2026-10-16T06:10:00Z', 'message': WAIT}}
        self.assertEqual(ages([run('vm', '2026-10-16T06:00:00Z', nodes=nodes)]), {'vm': '2026-10-16T06:10:00Z'})

    def test_run_without_steps_ages_from_its_start(self):
        self.assertEqual(ages([run('a', '2026-10-16T06:00:00Z')]), {'a': '2026-10-16T06:00:00Z'})


    def test_holder_is_aged_while_a_sibling_waits_for_its_mutex(self):
        # Codex on #212: a hung check holding the VM must still be stopped.
        nodes = {'n1': {'phase': 'Running', 'startedAt': '2026-10-16T06:10:00Z'},
                 'n2': {'phase': 'Pending', 'startedAt': '2026-10-16T06:11:00Z',
                        'message': 'Waiting for argo-ci/Mutex/vm-vm lock'}}
        self.assertEqual(ages([run('vm', '2026-10-16T06:00:00Z', nodes=nodes, holds=True)]),
                         {'vm': '2026-10-16T06:10:00Z'})

    def test_a_sandbox_share_alone_does_not_age_a_run_that_waits_for_its_place(self):
        # #50: a check takes its repo's share of the Sandbox Lane, then waits
        # for its place, for hours if other repos hold them all.
        nodes = {'n1': {'phase': 'Running', 'startedAt': '2026-10-16T06:10:00Z'},
                 'n2': {'phase': 'Pending', 'startedAt': '2026-10-16T06:11:00Z',
                        'message': 'Waiting for argo-ci/ConfigMap/ci-limits/sandbox lock. Lock status: 0/3'}}

        def aged(*keys):
            r = run('vm', '2026-10-16T06:00:00Z', nodes=nodes)
            r['status']['synchronization'] = {'semaphore': {'holding': [
                {'semaphore': f'argo-ci/ConfigMap/ci-limits/{k}', 'holders': ['argo-ci/vm/n1']} for k in keys]}}
            return ages([r])['vm'], wedge_waiting([r], 1792141200)

        self.assertEqual(aged('sandbox.octo-org.octo-repo'), (None, 1))
        # With a place too, another of its checks is running, and is aged.
        self.assertEqual(aged('sandbox.octo-org.octo-repo', 'sandbox'), ('2026-10-16T06:10:00Z', 0))

    def test_only_a_run_still_pending_counts_as_queued(self):
        # Rule 1 deletes a stopped run only while it is queued as a whole; a
        # vm run waiting between checks is Running, and deleting it would
        # skip the exit handler that posts its statuses.
        nodes = {'n1': {'phase': 'Pending', 'startedAt': '2026-10-16T08:00:00Z', 'message': WAIT}}
        got = unfinished([run('queued', None, message=WAIT, phase='Pending'),
                          run('between', '2026-10-16T06:00:00Z', nodes=nodes)])
        self.assertEqual({k: v['queued'] for k, v in got.items()}, {'queued': True, 'between': False})


class VMHolderProgressTests(unittest.TestCase):
    """Rule 1c's reading: when the step holding ci-limits/vm last started or
    ended a step under it, and its live pods; null for a run not holding it."""
    NODES = {'chk': {'name': 'r.vm-checks(0)', 'phase': 'Running', 'startedAt': '2026-10-16T06:00:00Z',
                     'children': ['src', 'vm']},
             'src': {'type': 'Pod', 'phase': 'Succeeded', 'startedAt': '2026-10-16T06:01:00Z',
                     'finishedAt': '2026-10-16T06:04:00Z'},
             'vm': {'type': 'Pod', 'phase': 'Running', 'startedAt': '2026-10-16T06:05:00Z'},
             'other': {'type': 'Pod', 'phase': 'Running', 'startedAt': '2026-10-16T08:59:00Z'}}

    def vm(self, holder, sem='argo-ci/ConfigMap/ci-limits/vm'):
        r = run('r', '2026-10-16T05:00:00Z', nodes=self.NODES)
        r['status']['synchronization'] = {'semaphore': {'holding': [{'semaphore': sem, 'holders': [holder]}]}}
        return unfinished([r])['r']['vm']

    def test_holder_by_node_id(self):
        self.assertEqual(self.vm('argo-ci/r/chk'), {'last': 1792130700, 'pods': ['vm']})

    def test_holder_by_node_name(self):
        self.assertEqual(self.vm('argo-ci/r/r.vm-checks(0)'), {'last': 1792130700, 'pods': ['vm']})

    def test_another_lock_is_not_the_vm(self):
        self.assertIsNone(self.vm('argo-ci/r/chk', sem='argo-ci/ConfigMap/ci-limits/sandbox'))

    def test_not_holding(self):
        self.assertIsNone(unfinished([run('r', '2026-10-16T05:00:00Z', nodes=self.NODES)])['r']['vm'])


class WedgeTests(unittest.TestCase):
    NOW = 1792141200  # 2026-10-16T09:00:00Z

    def test_counts_runs_and_vm_checks_waiting_past_the_limit(self):
        old = {'n': {'phase': 'Pending', 'startedAt': '2026-10-16T08:00:00Z', 'message': WAIT}}
        new = {'n': {'phase': 'Pending', 'startedAt': '2026-10-16T08:50:00Z', 'message': WAIT}}
        items = [run('whole', None, message=WAIT, phase='Pending', created='2026-10-16T08:00:00Z'),
                 run('vm-old', '2026-10-16T06:00:00Z', nodes=old),
                 run('vm-new', '2026-10-16T06:00:00Z', nodes=new),
                 run('busy', '2026-10-16T06:00:00Z'),
                 run('holder', '2026-10-16T06:00:00Z', nodes=old, holds=True)]
        self.assertEqual(wedge_waiting(items, self.NOW), 2)


def restarted_at(value):
    # kube_obj (DEP_OBJECT=1 dep_curl) since dep-reason.sh; kube before it.
    match = re.search(r'last=\$\((?:kube|kube_obj) "\$dep" \| jq -r \'(.+?)\'\)', source(), re.S)
    if match is None:
        raise AssertionError('restartedAt parse not found in janitor.sh')
    doc = {'spec': {'template': {'metadata': {'annotations': {} if value is None
                                              else {'kubectl.kubernetes.io/restartedAt': value}}}}}
    result = subprocess.run(['jq', '-r', match[1]], input=json.dumps(doc), text=True, capture_output=True, check=True)
    return int(result.stdout)


class RestartedAtTests(unittest.TestCase):
    def test_reads_utc_and_offsets(self):
        self.assertEqual(restarted_at('2026-10-15T11:01:43Z'), 1792062103)
        # kubectl rollout restart on a machine in BST
        self.assertEqual(restarted_at('2026-10-15T12:01:43+01:00'), 1792062103)
        self.assertEqual(restarted_at('2026-10-15T06:01:43-05:00'), 1792062103)
        self.assertEqual(restarted_at('2026-10-15T11:01:43.123Z'), 1792062103)

    def test_missing_or_unreadable_counts_as_long_ago(self):
        self.assertEqual(restarted_at(None), 0)
        self.assertEqual(restarted_at('yesterday'), 0)


if __name__ == '__main__':
    unittest.main()
