"""ci-watch publishes what the Pull Lane router and status reporting recorded
(health signals #476, ticket #486): argo_ci_dependency_up for each (component,
dependency) from the `deps` output of the latest finished route step and of the
exit handler's finish step, and the time status reporting last posted.

The scrape runs for real against a stub Kubernetes API that serves workflows.
"""
import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
NOW = 1792141200  # 2026-10-16T09:00:00Z


def stamp(seconds_ago):
    return datetime.datetime.fromtimestamp(NOW - seconds_ago, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def pod(display, phase, ended, deps=None, inputs=None):
    node = {'type': 'Pod', 'displayName': display, 'phase': phase, 'finishedAt': stamp(ended)}
    if deps is not None:
        node['outputs'] = {'parameters': [{'name': 'deps', 'value': json.dumps(deps)}]}
    if inputs is not None:
        node['inputs'] = {'parameters': [{'name': k, 'value': v} for k, v in inputs.items()]}
    return node


def workflow(name, *nodes, template='repo-ci-vm'):
    return {'metadata': {'name': name, 'labels': {'argo-ci/parent': 'x', 'workflows.argoproj.io/completed': 'true'}},
            'spec': {'workflowTemplateRef': {'name': template}},
            'status': {'phase': 'Succeeded', 'finishedAt': stamp(0),
                       'nodes': {f'n{i}': n for i, n in enumerate(nodes)}}}


def finish(phase, ended, deps=None, action='finish'):
    return pod('finish', phase, ended, deps, {'action': action})


def scrape(done=(), svc_state=None):
    """Returns (lines, state file after)."""
    script = (ROOT / 'engine/watch/ci-watch.sh').read_text()
    body = re.search(r'^PAGE=.*?^scrape\(\) \{\n.*?^\}\n', script, re.S | re.M)[0]
    with tempfile.TemporaryDirectory() as d:
        Path(d, 'done').write_text(json.dumps({'items': list(done)}))
        Path(d, 'empty').write_text(json.dumps({'items': []}))
        state = Path(d, 'svc.json')
        if svc_state is not None:
            state.write_text(json.dumps(svc_state))
        stub = f'''
kube() {{
  case "$*" in
    *workflow-template*|*argo-ci%2Fparent*) cat {d}/done ;;
    *) cat {d}/empty ;;
  esac
}}
date() {{ echo {NOW}; }}
'''
        env = dict(os.environ, NAMESPACE='argo-ci', RUN_TEMPLATES='repo-ci repo-ci-vm', LIMITS='',
                   STATE=str(Path(d, 'idle.json')), LAST_OK=str(Path(d, 'last-ok.json')),
                   SVC_STATE=str(state), DONE_STATE=str(Path(d, 'done.json')), API='https://api',
                   CRON_COMPONENTS='github-poller=poller ci-janitor=janitor')
        out = subprocess.run(['sh', '-c', stub + body + 'scrape'], env=env, text=True,
                             capture_output=True, check=True).stdout
        after = json.loads(state.read_text())
    return [line for line in out.splitlines() if not line.startswith('#')], after


def deps(lines):
    return sorted(line for line in lines if line.startswith('argo_ci_dependency_up'))


def posted(lines):
    return [line for line in lines if line.startswith('argo_ci_status_post_last_success')]


class ServiceDependencyTests(unittest.TestCase):
    def test_a_403_posting_the_status_is_named_and_the_post_is_not_counted(self):
        lines, _ = scrape([workflow('run-1', finish('Failed', 60, {'github-api': 'forbidden_403', 'github-token-mint': 'ok'}))])
        self.assertEqual(deps(lines), [
            'argo_ci_dependency_up{component="status-reporting",dependency="github-api",reason="forbidden_403"} 0',
            'argo_ci_dependency_up{component="status-reporting",dependency="github-token-mint",reason="ok"} 1'])
        self.assertEqual(posted(lines), [])

    def test_a_finish_step_that_succeeded_is_the_last_post(self):
        lines, _ = scrape([workflow('run-1', finish('Failed', 300, {'github-api': 'server_5xx'}),
                                    finish('Succeeded', 120, {'github-api': 'ok'}))])
        self.assertIn('argo_ci_dependency_up{component="status-reporting",dependency="github-api",reason="ok"} 1', lines)
        self.assertEqual(posted(lines), [f'argo_ci_status_post_last_success_timestamp_seconds {NOW - 120}'])

    def test_only_the_exit_handler_counts_not_the_other_report_steps(self):
        lines, _ = scrape([workflow('run-1', finish('Succeeded', 10, {'github-api': 'unauthorized_401'}, action='report'))])
        self.assertEqual(deps(lines), [])
        self.assertEqual(posted(lines), [])

    def test_a_router_admission_denial_is_named(self):
        lines, _ = scrape([workflow('vm-1', pod('route(0)', 'Succeeded', 30, {'kubernetes-api': 'admission_denied'}))])
        self.assertEqual(deps(lines), [
            'argo_ci_dependency_up{component="router",dependency="kubernetes-api",reason="admission_denied"} 0'])

    def test_the_latest_run_wins(self):
        lines, _ = scrape([workflow('vm-1', pod('route', 'Succeeded', 500, {'kubernetes-api': 'admission_denied'})),
                           workflow('vm-2', pod('route', 'Succeeded', 50, {'kubernetes-api': 'ok'}))])
        self.assertEqual(deps(lines), ['argo_ci_dependency_up{component="router",dependency="kubernetes-api",reason="ok"} 1'])

    def test_runs_whose_steps_never_wrote_deps_give_no_series(self):
        lines, state = scrape([workflow('vm-1', pod('route', 'Failed', 30), finish('Failed', 20))])
        self.assertEqual(deps(lines), [])
        self.assertEqual(posted(lines), [])
        self.assertEqual(state, {})

    def test_no_runs_at_all_give_no_series(self):
        lines, _ = scrape([])
        self.assertEqual(deps(lines), [])

    def test_the_last_answer_is_kept_after_argo_deletes_the_runs(self):
        _, state = scrape([workflow('run-1', finish('Succeeded', 100, {'github-api': 'ok'}))])
        lines, _ = scrape([], svc_state=state)
        self.assertEqual(deps(lines), ['argo_ci_dependency_up{component="status-reporting",dependency="github-api",reason="ok"} 1'])
        self.assertEqual(posted(lines), [f'argo_ci_status_post_last_success_timestamp_seconds {NOW - 100}'])


if __name__ == '__main__':
    unittest.main()
