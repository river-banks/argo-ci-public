"""The release step of a releasing VM Check (repo-ci-vm.yaml, template
release; acme/platform#1206), with GitHub faked. (platform's test of its
a public-mirror Check's release mode stays with that Check, in its Overlay.)

The step: a check that failed in its VM releases nothing; otherwise it mints
an installation token for the header's repo from the App key in the Secret,
runs the check file's release mode with it, tries exit 75 again, fails on any
other non-zero, revokes the token, and never prints it.
"""
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'
TOKEN = 'ghs_faketoken1206'


class Loader(yaml.SafeLoader):
    pass


Loader.add_constructor('tag:yaml.org,2002:value', Loader.construct_yaml_str)


def template(name):
    doc = yaml.load((ENGINE / 'repo-ci-vm.yaml').read_text(), Loader=Loader)
    return next(t for t in doc['spec']['templates'] if t['name'] == name)


def github_sh():
    return yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']['github.sh']


def tool(path, body):
    path.write_text(body)
    path.chmod(0o755)


# curl as github.sh and the step call it: the App's installation on the
# target, a token for it, and the token's revoke. Every call is logged.
FAKE_CURL = r'''#!/usr/bin/env python3
import json, os, sys
a = sys.argv[1:]
out = w = None
method = 'GET'
url = a[-1]
i = 0
while i < len(a):
    if a[i] == '-o': out = a[i + 1]; i += 1
    elif a[i] == '-w': w = a[i + 1]; i += 1
    elif a[i] == '-X': method = a[i + 1]; i += 1
    i += 1
with open(os.environ['FAKE_LOG'], 'a') as f:
    f.write(f'{method} {url}\n')
if url.endswith('/repos/owner/diagrams/installation'):
    body, code = {'id': 77}, '200'
elif url.endswith('/app/installations/77/access_tokens') and method == 'POST':
    body, code = ({'token': os.environ['FAKE_TOKEN'], 'permissions': {'contents': 'write'}}, '201') \
        if os.environ.get('FAKE_MINT', 'ok') == 'ok' else ({'message': 'no'}, '422')
elif url.endswith('/installation/token') and method == 'DELETE':
    body, code = None, '204'
else:
    body, code = {'message': 'not found'}, '404'
text = '' if body is None else json.dumps(body)
if out and out != '/dev/null':
    open(out, 'w').write(text)
elif not out:
    sys.stdout.write(text)
if w:
    sys.stdout.write(code)
sys.exit(0 if code[0] == '2' or w else 22)
'''


def run_release(rc='0', why='', exits=(0,), app=True, mint='ok', waits='0 0 0'):
    """The release template's script, its paths moved into a temp dir. The
    check file is a fake that exits each of EXITS in turn and records its
    environment. Returns (result, rc, why, check runs, curl log)."""
    script = template('release')['script']['source']
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        for d in ('bin', 'scripts', 'checks', 'app', 'out', 'src'):
            (tmp / d).mkdir()
        (tmp / 'scripts' / 'github.sh').write_text(github_sh().replace('/github-app/', f'{tmp}/app/'))
        tool(tmp / 'bin' / 'curl', FAKE_CURL)
        (tmp / 'exits').write_text(' '.join(map(str, exits)))
        (tmp / 'checks' / 'owner.playbook.public-mirror.sh').write_text(f'''
set -eu
n=$(wc -l <{tmp}/runs 2>/dev/null || echo 0)
printf '%s %s %s %s\\n' "$CI_RELEASE" "$GITHUB_TOKEN" "$TARGET" "$PWD" >>{tmp}/runs
set -- $(cat {tmp}/exits)
shift "$n" 2>/dev/null || true
exit "${{1:-0}}"
''')
        key = ''
        if app is True:
            subprocess.run(['openssl', 'genrsa', '-out', str(tmp / 'key.pem'), '2048'], check=True,
                           capture_output=True)
            key = (tmp / 'key.pem').read_text()
        body = (script.replace('/tmp/', f'{tmp}/out/').replace('/github-app/', f'{tmp}/app/')
                .replace('/ci-scripts/', f'{tmp}/scripts/').replace('/ci-checks/', f'{tmp}/checks/'))
        env = {
            'PATH': f'{tmp}/bin:' + os.environ['PATH'], 'REPO': 'owner/playbook',
            'SHA': 'a' * 40, 'REF': 'main', 'FILE': 'owner.playbook.public-mirror.sh',
            'TARGET': 'owner/diagrams', 'APP': 'ci-release-cnd-releases',
            'RC': rc, 'WHY': why, 'RELEASE_WAITS': waits, 'FAKE_LOG': str(tmp / 'curl.log'),
            'FAKE_TOKEN': TOKEN, 'FAKE_MINT': mint, 'HOME': str(tmp),
        }
        if app:
            env['APP_ID'] = '4242'
        if app is True:
            env['APP_KEY'] = key
        r = subprocess.run(['sh', '-c', body], cwd=tmp / 'src', env=env, capture_output=True, text=True)
        read = lambda p: p.read_text() if p.exists() else ''
        return (r, read(tmp / 'out' / 'rc').strip(), read(tmp / 'out' / 'why').strip(),
                read(tmp / 'runs').splitlines(), read(tmp / 'curl.log').splitlines(),
                sorted(p.name for p in (tmp / 'app').iterdir()))


