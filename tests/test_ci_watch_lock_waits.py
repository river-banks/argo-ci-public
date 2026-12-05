"""ci-watch's argo_ci_lock_wait_seconds: how long a CI run has waited for the
route lock, the repo-ci lock or the pod quota, and which run holds it.
ArgoCILockWaitLong fires on it past 30 minutes (29 Nov 2026: one platform vm
run took the route lock, 14/14, and the pod quota, 26/26, and other repos'
runs sat Queued for 25 minutes with nobody told; #29)."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
NOW = 1792141200  # 2026-10-16T09:00:00Z


def scrape(runs, pods=()):
    """pods: (pod name, run) for each live pod."""
    script = (ROOT / 'engine/watch/ci-watch.sh').read_text()
    body = re.search(r'^PAGE=.*?^scrape\(\) \{\n.*?^\}\n', script, re.S | re.M)[0]
    live = {'items': [{'metadata': {'name': n, 'labels': {'workflows.argoproj.io/workflow': r}}} for n, r in pods]}
    with tempfile.TemporaryDirectory() as d:
        for name, doc in {'full': {'items': list(runs)}, 'live': live, 'empty': {'items': []}}.items():
            Path(d, name).write_text(json.dumps(doc))
        stub = f'''
kube() {{
  case "$*" in
    *completed%21%3Dtrue*) cat {d}/full ;;
    *status.phase%21%3DSucceeded*) cat {d}/live ;;
    *) cat {d}/empty ;;
  esac
}}
date() {{ echo {NOW}; }}
'''
        env = dict(os.environ, NAMESPACE='argo-ci', RUN_TEMPLATES='repo-ci repo-ci-vm', LIMITS='',
                   STATE=str(Path(d, 'idle.json')), LAST_OK=str(Path(d, 'last-ok.json')), SVC_STATE=str(Path(d, 'svc.json')),
                   CRON_COMPONENTS='github-poller=poller ci-janitor=janitor', API='https://api', SA=d)
        Path(d, 'token').write_text('t')
        out = subprocess.run(['sh', '-c', stub + body + 'scrape'], env=env, text=True,
                             capture_output=True, check=True).stdout
    return {line.rsplit(' ', 1)[0]: line.rsplit(' ', 1)[1] for line in out.splitlines()
            if line.startswith('argo_ci_lock_wait_seconds{')}


def run(name, template='repo-ci-vm', phase='Running', made='2026-10-16T08:00:00Z', message=None,
        nodes=None, holding=()):
    """holding: (ci-limits key, [holder ids])."""
    status = {'nodes': nodes or {}}
    if message:
        status['message'] = message
    if holding:
        status['synchronization'] = {'semaphore': {'holding': [
            {'semaphore': f'argo-ci/ConfigMap/ci-limits/{k}', 'holders': list(h)} for k, h in holding]}}
    labels = {'workflows.argoproj.io/phase': phase} if phase else {}
    return {'metadata': {'name': name, 'creationTimestamp': made, 'labels': labels},
            'spec': {'workflowTemplateRef': {'name': template}}, 'status': status}


def waiting(lock, since):
    return {'phase': 'Pending', 'startedAt': since,
            'message': f'Waiting for argo-ci/ConfigMap/ci-limits/{lock} lock. Lock status: 0/14'}


def series(lock, run_='', holder=''):
    return f'argo_ci_lock_wait_seconds{{lock="{lock}",run="{run_}",holder="{holder}"}}'


# The platform vm run holds 12 route slots, the other two are worker's;
# a third worker check has waited since 08:20 for the route lock.
PLATFORM = run('ci-platform-576419c68d83-vm', holding=[('route', [f'argo-ci/ci-platform-576419c68d83-vm/n{i}' for i in range(12)])])
WORKER = run('ci-worker-209-vm', holding=[('route', ['argo-ci/ci-worker-209-vm/a', 'argo-ci/ci-worker-209-vm/b'])],
             nodes={'c': waiting('route', '2026-10-16T08:20:00Z')})


class LockWaitTests(unittest.TestCase):
    def test_route_wait_names_the_run_holding_the_most(self):
        m = scrape([PLATFORM, WORKER])
        self.assertEqual(m[series('route', 'ci-worker-209-vm', 'ci-platform-576419c68d83-vm')], str(40 * 60))

    def test_nobody_waiting_reads_zero_for_each_watched_lock(self):
        m = scrape([run('ci-a-vm', holding=[('route', ['argo-ci/ci-a-vm/n'])])])
        self.assertEqual(m, {series('route'): '0', series('repo-ci'): '0', series('quota'): '0'})

    def test_a_run_waiting_for_a_run_slot_counts_from_when_it_was_made(self):
        # A whole run waits for repo-ci with the message on the run (Pending, no phase label yet).
        queued = run('ci-worker-213', template='repo-ci', phase=None, made='2026-10-16T08:25:00Z',
                     message='Waiting for argo-ci/ConfigMap/ci-limits/repo-ci lock. Lock status: 0/2')
        busy = run('ci-platform-1', template='repo-ci', holding=[('repo-ci', ['argo-ci/ci-platform-1'])])
        m = scrape([queued, busy])
        self.assertEqual(m[series('repo-ci', 'ci-worker-213', 'ci-platform-1')], str(35 * 60))

    def test_the_longest_waiter_is_named(self):
        other = run('ci-x-vm', nodes={'w': waiting('route', '2026-10-16T08:50:00Z')})
        m = scrape([PLATFORM, WORKER, other])
        self.assertIn(series('route', 'ci-worker-209-vm', 'ci-platform-576419c68d83-vm'), m)
        self.assertEqual(len([k for k in m if 'lock="route"' in k]), 1)

    def test_pod_quota_wait_names_the_run_with_most_pods(self):
        refused = run('ci-worker-209-vm', nodes={'p': {
            'phase': 'Pending', 'startedAt': '2026-10-16T08:29:00Z',
            'message': 'pods "ci-worker-209-vm-run-sandbox-1" is forbidden: exceeded quota: argo-ci, '
                       'requested: pods=1, used: pods=26, limited: pods=26'}})
        pods = [(f'dl-{i}', 'ci-platform-576419c68d83-vm') for i in range(15)] + [('w-1', 'ci-worker-209-vm')]
        m = scrape([PLATFORM, refused], pods)
        self.assertEqual(m[series('quota', 'ci-worker-209-vm', 'ci-platform-576419c68d83-vm')], str(31 * 60))

    def test_waiting_behind_its_own_repo_share_is_not_counted(self):
        # route-share's mutex: the repo waits behind its own cap, nobody else.
        own = run('ci-platform-2-vm', nodes={'s': {
            'phase': 'Pending', 'startedAt': '2026-10-16T08:00:00Z',
            'message': 'Waiting for argo-ci/Mutex/route.acme.platform.3 lock. Lock status: 0/1'}})
        m = scrape([PLATFORM, own])
        self.assertEqual(m[series('route')], '0')

    def test_finished_steps_are_not_waiting(self):
        done = run('ci-y-vm', nodes={'d': {**waiting('route', '2026-10-16T07:00:00Z'), 'phase': 'Succeeded'}})
        self.assertEqual(scrape([done])[series('route')], '0')


if __name__ == '__main__':
    unittest.main()
