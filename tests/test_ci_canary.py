"""The Canary's Status (argo-ci/canary) never counts as CI having started a
commit: github.sh's ci_statuses, which the poller and ci-rerun read, leaves it
out, and the Canary's own report script is the only thing that posts it."""
from pathlib import Path
import json
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'engine/scripts.yaml'
CANARY = ROOT / 'engine/components/canary/canary.yaml'

FAKE_CURL = r'''#!/bin/sh
while [ $# -gt 0 ]; do
  case "$1" in -D) h=$2; shift ;; -o) b=$2; shift ;; esac
  shift
done
: > "$h"; cp "$STATE/body" "$b"; printf 200
'''


def status(context, state='success', login='ci-bot'):
    return {'context': context, 'state': state, 'creator': {'login': login}}


def ci_statuses(statuses, login='ci-bot'):
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'curl').write_text(FAKE_CURL)
        (tmp / 'curl').chmod(0o755)
        (tmp / 'body').write_text(json.dumps(statuses))
        script = yaml.safe_load(SCRIPTS.read_text())['data']['github.sh']
        script += f'\nTOKEN=t\nci_statuses o/r abc {login}\n'
        r = subprocess.run(['sh', '-c', script], capture_output=True, text=True,
                           env={'PATH': f'{tmp}:/usr/bin:/bin', 'STATE': str(tmp)})
        assert r.returncode == 0, r.stderr
        return [s['context'] for s in json.loads(r.stdout)]


class CanaryStatusTests(unittest.TestCase):
    def test_the_canary_status_is_not_a_run_status(self):
        got = ci_statuses([status('argo-ci/canary'), status('argo-ci/all', 'pending'), status('argo-ci/gitleaks')])
        self.assertEqual(got, ['argo-ci/all', 'argo-ci/gitleaks'])

    def test_a_commit_with_only_the_canary_status_has_no_ci_statuses(self):
        self.assertEqual(ci_statuses([status('argo-ci/canary')]), [])

    def test_the_prefix_form_repo_ci_uses_leaves_it_out_too(self):
        # repo-ci.yaml asks for the prefix "argo-ci" with no slash.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'curl').write_text(FAKE_CURL)
            (tmp / 'curl').chmod(0o755)
            (tmp / 'body').write_text(json.dumps([status('argo-ci/canary'), status('argo-ci/all')]))
            script = yaml.safe_load(SCRIPTS.read_text())['data']['github.sh']
            script += '\nTOKEN=t\nci_statuses o/r abc ci-bot argo-ci\n'
            r = subprocess.run(['sh', '-c', script], capture_output=True, text=True,
                               env={'PATH': f'{tmp}:/usr/bin:/bin', 'STATE': str(tmp)})
            self.assertEqual([s['context'] for s in json.loads(r.stdout)], ['argo-ci/all'])


def report_script():
    docs = [d for d in yaml.safe_load_all(CANARY.read_text()) if d]
    cron = next(d for d in docs if d['kind'] == 'CronWorkflow')
    tpl = next(t for t in cron['spec']['workflowSpec']['templates'] if t['name'] == 'report')
    return tpl['script']['source']


def run_report(run, failures='[]', seconds='12.4', sha='a' * 40):
    """Runs the report step's script with a fake github.sh that records the Status."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        scripts = tmp / 'ci-scripts'
        scripts.mkdir()
        (scripts / 'github.sh').write_text(
            'installation_token() { echo tok; }\n'
            'gh_api() { echo \'{"sha":"\'$(printf "%040d" 0 | tr 0 b)\'"}\'; }\n'
            'set_status() { printf "%s|%s|%s|%s|%s\\n" "$1" "$2" "$3" "$4" "$5" >> "$OUT"; }\n')
        src = report_script().replace('/ci-scripts/github.sh', str(scripts / 'github.sh'))
        r = subprocess.run(['sh', '-c', src], capture_output=True, text=True, env={
            'PATH': '/usr/bin:/bin', 'OUT': str(tmp / 'out'), 'REPO': 'o/r', 'BRANCH': 'main', 'SHA': sha,
            'RUN': run, 'FAILURES': failures, 'SECONDS_TAKEN': seconds, 'TARGET_URL': 'http://x'})
        out = (tmp / 'out').read_text().splitlines() if (tmp / 'out').exists() else []
        return r, out


class ReportTests(unittest.TestCase):
    def test_a_passing_canary_posts_success_on_the_commit_it_cloned(self):
        r, out = run_report('Succeeded')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(out, ['o/r|' + 'a' * 40 + '|success|argo-ci/canary|Canary passed: cloned and checked aaaaaaa in 12s'])

    def test_a_failed_canary_says_which_step_broke_and_why(self):
        failures = json.dumps([{'displayName': 'clone', 'message': 'Error (exit code 1)'}])
        r, out = run_report('Failed', failures)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(out, ['o/r|' + 'a' * 40 + '|failure|argo-ci/canary|Canary failed at clone: Error (exit code 1)'])

    def test_an_errored_canary_posts_error(self):
        r, out = run_report('Error', '[]')
        self.assertTrue(out[0].split('|')[2] == 'error' and 'Canary failed at' in out[0], out)

    def test_it_looks_the_head_up_when_the_clone_never_found_one(self):
        r, out = run_report('Failed', '[]', sha='{{workflow.outputs.parameters.sha}}')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(out[0].startswith('o/r|' + 'b' * 40 + '|failure|argo-ci/canary|'), out)

    def test_the_description_fits_a_status(self):
        failures = json.dumps([{'displayName': 'check', 'message': 'x' * 400}])
        r, out = run_report('Failed', failures)
        self.assertLessEqual(len(out[0].split('|', 4)[4]), 140)

    def test_it_posts_no_other_context(self):
        for run in ('Succeeded', 'Failed', 'Error'):
            r, out = run_report(run)
            self.assertEqual({line.split('|')[3] for line in out}, {'argo-ci/canary'})


if __name__ == '__main__':
    unittest.main()
