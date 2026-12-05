"""ci-watch's argo_ci_vm_holder_quiet_seconds: how long the run holding the VM
(ci-limits/vm) has made no progress, read as ci-janitor's rule 1c reads it: no
step under the holder started or ended, and its running pods wrote no log
line. ArgoCIVMHolderStuck fires on it (29 Nov 2026: one hung VM held the only
slot for hours with nobody told)."""
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
NOW = 1792141200  # 2026-10-16T09:00:00Z


def scrape(runs, pods=(), logs=None, pod_list_fails=False):
    """pods: (name, run, node id); logs: pod -> log text (Kubernetes'
    timestamps on), absent: the log can't be read."""
    script = (ROOT / 'engine/watch/ci-watch.sh').read_text()
    body = re.search(r'^PAGE=.*?^scrape\(\) \{\n.*?^\}\n', script, re.S | re.M)[0]
    running = {'items': [{'metadata': {'name': n, 'labels': {'workflows.argoproj.io/workflow': r},
                                       'annotations': {'workflows.argoproj.io/node-id': i}},
                          'status': {'phase': 'Running'}} for n, r, i in pods]}
    with tempfile.TemporaryDirectory() as d:
        for name, doc in {'full': {'items': list(runs)}, 'running': running, 'empty': {'items': []}}.items():
            Path(d, name).write_text(json.dumps(doc))
        for pod, text in (logs or {}).items():
            Path(d, 'log-' + pod).write_text(text)
        stub = f'''
kube() {{
  case "$*" in
    *completed%21%3Dtrue*) cat {d}/full ;;
    *status.phase%3DRunning*) {'return 1' if pod_list_fails else f'cat {d}/running'} ;;
    *) cat {d}/empty ;;
  esac
}}
curl() {{
  for a in "$@"; do case "$a" in */log\\?*) p=${{a%/log\\?*}}; p=${{p##*/}} ;; esac; done
  [ -f "{d}/log-$p" ] && tail -n 1 "{d}/log-$p" || return 22
}}
date() {{ echo {NOW}; }}
'''
        env = dict(os.environ, NAMESPACE='argo-ci', RUN_TEMPLATES='repo-ci repo-ci-vm', LIMITS='',
                   STATE=str(Path(d, 'idle.json')), LAST_OK=str(Path(d, 'last-ok.json')), SVC_STATE=str(Path(d, 'svc.json')),
                   CRON_COMPONENTS='github-poller=poller ci-janitor=janitor', API='https://api', SA=d)
        Path(d, 'token').write_text('t')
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


# The holder chk got the VM; its source step ended at 08:20 and its VM pod
# started at 08:25. A sandbox check beside it (sbx) is busy, but is not the VM.
NODES = {'chk': {'phase': 'Running', 'startedAt': '2026-10-16T08:10:00Z', 'children': ['src', 'vm']},
         'src': {'displayName': 'source', 'type': 'Pod', 'phase': 'Succeeded', 'startedAt': '2026-10-16T08:11:00Z', 'finishedAt': '2026-10-16T08:20:00Z'},
         'vm': {'displayName': 'run', 'type': 'Pod', 'phase': 'Running', 'startedAt': '2026-10-16T08:25:00Z'},
         'sbx': {'displayName': 'sandbox', 'type': 'Pod', 'phase': 'Running', 'startedAt': '2026-10-16T08:59:00Z'}}
PODS = [('ci-x-vm-run-vm-1', 'ci-x-vm', 'vm'), ('ci-x-vm-sandbox-1', 'ci-x-vm', 'sbx')]
SBX_LOG = {'ci-x-vm-sandbox-1': '2026-10-16T08:59:59.1Z busy\n'}


class VMHolderQuietTests(unittest.TestCase):
    def test_holder_silent_since_its_last_step(self):
        m = scrape([vm_run('ci-x-vm', NODES, ['argo-ci/ci-x-vm/chk'])], PODS,
                   {**SBX_LOG, 'ci-x-vm-run-vm-1': '2026-10-16T08:25:30.123456789Z boot\n2026-10-16T08:30:00.5Z [ 3.2] ci-vm-run[7]: go\n'})
        self.assertEqual(m['argo_ci_vm_holder_quiet_seconds'], str(30 * 60))

    def test_holder_still_logging_is_not_quiet(self):
        m = scrape([vm_run('ci-x-vm', NODES, ['argo-ci/ci-x-vm/chk'])], PODS,
                   {**SBX_LOG, 'ci-x-vm-run-vm-1': '2026-10-16T08:58:00.1Z still going\n'})
        self.assertEqual(m['argo_ci_vm_holder_quiet_seconds'], '120')

    def test_holder_with_no_log_line_counts_from_its_last_step(self):
        m = scrape([vm_run('ci-x-vm', NODES, ['argo-ci/ci-x-vm/chk'])], PODS,
                   {**SBX_LOG, 'ci-x-vm-run-vm-1': ''})
        self.assertEqual(m['argo_ci_vm_holder_quiet_seconds'], str(35 * 60))

    def test_unreadable_log_counts_as_progress(self):
        m = scrape([vm_run('ci-x-vm', NODES, ['argo-ci/ci-x-vm/chk'])], PODS, SBX_LOG)
        self.assertEqual(m['argo_ci_vm_holder_quiet_seconds'], '0')

    def test_failed_pod_list_fails_the_read(self):
        # Codex on #27: never a quiet holder judged on its steps alone; the
        # read fails and the last good metrics stay.
        with self.assertRaises(subprocess.CalledProcessError):
            scrape([vm_run('ci-x-vm', NODES, ['argo-ci/ci-x-vm/chk'])], PODS, SBX_LOG, pod_list_fails=True)

    def test_no_holder_is_zero(self):
        m = scrape([vm_run('ci-x-vm', NODES)], PODS, SBX_LOG)
        self.assertEqual(m['argo_ci_vm_holder_quiet_seconds'], '0')


if __name__ == '__main__':
    unittest.main()
