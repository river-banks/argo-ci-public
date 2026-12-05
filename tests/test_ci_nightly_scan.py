"""The Nightly Scan (engine/nightly-scan.yaml, #828): every Watched Repo's
default branch gets each org Check marked `# argo-ci nightly: yes`, with the
whole history, and the Check never sees the App's key.

nightly-list.sh and nightly-clone.sh (scripts.yaml) run for real against the
fake github.sh and a local git repo; the CronWorkflow's shape is read from
the Engine's YAML.
"""
from pathlib import Path
import json
import os
import shlex
import subprocess
import tempfile
import unittest

import yaml

import github_sh_fake

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'
SCRIPTS = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']
GITLEAKS = 'registry.example.org/cache/zricethezav/gitleaks:v8.30.1@sha256:' + 'c' * 64
REPOS = ['o/has-gitleaks', 'o/no-checks', 'p/dotted.name']


def checks(d, files):
    d.mkdir(exist_ok=True)
    for name, text in files.items():
        (d / name).write_text(text)
    return d


def byte_size(text, units):
    """'2GiB' with Go's units, or '3Gi' with Kubernetes' units, in bytes."""
    for unit, size in sorted(units.items(), key=lambda u: -len(u[0])):
        if text.endswith(unit) and text[:-len(unit)].isdigit():
            return int(text[:-len(unit)]) * size
    raise ValueError(f'not a size in {sorted(units)}: {text!r}')


class NightlyList(unittest.TestCase):
    def run_list(self, files, found=0, mirror=''):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            lib = tmp / 'github.sh'
            lib.write_text(github_sh_fake.library('false'))
            src = SCRIPTS['nightly-list.sh'].replace('. /ci-scripts/github.sh', '. ' + shlex.quote(str(lib)))
            out = tmp / 'scans.json'
            r = subprocess.run(['sh'], input=src, capture_output=True, text=True, env={
                'PATH': os.environ['PATH'], 'CI_CHECKS': str(checks(tmp / 'ci-checks', files)),
                'SCANS_OUT': str(out), 'IMAGE_MIRROR': mirror,
                **github_sh_fake.env(tmp / 'posts', repos=' '.join(REPOS), found=found)})
            return r, (json.loads(out.read_text()) if out.exists() else None)

    def nightly(self, image=GITLEAKS):
        return f'# argo-ci nightly: yes\n# argo-ci image: {image}\ngitleaks git .\n'

    def test_every_watched_repo_gets_each_nightly_org_check(self):
        r, scans = self.run_list({
            '_org.secret-scan.sh': self.nightly(),
            '_org.licence.sh': '# argo-ci image: ' + GITLEAKS + '\n',
            'o.has-gitleaks.gitleaks.sh': self.nightly(),
            '_type-go.vet.sh': self.nightly(),
        })
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(scans, [{'repo': repo, 'file': '_org.secret-scan.sh', 'name': 'secret-scan', 'image': GITLEAKS}
                                 for repo in REPOS])
        self.assertIn('3 scans: 3 repos', r.stdout)

    def test_a_repo_ci_cannot_see_is_left_out_and_the_rest_are_still_scanned(self):
        r, scans = self.run_list({'_org.secret-scan.sh': self.nightly()}, found=2)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([s['repo'] for s in scans], REPOS)

    def test_repos_that_cannot_be_listed_fail_the_night(self):
        r, _ = self.run_list({'_org.secret-scan.sh': self.nightly()}, found=1)
        self.assertEqual(r.returncode, 1)

    def test_an_unpinned_image_is_refused(self):
        r, _ = self.run_list({'_org.secret-scan.sh': self.nightly('zricethezav/gitleaks:latest')})
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('needs a pinned image', r.stderr)

    def test_the_image_is_mirrored_as_a_runs_check_image_is(self):
        image = 'zricethezav/gitleaks:v8.30.1@sha256:' + 'd' * 64
        r, scans = self.run_list({'_org.secret-scan.sh': self.nightly(image)},
                                 mirror='docker.io/=registry.example.org/docker-hub-cache/')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual({s['image'] for s in scans}, {'registry.example.org/docker-hub-cache/zricethezav/gitleaks:v8.30.1@sha256:' + 'd' * 64})

    def test_no_nightly_check_means_no_scans(self):
        r, scans = self.run_list({'_org.licence.sh': '# argo-ci image: ' + GITLEAKS + '\n'})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(scans, [])