class ReleaseStep(unittest.TestCase):
    def assertNoToken(self, r):
        self.assertNotIn(TOKEN, r.stdout + r.stderr)
        self.assertNotIn('PRIVATE KEY', r.stdout + r.stderr)

    def test_a_failed_check_is_passed_through_and_nothing_released(self):
        r, rc, why, runs, log, _ = run_release(rc='1', why='leak guard: EMPLOYER in README.md')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((rc, why), ('1', 'leak guard: EMPLOYER in README.md'))
        self.assertEqual(runs, [])
        self.assertEqual(log, [])

    def test_releases_with_a_token_for_the_target_alone_then_revokes_it(self):
        r, rc, why, runs, log, app = run_release(exits=(0,))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rc, '0', why)
        self.assertEqual(len(runs), 1)
        self.assertTrue(runs[0].startswith(f'1 {TOKEN} owner/diagrams '), runs)
        self.assertIn('GET https://api.github.com/repos/owner/diagrams/installation', log)
        self.assertIn('POST https://api.github.com/app/installations/77/access_tokens', log)
        self.assertEqual(log[-1], 'DELETE https://api.github.com/installation/token')
        # The key file is gone once the token is minted.
        self.assertNotIn('private-key', app)
        self.assertNoToken(r)

    def test_exit_75_is_tried_again_until_it_works(self):
        r, rc, why, runs, log, _ = run_release(exits=(75, 75, 0))
        self.assertEqual(rc, '0', why)
        self.assertEqual(len(runs), 3)
        self.assertIn('not ready yet (exit 75)', r.stdout)
        self.assertEqual(log.count('DELETE https://api.github.com/installation/token'), 1)
        self.assertNoToken(r)

    def test_exit_75_every_time_is_left_for_the_next_commit_not_failed(self):
        r, rc, why, runs, _, _ = run_release(exits=(75, 75, 75, 75, 75))
        self.assertEqual(rc, '0')
        self.assertEqual(len(runs), 4)
        self.assertIn('still not ready after 4 tries', why)

    def test_any_other_exit_fails_the_check(self):
        r, rc, why, runs, log, _ = run_release(exits=(1,))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rc, '1')
        self.assertIn('release failed (exit 1)', why)
        self.assertEqual(len(runs), 1)
        self.assertEqual(log[-1], 'DELETE https://api.github.com/installation/token')
        self.assertNoToken(r)

    def test_no_secret_yet_keeps_the_check_green_and_runs_nothing(self):
        # Before the App is made and its ExternalSecret merged there is no
        # Secret: the leak guard's pass stands, nothing is released, no
        # token is asked for.
        r, rc, why, runs, log, _ = run_release(app=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rc, '0')
        self.assertIn('no Secret ci-release-cnd-releases yet', why)
        self.assertEqual(runs, [])
        self.assertEqual(log, [])

    def test_a_half_filled_secret_fails_and_runs_nothing(self):
        r, rc, why, runs, log, _ = run_release(app='half')
        self.assertEqual(rc, '1')
        self.assertIn('no GitHub App key in Secret ci-release-cnd-releases', why)
        self.assertEqual(runs, [])
        self.assertEqual(log, [])

    def test_no_token_fails_and_runs_nothing(self):
        r, rc, why, runs, _, _ = run_release(mint='refused')
        self.assertEqual(rc, '1')
        self.assertIn('no token for owner/diagrams', why)
        self.assertEqual(runs, [])
        self.assertNoToken(r)


