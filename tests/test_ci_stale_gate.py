"""The stale-commit gate (repo-ci-vm.yaml, stale-gate): before a VM Check
takes the VM, ask GitHub whether the run's commit is still the head of its PR
or branch. A newer head ends the Check "superseded by <sha>" with no VM work
(the poller only supersedes runs still queued); GitHub failing to answer
lets the Check go ahead, and says so."""
import json
import re
from pathlib import Path
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'
OLD, NEW = 'a' * 40, 'b' * 40


class Loader(yaml.SafeLoader):
    pass


Loader.add_constructor('tag:yaml.org,2002:value', Loader.construct_yaml_str)


def doc(name):
    return yaml.load((ENGINE / name).read_text(), Loader=Loader)


def template(file, name):
    return next(t for t in doc(file)['spec']['templates'] if t['name'] == name)


def gate(ref, answers, sha=OLD, hang=False):
    """The gate's script against a faked GitHub. answers: URL path -> (HTTP
    code, JSON body). Returns the result, what it wrote to stale, and the
    paths it asked."""
    github_sh = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']['github.sh']
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'bin').mkdir()
        (tmp / 'app').mkdir()
        (tmp / 'app' / 'token').write_text('stopgap')
        (tmp / 'answers.json').write_text(json.dumps({k: list(v) for k, v in answers.items()}))
        (tmp / 'bin' / 'curl').write_text('''#!/bin/sh
for a; do url=$a; done
while [ $# -gt 0 ]; do
  case "$1" in -o) out=$2 ;; -D) hdr=$2 ;; esac
  shift
done
path=${url#https://api.github.com}
echo "$path" >>"$STATE/asked"
: >"$hdr"
python3 -I - "$STATE/answers.json" "$path" "$out" <<'PY'
import json, sys
code, body = json.load(open(sys.argv[1])).get(sys.argv[2], [404, {"message": "Not Found"}])
open(sys.argv[3], "w").write(json.dumps(body))
print(code, end="")
PY
''')
        if hang:
            (tmp / 'bin' / 'curl').write_text('#!/bin/sh\nexec sleep 30\n')
        (tmp / 'bin' / 'curl').chmod(0o755)
        script = (template('repo-ci-vm.yaml', 'stale-gate')['script']['source']
                  .replace('/tmp/', f'{tmp}/')
                  .replace('apk add', ': apk add')
                  .replace('timeout 120', 'timeout 1')
                  .replace('. /ci-scripts/github.sh', github_sh)
                  .replace('/github-app/', f'{tmp}/app/'))
        env = {'PATH': f'{tmp}/bin:/usr/bin:/bin', 'STATE': str(tmp), 'REPO': 'o/r', 'SHA': sha, 'REF': ref}
        r = subprocess.run(['sh', '-c', script], capture_output=True, text=True, env=env)
        stale = (tmp / 'stale').read_text() if (tmp / 'stale').exists() else None
        asked = (tmp / 'asked').read_text().split() if (tmp / 'asked').exists() else []
        return r, stale, asked


class GateTests(unittest.TestCase):
    def test_pr_head_proceeds(self):
        r, stale, asked = gate('pull/7', {'/repos/o/r/pulls/7': (200, {'head': {'sha': OLD}})})
        self.assertEqual((r.returncode, stale), (0, ''))
        self.assertEqual(asked, ['/repos/o/r/pulls/7'])
        self.assertIn('still the head', r.stdout)

    def test_pr_with_a_newer_head_is_superseded_by_its_sha(self):
        r, stale, _ = gate('pull/7', {'/repos/o/r/pulls/7': (200, {'head': {'sha': NEW}})})
        self.assertEqual((r.returncode, stale), (0, 'bbbbbbb'))

    def test_branch_head_proceeds_and_a_newer_one_supersedes(self):
        r, stale, asked = gate('main', {'/repos/o/r/commits/main': (200, {'sha': OLD})})
        self.assertEqual((r.returncode, stale), (0, ''))
        self.assertEqual(asked, ['/repos/o/r/commits/main'])
        r, stale, _ = gate('release/1.2', {'/repos/o/r/commits/release/1.2': (200, {'sha': NEW})})
        self.assertEqual(stale, 'bbbbbbb')

    def test_github_failing_fails_open_and_says_so(self):
        r, stale, _ = gate('pull/7', {'/repos/o/r/pulls/7': (500, {'message': 'boom'})})
        self.assertEqual((r.returncode, stale), (0, ''))
        self.assertIn("can't say what pull/7 is; going ahead", r.stderr)

    def test_an_unusable_ref_fails_open_without_asking(self):
        r, stale, asked = gate('a b;c', {})
        self.assertEqual((r.returncode, stale, asked), (0, '', []))
        self.assertIn('going ahead', r.stderr)


    def test_a_hanging_github_ends_the_gate_early_and_fails_open(self):
        r, stale, _ = gate('pull/7', {}, hang=True)
        self.assertEqual((r.returncode, stale), (0, ''))
        self.assertIn('no answer in time; going ahead', r.stderr)

    def test_the_gate_budget_is_inside_the_pod_deadline(self):
        t = template('repo-ci-vm.yaml', 'stale-gate')
        budget = int(re.search(r'timeout (\d+) sh /tmp/gate.sh', t['script']['source'])[1])
        self.assertLess(budget, t['activeDeadlineSeconds'])


class WiringTests(unittest.TestCase):
    def steps(self):
        return {s['name']: s for group in template('repo-ci-vm.yaml', 'vm-check')['steps'] for s in group}

    def test_gate_comes_before_source_and_the_vm_work_waits_for_it(self):
        groups = [[s['name'] for s in g] for g in template('repo-ci-vm.yaml', 'vm-check')['steps']]
        self.assertEqual(groups[0], ['gate'])
        steps = self.steps()
        for name in ('source', 'run', 'report'):
            self.assertIn("'{{steps.gate.outputs.parameters.stale}}' == ''", steps[name]['when'])
        self.assertIn("!= ''", steps['report-stale']['when'])

    def test_stale_report_gives_the_new_sha_as_the_reason_and_no_exit_code(self):
        params = {p['name']: p['value'] for p in self.steps()['report-stale']['arguments']['parameters']}
        self.assertEqual(params['why'], 'superseded by {{steps.gate.outputs.parameters.stale}}')
        self.assertNotIn('rc', params)

    def test_github_report_posts_the_reason_for_a_check_that_did_not_run(self):
        script = template('ci-report.yaml', 'github')['script']['source']
        self.assertIn('"superseded by "*)', script)
        self.assertIn('set_status "$REPO" "$SHA" error "argo-ci/$CHECK"', script)


if __name__ == '__main__':
    unittest.main()