class NightlyClone(unittest.TestCase):
    def git(self, *a, cwd):
        subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.invalid', *a],
                       cwd=cwd, check=True, capture_output=True)

    def clone(self, tmp, origin, token='repo_token() { printf fixture; }\n'):
        lib = tmp / 'github.sh'
        lib.write_text(token)
        src = SCRIPTS['nightly-clone.sh'].replace('. /ci-scripts/github.sh', '. ' + shlex.quote(str(lib)))
        work = tmp / 'work'
        work.mkdir()
        r = subprocess.run(['sh'], input=src, capture_output=True, text=True, env={
            'PATH': os.environ['PATH'], 'HOME': str(tmp), 'REPO': 'o/app', 'WORK': str(work),
            'GITHUB_GIT': origin.as_uri(), 'NIGHTLY_RETRY_WAIT': '0'})
        return r, work

    def upstream(self, tmp):
        up = tmp / 'up'
        up.mkdir()
        self.git('init', '-q', '-b', 'main', cwd=up)
        for i in range(3):
            (up / 'f').write_text(str(i))
            self.git('add', 'f', cwd=up)
            self.git('commit', '-q', '-m', f'c{i}', cwd=up)
        self.git('checkout', '-q', '-b', 'other', cwd=up)
        self.git('commit', '-q', '--allow-empty', '-m', 'not on main', cwd=up)
        self.git('checkout', '-q', 'main', cwd=up)
        origin = tmp / 'o' / 'app.git'
        origin.parent.mkdir()
        subprocess.run(['git', 'clone', '-q', '--bare', str(up), str(origin)], check=True)

    def test_the_default_branch_is_cloned_with_its_whole_history_and_no_token_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self.upstream(tmp)
            r, work = self.clone(tmp, tmp)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn('o/app: main at', r.stdout)
            self.assertIn('3 commits', r.stdout)
            shallow = subprocess.run(['git', '-C', str(work / 'src'), 'rev-parse', '--is-shallow-repository'],
                                     capture_output=True, text=True).stdout.strip()
            self.assertEqual(shallow, 'false')
            self.assertNotIn('fixture', (work / 'src/.git/config').read_text())
            self.assertFalse((work / 'empty').exists())

    def test_only_the_default_branch_is_fetched_so_unmerged_branches_are_not_scanned(self):
        # gitleaks git reads every ref (git log --all). On 29 Nov 2026 every
        # hit in two repos was on an unmerged branch, and the repos with many
        # branches ran past the scan's deadline.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self.upstream(tmp)
            r, work = self.clone(tmp, tmp)
            self.assertEqual(r.returncode, 0, r.stderr)
            every = subprocess.run(['git', '-C', str(work / 'src'), 'rev-list', '--all', '--count'],
                                   capture_output=True, text=True).stdout.strip()
            self.assertEqual(every, '3')

    def test_a_token_that_fails_is_asked_for_again(self):
        # Two scans on 29 Nov 2026 failed at the clone: one GitHub token call
        # hung for 60 s and nothing tried again.
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self.upstream(tmp)
            flaky = ('repo_token() { n=$(cat "$HOME/tries" 2>/dev/null || echo 0); echo $((n + 1)) >"$HOME/tries"; '
                     '[ "$n" -ge 2 ] || return 1; printf fixture; }\n')
            r, work = self.clone(tmp, tmp, flaky)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual((tmp / 'tries').read_text().strip(), '3')
            self.assertIn('trying again', r.stderr)

    def test_a_token_that_never_comes_fails_the_clone(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            self.upstream(tmp)
            r, _ = self.clone(tmp, tmp, 'repo_token() { return 1; }\n')
            self.assertNotEqual(r.returncode, 0)
            self.assertIn('no token for o/app', r.stderr)

    def test_a_repo_with_no_commits_leaves_the_empty_mark(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            origin = tmp / 'o' / 'app.git'
            origin.mkdir(parents=True)
            subprocess.run(['git', 'init', '-q', '--bare', str(origin)], check=True)
            r, work = self.clone(tmp, tmp)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue((work / 'empty').exists())


class NightlyCron(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        docs = list(yaml.safe_load_all((ENGINE / 'nightly-scan.yaml').read_text()))
        cls.cron = next(d for d in docs if d['kind'] == 'CronWorkflow')
        cls.spec = cls.cron['spec']['workflowSpec']
        cls.t = {t['name']: t for t in cls.spec['templates']}

    def test_it_runs_once_a_night_and_never_overlaps(self):
        [s] = self.cron['spec']['schedules']
        minute, hour, *rest = s.split()
        self.assertTrue(minute.isdigit() and hour.isdigit(), s)
        self.assertEqual(rest, ['*', '*', '*'])
        self.assertEqual(self.cron['spec']['concurrencyPolicy'], 'Forbid')

    def test_two_scans_at_a_time_and_one_failure_stops_no_other(self):
        self.assertEqual(self.t['nightly']['parallelism'], 2)
        self.assertIs(self.t['nightly']['failFast'], False)
        [[_], [scan]] = self.t['nightly']['steps']
        self.assertEqual(scan['template'], 'scan')
        self.assertIn('steps.list.outputs.parameters.scans', scan['withParam'])

    def test_its_pods_have_a_priority_class_and_deadlines_below_the_runs(self):
        for name in ('list', 'scan'):
            self.assertEqual(self.t[name]['priorityClassName'], '$(CONTROL_PRIORITY_CLASS)', name)
            self.assertLess(self.t[name]['activeDeadlineSeconds'], self.spec['activeDeadlineSeconds'], name)

    def test_a_big_repo_has_time_to_finish(self):
        # app and backstage were stopped at the old 20-minute deadline on
        # 29 Nov 2026 (scans of 20 and 23 minutes).
        self.assertGreaterEqual(self.t['scan']['activeDeadlineSeconds'], 3600)

    def test_gitleaks_is_held_below_the_container_memory_limit(self):
        # Unheld, gitleaks sized its heap to the node and the 2Gi limit
        # OOMKilled app's scan (30 Nov 2026). GOMEMLIMIT bounds only the Go
        # heap; the `git log -p` child shares the limit, so it keeps 1 GiB.
        script = self.t['scan']['script']
        env = {e['name']: e['value'] for e in script['env']}
        limits = script['resources']['limits']
        self.assertEqual(env['GOMAXPROCS'], str(limits['cpu']))
        heap = byte_size(env['GOMEMLIMIT'], {'B': 1, 'KiB': 2**10, 'MiB': 2**20, 'GiB': 2**30})
        memory = byte_size(limits['memory'], {'Ki': 2**10, 'Mi': 2**20, 'Gi': 2**30})
        self.assertGreaterEqual(memory - heap, 2**30, (env['GOMEMLIMIT'], limits['memory']))

    def test_only_the_clone_sees_the_app_key_never_the_check(self):
        scan = self.t['scan']
        [init] = scan['initContainers']
        self.assertIn('github-app', [m['name'] for m in init['volumeMounts']])
        self.assertNotIn('github-app', [m['name'] for m in scan['script']['volumeMounts']])
        self.assertEqual(scan['script']['image'], '{{inputs.parameters.image}}')
        self.assertEqual(scan['script']['securityContext']['capabilities']['drop'], ['ALL'])

    def test_each_scan_counts_by_repo_check_and_result(self):
        metrics = self.t['scan']['metrics']['prometheus']
        self.assertEqual({m['name'] for m in metrics}, {'ci_nightly_scans_total'})
        self.assertEqual(sorted(next(l['value'] for l in m['labels'] if l['key'] == 'result') for m in metrics),
                         ['failed', 'passed'])

    def test_the_engine_lists_it(self):
        self.assertIn('nightly-scan.yaml', yaml.safe_load((ENGINE / 'kustomization.yaml').read_text())['resources'])


if __name__ == '__main__':
    unittest.main()
