"""github.sh's rings: repo_types, ring_candidates and ring_soft (_org, _type-, owner.repo keys)."""
from pathlib import Path
import fnmatch
import json
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'engine/scripts.yaml'
LIB = yaml.safe_load(SCRIPTS.read_text())['data']['github.sh']


def sh(code, **env):
    return subprocess.run(['sh', '-c', LIB + '\n' + code], capture_output=True, text=True,
                          env={'PATH': '/usr/bin:/bin', **env})


class Rings(unittest.TestCase):
    def checks(self, tmp, names):
        d = Path(tmp) / 'ci-checks'
        d.mkdir()
        for n in names:
            (d / n).write_text('')
        return str(d)

    def candidates(self, names, types, repo='o/app'):
        with tempfile.TemporaryDirectory() as tmp:
            d = self.checks(tmp, names)
            r = sh(f'ring_candidates {repo} "{types}"', CI_CHECKS=d)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.splitlines(), r.stderr.splitlines()

    def test_types_come_from_the_tracked_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            def git(*a):
                subprocess.run(['git', '-C', tmp, *a], check=True, capture_output=True)
            git('init', '-q')
            for f in ['go.mod', 'svc/Dockerfile', 'deploy/app.yaml', 'docs/requirements-dev.txt', 'README.md']:
                p = Path(tmp) / f
                p.parent.mkdir(exist_ok=True)
                p.write_text('')
            (Path(tmp) / 'untracked-package.json').write_text('')
            git('add', 'go.mod', 'svc', 'deploy', 'docs', 'README.md')
            r = sh(f'repo_types {tmp}')
            self.assertEqual(r.stdout.split(), ['docker', 'go', 'kubernetes', 'python'], r.stderr)
            # the ci-type property replaces the guess; a bad one is refused
            self.assertEqual(sh(f'repo_types {tmp} rust').stdout.split(), ['rust'])
            self.assertNotEqual(sh(f'repo_types {tmp} "a b"').returncode, 0)

    def test_rings_run_in_order_and_repo_keys_replace_or_add(self):
        out, err = self.candidates(
            ['_org.gitleaks.sh', '_org.readme.sh', '_type-go.lint.sh', '_type-go.vet.sh',
             '_type-node.lint.sh', 'o.app.lint.sh', 'o.app.e2e.sh', 'o.other.vet.sh'], 'go')
        self.assertEqual(out, ['org _org.gitleaks.sh gitleaks', 'org _org.readme.sh readme',
                               'type _type-go.vet.sh vet',
                               'repo o.app.e2e.sh e2e', 'repo o.app.lint.sh lint'])
        self.assertEqual(err, ['_type-go.lint.sh replaced by o/app\'s own lint'])

    def test_baseline_names_are_reserved(self):
        out, err = self.candidates(['_org.gitleaks.sh', '_type-go.gitleaks.sh', 'o.app.gitleaks.sh'], 'go')
        self.assertEqual(out, ['org _org.gitleaks.sh gitleaks'])
        self.assertEqual(len(err), 2, err)
        self.assertTrue(all('is an _org Check\'s name' in e for e in err), err)

    def test_first_type_by_name_wins_a_shared_name(self):
        out, err = self.candidates(['_type-docker.lint.sh', '_type-go.lint.sh'], 'docker go')
        self.assertEqual(out, ['type _type-docker.lint.sh lint'])
        self.assertIn('already a Check of another type', err[0])

    def test_bad_names_and_other_repos_are_skipped(self):
        out, _ = self.candidates(['_org.a.b.sh', '_org.Bad.sh', '_type-go.x_y.sh', 'o.app2.lint.sh'], 'go')
        self.assertEqual(out, [])

    def test_report_only_softens_ring_checks_but_not_a_repos_own(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self.checks(tmp, ['_org.gitleaks.sh', 'o.app.lint.sh'])
            def soft(check, mode=''):
                return sh(f'ring_soft o/app {check}', CI_CHECKS=d, **({'RING_MODE': mode} if mode else {})).returncode == 0
            self.assertTrue(soft('gitleaks'))
            self.assertTrue(soft('gitleaks', 'report'))
            self.assertFalse(soft('gitleaks', 'enforce'))
            self.assertFalse(soft('lint'))

    def test_a_ring_check_is_covered_on_a_pr_only_where_the_repo_has_the_named_check(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self.checks(tmp, ['o.app.gitleaks.sh', 'o.app.lint.sh'])
            (Path(d) / '_org.secret-scan.sh').write_text('# argo-ci lane: plain\n# argo-ci pr-skip-when: gitleaks\ntrue\n')
            (Path(d) / '_org.audit.sh').write_text('# argo-ci lane: plain\ntrue\n')
            (Path(d) / '_org.bad.sh').write_text('# argo-ci pr-skip-when: ../o.app.lint\n')
            def covered(repo, file):
                r = sh(f'pr_covered {repo} {file}', CI_CHECKS=d)
                return r.returncode == 0, r.stdout
            ok, why = covered('o/app', '_org.secret-scan.sh')
            self.assertTrue(ok)
            self.assertIn('own gitleaks Check', why)
            self.assertEqual(covered('o/other', '_org.secret-scan.sh'), (False, ''))
            self.assertEqual(covered('o/app', '_org.audit.sh'), (False, ''))
            self.assertEqual(covered('o/app', '_org.bad.sh'), (False, ''))
            self.assertEqual(covered('o/app', '_org.missing.sh'), (False, ''))

    def test_an_org_check_makes_every_visible_repo_watched(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = self.checks(tmp, ['_org.gitleaks.sh', 'o.app.lint.sh'])
            # watched_repos reads /ci-checks; point it at the test folder
            lib = LIB.replace('/ci-checks/', d + '/')
            def watched(_):
                return subprocess.run(['sh', '-c', lib + "\nvisible_repos() { printf '%s\\n' O/App o/new 'archived o/old'; }\nwatched_repos"],
                                      capture_output=True, text=True, env={'PATH': '/usr/bin:/bin'})
            r = watched(d)
            self.assertEqual(sorted(r.stdout.split()), ['o/app', 'o/new'], r.stderr)
            (Path(d) / '_org.gitleaks.sh').unlink()
            r = watched(d)
            self.assertEqual(r.stdout.split(), ['o/app'], r.stderr)


class Budgets(unittest.TestCase):
    """moment_budget, check_moment and type_default_paths (#542)."""

    def moment(self, header):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'check.sh'
            f.write_text(header + '\n')
            return sh(f'check_moment {f}')

    def test_budgets_are_two_five_and_fifteen_minutes(self):
        got = [sh(f'moment_budget {m}').stdout.strip() for m in ('baseline', 'fast', 'gate')]
        self.assertEqual(got, ['2', '5', '15'])
        self.assertNotEqual(sh('moment_budget after-merge').returncode, 0)

    def test_a_gate_check_or_one_with_no_moment_is_not_held_to_the_budget(self):
        self.assertEqual(self.moment('# argo-ci timeout: 90').returncode, 0)
        self.assertEqual(self.moment('# argo-ci moment: gate\n# argo-ci timeout: 90').returncode, 0)

    def test_a_fast_check_within_budget_passes(self):
        self.assertEqual(self.moment('# argo-ci moment: fast\n# argo-ci timeout: 5').returncode, 0)
        self.assertEqual(self.moment('# argo-ci moment: baseline\n# argo-ci timeout: 2').returncode, 0)

    def test_a_fast_check_over_budget_is_refused(self):
        r = self.moment('# argo-ci moment: fast\n# argo-ci timeout: 6')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('over the fast budget of 5 minutes', r.stderr)
        self.assertNotEqual(self.moment('# argo-ci moment: baseline\n# argo-ci timeout: 3').returncode, 0)

    def test_a_fast_check_with_no_timeout_is_refused(self):
        r = self.moment('# argo-ci moment: fast')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('needs an argo-ci timeout', r.stderr)

    def test_an_unknown_moment_is_refused(self):
        self.assertNotEqual(self.moment('# argo-ci moment: soon\n# argo-ci timeout: 1').returncode, 0)

    def test_each_detected_type_has_default_paths(self):
        for t in ('go', 'python', 'node', 'docker', 'kubernetes'):
            self.assertTrue(sh(f'type_default_paths {t}').stdout.strip(), t)
        self.assertEqual(sh('type_default_paths rust').stdout.strip(), '')
        self.assertIn('*.go', sh('type_default_paths go').stdout.split())

    def test_default_paths_match_manifests_at_any_depth(self):
        # repo-ci's touches(): ** becomes *, and a case pattern's * crosses /
        out = sh('type_default_paths go').stdout.split()
        for f in ('go.mod', 'svc/go.mod', 'a/b/go.sum'):
            self.assertTrue(any(fnmatch.fnmatchcase(f, p) for p in out), f)
        self.assertFalse(any(fnmatch.fnmatchcase('README.md', p) for p in out))


class FastStatus(unittest.TestCase):
    """argo-ci/fast (#544): posted once every baseline or fast Check has a result."""

    def run_fast(self, statuses, fast='Waiting for: lint, secret-scan', fast_state='pending'):
        rows = [{'id': i + 1, 'context': 'argo-ci/' + c, 'state': st, 'description': ''}
                for i, (c, st) in enumerate(statuses)]
        if fast is not None:
            rows.append({'id': 99, 'context': 'argo-ci/fast', 'state': fast_state, 'description': fast})
        stub = ("ci_statuses() { cat <<'EOF'\n" + json.dumps(rows) + "\nEOF\n}\n"
                "set_status() { echo \"POST $3 $4 $5\"; }\n")
        r = sh(stub + 'fast_status o/app abc bot')
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_posts_nothing_while_a_fast_check_is_pending(self):
        self.assertEqual(self.run_fast([('lint', 'success'), ('secret-scan', 'pending'), ('e2e', 'pending')]), '')

    def test_passes_when_the_fast_checks_pass_though_the_gate_check_is_pending(self):
        out = self.run_fast([('lint', 'success'), ('secret-scan', 'success'), ('e2e', 'pending')])
        self.assertEqual(out, 'POST success argo-ci/fast All 2 fast checks passed')

    def test_fails_naming_what_did_not_pass(self):
        out = self.run_fast([('lint', 'failure'), ('secret-scan', 'success'), ('e2e', 'pending')])
        self.assertEqual(out, 'POST failure argo-ci/fast Not passed: lint')

    def test_a_check_with_no_status_yet_is_waited_for(self):
        self.assertEqual(self.run_fast([('lint', 'success')]), '')

    def test_a_commit_with_no_fast_status_gets_none(self):
        self.assertEqual(self.run_fast([('e2e', 'success')], fast=None), '')

    def test_does_not_answer_twice(self):
        out = self.run_fast([('lint', 'success'), ('secret-scan', 'success')],
                            fast='All 2 fast checks passed', fast_state='success')
        self.assertEqual(out, '')


class Reuse(unittest.TestCase):
    """#545: a passing result is reused when files, script and image are unchanged."""

    def repo(self, tmp, files):
        def git(*a):
            subprocess.run(['git', '-C', tmp, '-c', 'user.email=a@b', '-c', 'user.name=a', *a],
                           check=True, capture_output=True)
        git('init', '-q')
        for f, body in files.items():
            p = Path(tmp) / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body)
        git('add', '-A')
        git('commit', '-q', '-m', 'x')

    def tree(self, files, paths):
        with tempfile.TemporaryDirectory() as tmp:
            self.repo(tmp, files)
            r = sh(f'paths_tree_hash {tmp} HEAD "{paths}"')
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_the_hash_follows_only_the_files_under_the_paths(self):
        base = {'a.go': '1', 'docs/x.md': '1'}
        h = self.tree(base, '*.go')
        self.assertEqual(h, self.tree({**base, 'docs/x.md': '2'}, '*.go'))
        self.assertNotEqual(h, self.tree({**base, 'a.go': '2'}, '*.go'))
        self.assertNotEqual(h, self.tree({**base, 'b.go': '1'}, '*.go'))
        self.assertEqual(self.tree({'a': '1'}, '').__len__(), 40)

    def test_the_key_changes_with_the_script_the_image_or_the_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'c.sh'
            f.write_text('echo a')
            def key(img='i@1', tree='t', name='lint'):
                return sh(f'reuse_key {name} {f} {img} {tree}').stdout.strip()
            k = key()
            self.assertEqual(k, key())
            self.assertNotEqual(k, key(img='i@2'))
            self.assertNotEqual(k, key(tree='u'))
            self.assertNotEqual(k, key(name='vet'))
            f.write_text('echo b')
            self.assertNotEqual(k, key())

    def lookup(self, prior, key='K'):
        r = sh(f"reuse_lookup lint {key} '{json.dumps(prior)}'")
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    @staticmethod
    def st(context, state, description='', i=1, url='u'):
        return {'id': i, 'context': context, 'state': state, 'description': description, 'target_url': url}

    def test_a_pass_with_the_same_key_is_found_on_the_newest_such_commit(self):
        prior = [
            {'sha': 'new', 'statuses': [self.st('argo-ci-key/lint', 'success', 'K'), self.st('argo-ci/lint', 'failure', i=2)]},
            {'sha': 'mid', 'statuses': [self.st('argo-ci-key/lint', 'success', 'OTHER'), self.st('argo-ci/lint', 'success', i=2)]},
            {'sha': 'old', 'statuses': [self.st('argo-ci-key/lint', 'success', 'K'), self.st('argo-ci/lint', 'success', url='run-old', i=2)]},
        ]
        self.assertEqual(self.lookup(prior), 'old run-old')

    def test_a_report_only_pass_or_a_missing_result_is_not_reused(self):
        keyed = self.st('argo-ci-key/lint', 'success', 'K')
        self.assertEqual(self.lookup([{'sha': 'a', 'statuses': [keyed, self.st('argo-ci/lint', 'success', 'Report only, not enforced: x', i=2)]}]), '')
        self.assertEqual(self.lookup([{'sha': 'a', 'statuses': [keyed]}]), '')
        self.assertEqual(self.lookup([{'sha': 'a', 'statuses': [keyed, self.st('argo-ci/lint', 'pending', i=2)]}]), '')

    def test_a_newer_result_on_a_commit_wins_over_an_older_one(self):
        prior = [{'sha': 'a', 'statuses': [self.st('argo-ci-key/lint', 'success', 'K'),
                                          self.st('argo-ci/lint', 'success', i=2), self.st('argo-ci/lint', 'failure', i=3)]}]
        self.assertEqual(self.lookup(prior), '')

    def test_a_result_older_than_the_key_marker_is_not_reused(self):
        # a rerun posted marker NEW over an OLD pass, then died before its result
        prior = [{'sha': 'a', 'statuses': [self.st('argo-ci-key/lint', 'success', 'OLD', i=1),
                                          self.st('argo-ci/lint', 'success', i=2),
                                          self.st('argo-ci-key/lint', 'success', 'NEW', i=3)]}]
        self.assertEqual(self.lookup(prior, 'NEW'), '')
        self.assertEqual(self.lookup(prior, 'OLD'), '')
        prior[0]['statuses'].append(self.st('argo-ci/lint', 'success', i=4, url='r'))
        self.assertEqual(self.lookup(prior, 'NEW'), 'a r')


    def merged(self, pulls, sha='m' * 40, branch='main'):
        """merged_pr with gh_api answering PULLS (a JSON value), or failing for None."""
        with tempfile.TemporaryDirectory() as tmp:
            f = Path(tmp) / 'pulls.json'
            f.write_text(json.dumps(pulls))
            stub = f'gh_api() {{ cat {f}; }}' if pulls is not None else 'gh_api() { return 22; }'
            r = sh(f'{stub}\nmerged_pr o/app {sha} {branch}')
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def test_a_branch_head_finds_the_pr_whose_merge_made_it(self):
        sha = 'm' * 40
        pr = {'number': 7, 'merged_at': '2026-11-29T00:00:00Z', 'merge_commit_sha': sha, 'base': {'ref': 'main'}}
        self.assertEqual(self.merged([pr]), '7')
        # Open PRs that contain the commit, and PRs merged into another branch, don't count.
        self.assertEqual(self.merged([{**pr, 'number': 8, 'merged_at': None}, pr]), '7')
        self.assertEqual(self.merged([{**pr, 'base': {'ref': 'dev'}}]), '')
        # A commit the PR merely contains (pushed straight to main, then in a PR) isn't its merge.
        self.assertEqual(self.merged([{**pr, 'merge_commit_sha': 'x' * 40}]), '')
        # No PR, a failed call or an error body reuse nothing.
        self.assertEqual(self.merged([]), '')
        self.assertEqual(self.merged(None), '')
        self.assertEqual(self.merged({'message': 'Not Found'}), '')


if __name__ == '__main__':
    unittest.main()
