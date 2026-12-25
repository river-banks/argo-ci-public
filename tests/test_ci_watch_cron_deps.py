"""ci-watch publishes what the poller and the janitor recorded (health
signals #476, ticket #483): argo_ci_dependency_up for each (component,
dependency) from the latest finished run of the component's CronWorkflow,
and the time of the last succeeded run.

The scrape runs for real against a stub Kubernetes API that serves the
finished runs of the two CronWorkflows.
"""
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
    import datetime
    return datetime.datetime.fromtimestamp(NOW - seconds_ago, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def cron_run(cron, phase, ended, deps=None, node='find'):
    nodes = {}
    if deps is not None:
        nodes[node] = {'type': 'Pod', 'finishedAt': stamp(ended),
                       'outputs': {'parameters': [{'name': 'deps', 'value': json.dumps(deps)}]}}
    return {'metadata': {'name': f'{cron}-{ended}', 'labels': {'workflows.argoproj.io/cron-workflow': cron,
                                                               'workflows.argoproj.io/completed': 'true'}},
            'status': {'phase': phase, 'finishedAt': stamp(ended), 'nodes': nodes}}


def scrape(cron_runs=(), last_ok=None, env_extra=None):
    """Returns (series by line, last-ok file after, raw output)."""
    script = (ROOT / 'engine/watch/ci-watch.sh').read_text()
    body = re.search(r'^PAGE=.*?^scrape\(\) \{\n.*?^\}\n', script, re.S | re.M)[0]
    with tempfile.TemporaryDirectory() as d:
        Path(d, 'cron').write_text(json.dumps({'items': list(cron_runs)}))
        Path(d, 'empty').write_text(json.dumps({'items': []}))
        last = Path(d, 'last-ok.json')
        if last_ok is not None:
            last.write_text(json.dumps(last_ok))
        stub = f'''
kube() {{
  case "$*" in
    *cron-workflow*) cat {d}/cron ;;
    *) cat {d}/empty ;;
  esac
}}
date() {{ echo {NOW}; }}
'''
        env = dict(os.environ, NAMESPACE='argo-ci', RUN_TEMPLATES='repo-ci repo-ci-vm', LIMITS='',
                   STATE=str(Path(d, 'idle.json')), LAST_OK=str(last), SVC_STATE=str(Path(d, 'svc.json')), DONE_STATE=str(Path(d, 'done.json')), API='https://api',
                   CRON_COMPONENTS='github-poller=poller ci-janitor=janitor', **(env_extra or {}))
        out = subprocess.run(['sh', '-c', stub + body + 'scrape'], env=env, text=True,
                             capture_output=True, check=True).stdout
        after = json.loads(last.read_text())
    return [line for line in out.splitlines() if not line.startswith('#')], after, out


def dep_lines(lines):
    return sorted(line for line in lines if line.startswith('argo_ci_dependency_up'))


class CronDependencyTests(unittest.TestCase):
    def test_each_dependency_of_a_finished_run_is_one_series(self):
        lines, _, _ = scrape([
            cron_run('github-poller', 'Succeeded', 100, {'github-api': 'ok', 'github-token-mint': 'ok', 'kubernetes-api': 'ok'}),
            cron_run('ci-janitor', 'Succeeded', 200, {'kubernetes-api': 'ok'})])
        self.assertEqual(dep_lines(lines), [
            'argo_ci_dependency_up{component="janitor",dependency="kubernetes-api",reason="ok"} 1',
            'argo_ci_dependency_up{component="poller",dependency="github-api",reason="ok"} 1',
            'argo_ci_dependency_up{component="poller",dependency="github-token-mint",reason="ok"} 1',
            'argo_ci_dependency_up{component="poller",dependency="kubernetes-api",reason="ok"} 1'])

    def test_an_expired_ci_app_key_shows_the_401_in_the_next_cycle(self):
        lines, _, _ = scrape([cron_run('github-poller', 'Failed', 30,
                                       {'github-token-mint': 'unauthorized_401', 'kubernetes-api': 'ok'})])
        self.assertIn('argo_ci_dependency_up{component="poller",dependency="github-token-mint",reason="unauthorized_401"} 0', lines)

    def test_every_reason_is_carried_with_value_zero(self):
        for reason in ['timeout', 'dns', 'tls', 'unauthorized_401', 'forbidden_403', 'not_found_404',
                       'admission_denied', 'server_5xx', 'other']:
            with self.subTest(reason=reason):
                lines, _, _ = scrape([cron_run('ci-janitor', 'Failed', 30, {'kubernetes-api': reason})])
                self.assertEqual(dep_lines(lines), [f'argo_ci_dependency_up{{component="janitor",dependency="kubernetes-api",reason="{reason}"}} 0'])

    def test_only_the_latest_finished_run_counts(self):
        lines, _, _ = scrape([
            cron_run('github-poller', 'Failed', 500, {'github-api': 'server_5xx'}),
            cron_run('github-poller', 'Succeeded', 60, {'github-api': 'ok'}),
            cron_run('github-poller', 'Failed', 900, {'github-api': 'dns'})])
        self.assertEqual(dep_lines(lines), ['argo_ci_dependency_up{component="poller",dependency="github-api",reason="ok"} 1'])

    def test_the_latest_attempt_of_a_retried_step_counts(self):
        run = cron_run('github-poller', 'Succeeded', 60, {'github-api': 'ok'}, node='find(1)')
        run['status']['nodes']['find(0)'] = {'type': 'Pod', 'finishedAt': stamp(300), 'outputs': {
            'parameters': [{'name': 'deps', 'value': json.dumps({'github-api': 'timeout'})}]}}
        lines, _, _ = scrape([run])
        self.assertEqual(dep_lines(lines), ['argo_ci_dependency_up{component="poller",dependency="github-api",reason="ok"} 1'])

    def test_a_cron_with_no_finished_run_has_no_series(self):
        # The absent alert (ArgoCISignalMissing) is what says so.
        lines, after, _ = scrape([])
        self.assertEqual(dep_lines(lines), [])
        self.assertFalse([line for line in lines if line.startswith('argo_ci_cron_last_success')])
        self.assertEqual(after, {})

    def test_a_run_that_recorded_nothing_has_no_dependency_series(self):
        lines, _, _ = scrape([cron_run('github-poller', 'Failed', 60, None)])
        self.assertEqual(dep_lines(lines), [])

    def test_other_crons_are_not_components(self):
        lines, _, _ = scrape([cron_run('weekly-review', 'Succeeded', 60, {'kubernetes-api': 'ok'})])
        self.assertEqual(dep_lines(lines), [])
        self.assertFalse([line for line in lines if line.startswith('argo_ci_cron_last_success')])


class CallsLeftTests(unittest.TestCase):
    """What each loop's newest run saw left of an installation's hourly calls (#54)."""

    def loop(self, cron, ended, left):
        run = cron_run(cron, 'Succeeded', ended, {})
        run['status']['nodes']['find']['outputs']['parameters'].append({'name': 'calls-left', 'value': json.dumps(left)})
        return run

    def test_each_loop_and_installation_is_one_series_from_the_newest_run(self):
        lines, _, _ = scrape([self.loop('github-poller', 300, {'acme': 0.9}), self.loop('github-poller', 60, {'acme': 0.05, 'other': 0.8}),
                              self.loop('ci-rerun', 100, {'acme': 0.2}), self.loop('ci-verbs', 4000, {'acme': 0})])
        self.assertEqual(sorted(x for x in lines if x.startswith('argo_ci_github_calls_left_ratio')), [
            'argo_ci_github_calls_left_ratio{loop="ci-rerun",installation="acme"} 0.2',
            'argo_ci_github_calls_left_ratio{loop="github-poller",installation="acme"} 0.05',
            'argo_ci_github_calls_left_ratio{loop="github-poller",installation="other"} 0.8'])


class LastSuccessTests(unittest.TestCase):
    def test_the_time_of_the_latest_succeeded_run_is_published(self):
        lines, after, _ = scrape([cron_run('github-poller', 'Succeeded', 200, {}), cron_run('github-poller', 'Succeeded', 80, {}),
                                  cron_run('ci-janitor', 'Failed', 20, {})])
        self.assertIn(f'argo_ci_cron_last_success_timestamp_seconds{{cron="github-poller"}} {NOW - 80}', lines)
        self.assertFalse([line for line in lines if 'last_success' in line and 'ci-janitor' in line])
        self.assertEqual(after, {'github-poller': NOW - 80})

    def test_a_poller_that_fails_every_run_keeps_its_old_last_success(self):
        # Argo deletes a succeeded run after ten minutes. The poller has
        # failed since, so the last success is old and ArgoCIComponentStale fires.
        lines, after, _ = scrape([cron_run('github-poller', 'Failed', 30, {'github-token-mint': 'unauthorized_401'})],
                                 last_ok={'github-poller': NOW - 3600})
        self.assertIn(f'argo_ci_cron_last_success_timestamp_seconds{{cron="github-poller"}} {NOW - 3600}', lines)
        self.assertEqual(after, {'github-poller': NOW - 3600})

    def test_a_retained_success_counts_even_when_a_later_run_failed(self):
        lines, after, _ = scrape([cron_run('github-poller', 'Succeeded', 200, {}),
                                  cron_run('github-poller', 'Failed', 30, {'github-api': 'unauthorized_401'})])
        self.assertIn(f'argo_ci_cron_last_success_timestamp_seconds{{cron="github-poller"}} {NOW - 200}', lines)
        self.assertEqual(after, {'github-poller': NOW - 200})
        self.assertIn('argo_ci_dependency_up{component="poller",dependency="github-api",reason="unauthorized_401"} 0', lines)

    def test_a_new_success_replaces_the_old_one_and_never_goes_back(self):
        _, after, _ = scrape([cron_run('github-poller', 'Succeeded', 60, {})], last_ok={'github-poller': NOW - 3600})
        self.assertEqual(after, {'github-poller': NOW - 60})
        _, after, _ = scrape([cron_run('github-poller', 'Succeeded', 900, {})], last_ok={'github-poller': NOW - 60})
        self.assertEqual(after, {'github-poller': NOW - 60})


class WholeFileTests(unittest.TestCase):
    """The loop's file: one HELP and TYPE per metric, the dependency family in one block."""

    def test_the_dependency_family_is_one_block_with_one_header(self):
        script = (ROOT / 'engine/watch/ci-watch.sh').read_text()
        emit = re.search(r'^emit\(\) \{\n.*?^\}\n', script, re.S | re.M)[0]
        good = '\n'.join(['# HELP argo_ci_runs x', '# TYPE argo_ci_runs gauge', 'argo_ci_runs{phase="Pending"} 0',
                          'argo_ci_dependency_up{component="poller",dependency="github-api",reason="ok"} 1',
                          'argo_ci_watch_updated_timestamp_seconds 5'])
        lib = ROOT / 'engine/watch/dep-reason.sh'
        out = subprocess.run(['sh', '-c', f'. {lib}\n{emit}\nemit "$GOOD" ok'], env=dict(os.environ, GOOD=good),
                             text=True, capture_output=True, check=True).stdout.splitlines()
        self.assertEqual(sum(1 for line in out if line.startswith('# TYPE argo_ci_dependency_up')), 1)
        deps = [i for i, line in enumerate(out) if line.startswith('argo_ci_dependency_up')]
        self.assertEqual(deps, list(range(deps[0], deps[0] + 2)))
        self.assertIn('argo_ci_dependency_up{component="ci-watch",dependency="kubernetes-api",reason="ok"} 1', out)
        self.assertIn('argo_ci_dependency_up{component="poller",dependency="github-api",reason="ok"} 1', out)


if __name__ == '__main__':
    unittest.main()