class ReleaseWiring(unittest.TestCase):
    """The step runs only on the header's branch, after the VM and publish,
    with the App Secret only in its own pod."""

    def test_release_runs_only_on_its_branch_and_reports_its_own_result(self):
        steps = [s for group in template('vm-publish-check')['steps'] for s in group]
        by = {s['name']: s for s in steps}
        on_branch = "'{{inputs.parameters.release}}' == '{{workflow.parameters.ref}}'"
        for name in ('release-source', 'release', 'report-release'):
            self.assertIn(on_branch, by[name]['when'], name)
            self.assertIn("'{{inputs.parameters.release}}' != ''", by[name]['when'], name)
        self.assertIn("'{{inputs.parameters.release}}' != '{{workflow.parameters.ref}}'", by['report']['when'])
        self.assertEqual(by['report-release']['arguments']['parameters'][2],
                         {'name': 'rc', 'value': '{{steps.release.outputs.parameters.rc}}'})
        order = [s['name'] for s in steps]
        self.assertLess(order.index('publish'), order.index('release'))
        self.assertLess(order.index('run'), order.index('release-source'))

    def test_release_pod_runs_as_ci_release_and_alone_holds_the_app_secret(self):
        t = template('release')
        self.assertEqual(t['serviceAccountName'], 'ci-release')
        env = {e['name']: e for e in t['script']['env']}
        self.assertEqual(env['APP_KEY']['valueFrom']['secretKeyRef']['name'], '{{inputs.parameters.app}}')
        init_env = {e['name'] for c in t['initContainers'] for e in c['env']}
        self.assertNotIn('APP_KEY', init_env)
        self.assertNotIn('SOURCE', env)
        for name in ('run-vm', 'publish', 'source'):
            text = yaml.safe_dump(template(name))
            self.assertNotIn('inputs.parameters.app', text, name)


class SingleRelease(unittest.TestCase):
    """Two commits of the release branch never release at once (#1206): a
    release run takes the one ci-release-<owner>.<repo> mutex for its whole
    publish check; anything else takes a mutex only its own run uses."""

    @staticmethod
    def lock(ref, release='main', repo='owner/diagrams', run='repo-ci-abc12', name='public-mirror'):
        text = (ENGINE / 'repo-ci.yaml').read_text()
        start = text.index('            if [ -n "$rbranch" ] && [ "$REF" = "$rbranch" ]; then')
        block = text[start:text.index('            fi\n', start) + len('            fi\n')]
        script = block + 'printf %s "$release_lock"\n'
        env = dict(os.environ, REF=ref, rbranch=release, rrepo=repo if release else '', RUN_NAME=run, name=name)
        out = subprocess.run(['sh', '-euc', script], env=env, capture_output=True, text=True, check=True)
        return out.stdout

    def test_every_release_run_of_the_branch_shares_one_lock_per_target(self):
        a = self.lock('main', run='repo-ci-aaaaa')
        b = self.lock('main', run='repo-ci-bbbbb')
        self.assertEqual(a, 'ci-release-owner.diagrams')
        self.assertEqual(a, b)
        self.assertEqual(self.lock('main', repo='Owner/Other'), 'ci-release-owner.other')

    def test_a_pull_request_or_a_check_that_only_publishes_never_waits_for_it(self):
        self.assertEqual(self.lock('pull/9', run='repo-ci-aaaaa'), 'repo-ci-aaaaa-publish-public-mirror')
        self.assertNotEqual(self.lock('pull/9', run='repo-ci-aaaaa'), self.lock('pull/9', run='repo-ci-bbbbb'))
        self.assertEqual(self.lock('main', release='', run='repo-ci-ccccc', name='images'),
                         'repo-ci-ccccc-publish-images')

    def test_the_publish_check_holds_the_lock_with_the_vm_from_gate_to_report(self):
        t = template('vm-publish-check')
        sync = t['synchronization']
        self.assertEqual([m['name'] for m in sync['mutexes']],
                         ['{{workflow.name}}-vm', '{{inputs.parameters.release_lock}}'])
        self.assertEqual(sync['semaphores'][0]['configMapKeyRef']['key'], 'vm')
        lock = next(p for p in t['inputs']['parameters'] if p['name'] == 'release_lock')
        self.assertNotIn('default', lock)  # an empty name would be one lock for every run
        # The release step itself takes no lock of its own: waiting inside the
        # check would hold the VM with no progress (janitor rule 1c).
        self.assertNotIn('synchronization', template('release'))
        vm_checks = [s for group in template('vm-checks')['steps'] for s in group]
        call = next(s for s in vm_checks if s['name'] == 'publish-check')
        self.assertIn({'name': 'release_lock', 'value': '{{item.release_lock}}'}, call['arguments']['parameters'])
        text = (ENGINE / 'repo-ci.yaml').read_text()
        self.assertIn('release_lock: $release_lock', text)


if __name__ == '__main__':
    unittest.main()
