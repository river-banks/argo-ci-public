"""The bug ledger (engine/checks-lib/ledger.py) on a
scratch repo: a row is PROVEN only when its test fails on an assertion before
the fix and passes after; the _org Check's PR rule reports a fix commit with
no row; and the pull-lane router sends ledger.py to a pull-host-1 job only for a
Check that runs it."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEDGER = ROOT / 'engine/checks-lib/ledger.py'
HEADER = 'id\tfix\tarea\tbug\ttest\trun\tnote\n'
BUGGY = 'def add(a, b):\n    return a - b\n'
FIXED = 'def add(a, b):\n    return a + b\n'
TEST = ('import unittest\nimport calc\n\n\nclass Add(unittest.TestCase):\n'
        '    def test_adds(self):\n        self.assertEqual(calc.add(2, 3), 5)\n')


class Repo:
    """A scratch git repo the ledger runs in."""

    def __init__(self, d):
        self.d = Path(d)
        self.git('init', '-q', '-b', 'main')
        self.git('config', 'user.email', 't@example.invalid')
        self.git('config', 'user.name', 't')

    def git(self, *args):
        return subprocess.run(['git', *args], cwd=self.d, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, msg, files):
        for name, text in files.items():
            p = self.d / name
            if text is None:
                p.unlink()
                continue
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)
        self.git('add', '-A')
        self.git('commit', '-q', '-m', msg)
        return self.git('rev-parse', 'HEAD')

    def ledger(self, *args, base=None):
        env = {k: v for k, v in os.environ.items() if k not in ('CI_BASE_SHA', 'PYTHONPATH')}
        if base:
            env['CI_BASE_SHA'] = base
        r = subprocess.run([sys.executable, str(LEDGER), *args], cwd=self.d, env=env,
                           capture_output=True, text=True, timeout=300)
        return r.returncode, r.stdout + r.stderr


class Ledger(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.r = Repo(self.tmp.name)
        self.r.commit('add calc', {'calc.py': BUGGY, 'README': 'x\n'})

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_test_that_fails_before_the_fix_and_passes_after_is_proven(self):
        fix = self.r.commit('add: sum, not subtract', {'calc.py': FIXED})
        self.r.commit('ledger', {'tests/test_calc.py': TEST,
                                 'tests/bugs.tsv': HEADER + f'1\t{fix[:8]}\tcalc\tadd subtracted\ttests/test_calc.py\tunittest test_calc.Add.test_adds\t\n'})
        rc, out = self.r.ledger()
        self.assertEqual(rc, 0, out)
        self.assertIn(f'PROVEN  #1 {fix[:8]}  before fix: fail, after: pass', out)

    def test_a_test_that_already_passed_before_the_fix_is_not_proven(self):
        self.r.commit('calc: fixed', {'calc.py': FIXED})
        other = self.r.commit('readme', {'README': 'y\n'})
        self.r.commit('ledger', {'tests/test_calc.py': TEST,
                                 'tests/bugs.tsv': HEADER + f'1\t{other}\tcalc\twrong fix\ttests/test_calc.py\tunittest test_calc.Add.test_adds\t\n'})
        rc, out = self.r.ledger()
        self.assertEqual(rc, 1, out)
        self.assertIn('NOT PROVEN  #1', out)
        self.assertIn('before fix: pass', out)

    def test_a_test_that_cannot_run_before_the_fix_proves_nothing(self):
        # Before the fix calc.py has no add at all: an error, not an assertion.
        self.r.commit('no add', {'calc.py': 'X = 1\n'})
        fix = self.r.commit('add add', {'calc.py': FIXED})
        self.r.commit('ledger', {'tests/test_calc.py': TEST,
                                 'tests/bugs.tsv': HEADER + f'1\t{fix}\tcalc\tno add\ttests/test_calc.py\tunittest test_calc.Add.test_adds\t\n'})
        rc, out = self.r.ledger()
        self.assertEqual(rc, 1, out)
        self.assertIn('before fix: error, after: pass', out)

    def test_a_row_cannot_name_a_command_of_its_own(self):
        fix = self.r.commit('fix add', {'calc.py': FIXED})
        self.r.commit('ledger', {'tests/test_calc.py': TEST,
                                 'tests/bugs.tsv': HEADER + f'1\t{fix}\tcalc\tx\ttests/test_calc.py\tsh -c true\t\n'
                                 + f'2\t{fix}\tcalc\tx\ttests/test_calc.py\tscript ../../etc/passwd\t\n'})
        rc, out = self.r.ledger()
        self.assertEqual(rc, 1, out)
        self.assertIn("NOT PROVEN  #1", out)
        self.assertIn('no runner sh', out)
        self.assertIn('script takes one path under tests/', out)

    def test_only_rows_with_the_ids_given_are_proven(self):
        fix = self.r.commit('fix add', {'calc.py': FIXED})
        self.r.commit('ledger', {'tests/test_calc.py': TEST,
                                 'tests/bugs.tsv': HEADER + f'1\t{fix}\tcalc\tx\ttests/test_calc.py\tunittest test_calc.Add.test_adds\t\n'
                                 + '2\tdeadbeef\tcalc\ty\ttests/test_calc.py\tunittest test_calc.Add.test_adds\t\n'
                                 + '3\tdeadbeef\tcalc\tz\t-\t-\tconfig\n'})
        rc, out = self.r.ledger('1')
        self.assertEqual(rc, 0, out)
        self.assertNotIn('#2', out)


class Check(unittest.TestCase):
    """ledger.py --check, what the _org bug-ledger Check runs."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.r = Repo(self.tmp.name)
        self.base = self.r.commit('add calc', {'calc.py': BUGGY, 'tests/test_calc.py': TEST, 'tests/bugs.tsv': HEADER})

    def tearDown(self):
        self.tmp.cleanup()

    def test_a_pr_with_a_fix_commit_and_no_row_is_reported(self):
        self.r.git('checkout', '-q', '-b', 'pr')
        self.r.commit('calc: fix add', {'calc.py': FIXED})
        rc, out = self.r.ledger('--check', base=self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn('NO ROW  this PR adds 1 fix commit(s)', out)

    def test_a_repo_with_no_ledger_is_reported_on_a_fix_too(self):
        self.r.commit('drop the ledger', {'tests/bugs.tsv': None})
        base = self.r.git('rev-parse', 'HEAD')
        self.r.commit('revert the add change', {'calc.py': FIXED})
        rc, out = self.r.ledger('--check', base=base)
        self.assertEqual(rc, 1, out)
        self.assertIn('NO ROW', out)

    def test_a_pr_with_no_fix_commit_needs_no_row(self):
        self.r.commit('docs: say what calc does', {'README': 'calc\n'})
        rc, out = self.r.ledger('--check', base=self.base)
        self.assertEqual(rc, 0, out)
        self.assertIn('no fix commit in this PR', out)

    def test_the_prs_own_row_is_proven_on_its_base_and_head(self):
        self.r.commit('calc: fix add', {'calc.py': FIXED,
                                        'tests/bugs.tsv': HEADER + '7\t#12\tcalc\tadd subtracted\ttests/test_calc.py\tunittest test_calc.Add.test_adds\t\n'})
        rc, out = self.r.ledger('--check', base=self.base)
        self.assertEqual(rc, 0, out)
        self.assertIn('PROVEN  #7 #12  before fix: fail, after: pass', out)

    def test_a_row_with_no_test_needs_a_listed_note(self):
        self.r.commit('calc: fix add', {'calc.py': FIXED,
                                        'tests/bugs.tsv': HEADER + '7\t#12\tcalc\tadd\t-\t-\tconfig: a value\n'})
        rc, out = self.r.ledger('--check', base=self.base)
        self.assertEqual(rc, 0, out)
        self.assertIn('NO TEST  #7', out)
        self.r.commit('calc: fix again', {'tests/bugs.tsv': HEADER + '7\t#12\tcalc\tadd\t-\t-\tlater\n'})
        rc, out = self.r.ledger('--check', base=self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn('BAD NOTE  #7', out)

    def test_a_runner_the_pr_adds_does_not_count(self):
        self.r.commit('calc: fix add', {'calc.py': FIXED, 'tests/bugs-runners.tsv': 'mine\tpython3 -m unittest $@\tfailures=\n',
                                        'tests/bugs.tsv': HEADER + '7\t#12\tcalc\tadd\ttests/test_calc.py\tmine test_calc.Add.test_adds\t\n'})
        rc, out = self.r.ledger('--check', base=self.base)
        self.assertEqual(rc, 1, out)
        self.assertIn('no runner mine', out)

    def test_a_runner_on_the_base_counts(self):
        base = self.r.commit('runners', {'tests/bugs-runners.tsv': 'mine\tpython3 -m unittest $@\tfailures=\n'})
        self.r.commit('calc: fix add', {'calc.py': FIXED,
                                        'tests/bugs.tsv': HEADER + '7\t#12\tcalc\tadd\ttests/test_calc.py\tmine test_calc.Add.test_adds\t\n'})
        rc, out = self.r.ledger('--check', base=base)
        self.assertEqual(rc, 0, out)
        self.assertIn('PROVEN  #7', out)

    def test_after_the_merge_a_pr_row_is_proven_on_the_merge(self):
        self.r.git('checkout', '-q', '-b', 'pr')
        self.r.commit('calc: fix add', {'calc.py': FIXED,
                                        'tests/bugs.tsv': HEADER + '7\t#12\tcalc\tadd\ttests/test_calc.py\tunittest test_calc.Add.test_adds\t\n'})
        self.r.git('checkout', '-q', 'main')
        self.r.git('-c', 'user.email=noreply@github.com', 'merge', '-q', '--no-ff', 'pr', '-m', 'Merge pull request #12 from o/pr')
        rc, out = self.r.ledger('--check')
        self.assertEqual(rc, 0, out)
        self.assertIn('PROVEN  #7 #12', out)
        rc, out = self.r.ledger()
        self.assertEqual(rc, 0, out)
        self.assertIn('PROVEN  #7 #12', out)

    def merged_pr_12(self):
        self.r.git('checkout', '-q', '-b', 'pr')
        self.r.commit('calc: fix add', {'calc.py': FIXED,
                                        'tests/bugs.tsv': HEADER + '7\t#12\tcalc\tadd\ttests/test_calc.py\tunittest test_calc.Add.test_adds\t\n'})
        self.r.git('checkout', '-q', 'main')
        self.r.git('-c', 'user.email=noreply@github.com', 'merge', '-q', '--no-ff', 'pr', '-m', 'Merge pull request #12 from o/pr')
        return self.r.git('rev-parse', 'HEAD')

    def test_a_later_pr_that_edits_a_merged_prs_row_proves_it_on_that_merge(self):
        base = self.merged_pr_12()
        self.r.git('checkout', '-q', '-b', 'pr2')
        # A new test path: the row is proven again, on PR 12's merge.
        self.r.commit('ledger: copy the folder', {'tests/bugs.tsv': HEADER + '7\t#12\tcalc\tadd took b away\ttests\tunittest test_calc.Add.test_adds\t\n'})
        rc, out = self.r.ledger('--check', base=base)
        self.assertEqual(rc, 0, out)
        self.assertIn('PROVEN  #7 #12  before fix: fail, after: pass', out)

    def test_editing_a_merged_prs_row_is_not_a_row_for_a_new_fix(self):
        base = self.merged_pr_12()
        self.r.git('checkout', '-q', '-b', 'pr2')
        self.r.commit('calc: stop the readme lying', {'README': 'adds\n',
                                                      'tests/bugs.tsv': HEADER + '7\t#12\tcalc\tadd took b away\ttests/test_calc.py\tunittest test_calc.Add.test_adds\t\n'})
        rc, out = self.r.ledger('--check', base=base)
        self.assertEqual(rc, 1, out)
        self.assertIn('NO ROW', out)

    def test_a_commit_that_only_cites_a_pr_is_not_its_merge(self):
        # The PR's own commit ends "(#12)": its #12 row is still the PR's own.
        self.r.commit('calc: fix add (#12)', {'calc.py': FIXED,
                                              'tests/bugs.tsv': HEADER + '7\t#12\tcalc\tadd\ttests/test_calc.py\tunittest test_calc.Add.test_adds\t\n'})
        self.r.commit('docs (#12)', {'README': 'adds\n'})
        rc, out = self.r.ledger('--check', base=self.base)
        self.assertEqual(rc, 0, out)
        self.assertIn('new row(s) with fix #<PR>: #7', out)
        self.assertIn('PROVEN  #7 #12', out)

    def test_a_push_proves_only_the_pr_rows_it_merges(self):
        # A ledger moved in whole (every row new to the push) runs nothing again,
        # and old notes are not held to the list on a push.
        fix = self.r.commit('calc: fix add', {'calc.py': FIXED})
        self.r.commit('move the ledger', {'tests/bugs.tsv': HEADER
                                          + f'1\t{fix}\tcalc\tadd\ttests/test_calc.py\tunittest test_calc.Add.test_adds\t\n'
                                          + f'2\t{fix}\tcalc\tadd\t-\t-\tan old free-text note\n'})
        rc, out = self.r.ledger('--check')
        self.assertEqual(rc, 0, out)
        self.assertNotIn('PROVEN', out)
        self.assertNotIn('BAD NOTE', out)

    def test_editing_an_old_rows_words_on_a_pr_needs_no_new_note(self):
        fix = self.r.commit('calc: fix add', {'calc.py': FIXED,
                                              'tests/bugs.tsv': HEADER + 'x\tdeadbeef\tcalc\tadd\t-\t-\tan old free-text note\n'})
        self.r.commit('ledger: reword', {'tests/bugs.tsv': HEADER + 'x\tdeadbeef\tcalc\tadd, said better\t-\t-\tan old free-text note\n'})
        rc, out = self.r.ledger('--check', base=fix)
        self.assertEqual(rc, 0, out)
        self.assertNotIn('BAD NOTE', out)


if __name__ == '__main__':
    unittest.main()
