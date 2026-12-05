"""A plain Check's own clone (CI speed 24, #969): run-plain's fetch init
container runs plain-fetch.sh (scripts.yaml), which checks out the run's
Tested Commit into the pod's /work/src, keeps no token, and leaves when it
ended for the ready phase. The run has no volume of its own, and only the
fetch container mounts the App key.

plain-fetch.sh runs for real against a local git repo and a stub github.sh;
the template's shape is read from the Engine's YAML.
"""
from pathlib import Path
import os
import shlex
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'
SCRIPTS = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']
REPO_CI = yaml.safe_load((ENGINE / 'repo-ci.yaml').read_text())


def git(*args, cwd=None):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.org', *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


class PlainFetch(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        up = self.tmp / 'up'
        up.mkdir()
        git('init', '-q', '-b', 'main', cwd=up)
        (up / 'f').write_text('one')
        git('add', 'f', cwd=up)
        git('commit', '-q', '-m', 'one', cwd=up)
        self.first = git('rev-parse', 'HEAD', cwd=up)
        (up / 'f').write_text('two')
        git('commit', '-q', '-am', 'two', cwd=up)
        self.origin = self.tmp / 'o' / 'app.git'
        self.origin.parent.mkdir()
        subprocess.run(['git', 'clone', '-q', '--bare', str(up), str(self.origin)], check=True)
        # A commit no branch holds, as GitHub keeps a PR's merge commit
        # under refs/pull/<n>/merge.
        subprocess.run(['git', '-C', str(up), 'checkout', '-q', '--detach', self.first], check=True)
        (up / 'f').write_text('merged')
        git('commit', '-q', '-am', 'merge', cwd=up)
        self.merge = git('rev-parse', 'HEAD', cwd=up)
        git('push', '-q', str(self.origin), 'HEAD:refs/pull/7/merge', cwd=up)

    def fetch(self, tested, ref='pull/7', **env):
        lib = self.tmp / 'github.sh'
        lib.write_text('installation_token() { printf secret-token; }\n')
        src = SCRIPTS['plain-fetch.sh'].replace('. /ci-scripts/github.sh', '. ' + shlex.quote(str(lib)))
        work = self.tmp / 'work'
        work.mkdir(exist_ok=True)
        r = subprocess.run(['sh'], input=src, capture_output=True, text=True, env={
            'PATH': os.environ['PATH'], 'HOME': str(self.tmp), 'REPO': 'o/app', 'REF': ref, 'TESTED': tested,
            'WORK': str(work), 'GITHUB_GIT': self.tmp.as_uri(), 'PLAIN_FETCH_WAIT': '0', **env})
        return r, work

    def test_the_tested_commit_is_checked_out_with_no_token_kept(self):
        r, work = self.fetch(self.first, ref='main')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(git('rev-parse', 'HEAD', cwd=work / 'src'), self.first)
        self.assertEqual((work / 'src' / 'f').read_text(), 'one')
        self.assertNotIn('secret-token', (work / 'src' / '.git' / 'config').read_text())
        self.assertTrue((work / '.clone-done').read_text().strip().isdigit())

    def test_a_prs_merge_commit_is_checked_out(self):
        r, work = self.fetch(self.merge)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(git('rev-parse', 'HEAD', cwd=work / 'src'), self.merge)
        self.assertEqual((work / 'src' / 'f').read_text(), 'merged')

    def test_a_commit_that_is_not_there_fails_after_three_tries(self):
        r, _ = self.fetch('f' * 40, ref='main')
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(r.stderr.count('trying again'), 2, r.stderr)

    def test_anything_but_a_full_commit_is_refused(self):
        for bad in ('', 'main', self.first[:7], self.first + ';x'):
            r, _ = self.fetch(bad)
            self.assertNotEqual(r.returncode, 0, bad)


class Shape(unittest.TestCase):
    def templates(self):
        return {t['name']: t for t in REPO_CI['spec']['templates']}

    def test_the_run_has_no_volume_claim(self):
        self.assertNotIn('volumeClaimTemplates', REPO_CI['spec'])
        work = next(v for v in REPO_CI['spec']['volumes'] if v['name'] == 'work')
        # Bounded as the old 2Gi volume was, so a big tree can't fill the node.
        self.assertEqual(work, {'name': 'work', 'emptyDir': {'sizeLimit': '2Gi'}})

    def test_only_the_fetch_mounts_the_app_key(self):
        t = self.templates()['run-plain']
        fetch = next(c for c in t['initContainers'] if c['name'] == 'fetch')
        self.assertIn('github-app', [m['name'] for m in fetch['volumeMounts']])
        self.assertNotIn('github-app', [m['name'] for m in t['container']['volumeMounts']])
        self.assertEqual(fetch['command'], ['sh', '/ci-scripts/plain-fetch.sh'])

    def test_the_clone_marks_the_checks_pending_and_no_pod_of_its_own_does(self):
        tasks = {t['name'] for t in self.templates()['ci']['dag']['tasks']}
        self.assertEqual(tasks, {'clone', 'plain', 'vm'})
        self.assertIn('mark_pending "$(cat /tmp/checks.json)"', self.templates()['clone']['script']['source'])


if __name__ == '__main__':
    unittest.main()
