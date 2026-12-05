#!/usr/bin/env python3
"""The bug ledger: shows each fixed bug's test would have caught it.

A repo lists its fixed bugs in tests/bugs.tsv, one row each, with the columns
id, fix, area, bug, test, run and note (lines starting # are comments):

  fix   the fix: a commit, or #<PR> for a fix that is not merged yet
  test  the test files (or folders) the proof copies in, space separated,
        or - when the bug has no test; the note then says why, starting
        with one word of NOTES (config, docs, cluster, ci-only, candidate)
  run   which runner runs the test, and its arguments (RUNNERS):
          go <pkg> <regex>     go test -count=1 <pkg> -run <regex>
          unittest <id>...     python3 -m unittest <id>...
          tests-run <name>     tests/run <name>
          script <path>        sh tests/<path>
        A repo can add a runner in tests/bugs-runners.tsv (name, command
        with $1 $2... or $@, fail pattern; tab separated). The Check reads
        that file from the base commit only, so a row cannot name an
        arbitrary command and a PR cannot add a runner for itself.

The proof of a row: "before" is the fix's parent ("after" the fix). The
whole tree of each is exported with git archive, the row's test paths are
copied in from the checkout, and the runner runs in each, with
BUG_LEDGER_PROOF=before or after set. Before must fail on an assertion (the
runner's fail pattern; a test that cannot even run proves nothing) and
after must pass. A #<PR> row is proven on the PR's base and head while it is
the PR's own row, and later on the merge commit's first parent and the PR
head (or a squash commit's parent and the commit).

  ledger.py                prove every row with a test
  ledger.py 275 827        only the rows with these ids
  ledger.py --check        the _org bug-ledger Check (checks/_org/bug-ledger.sh)

--check: on a pull request (CI_BASE_SHA set), every commit the PR adds whose
subject or body has a fix word (FIX_WORDS) asks for a new row whose fix is
#<PR>; a PR with a fix commit and no such row is reported. A bug the PR
adds with no test must have a listed note. Rows whose bug, test or runner
changed since the base are proven. On a push (the base is HEAD's first
parent) only the #<PR> rows it merges are proven, on that merge: a commit's
row has the same trees as on its PR, which proved it. A #<PR> row is merged
when the default branch's first-parent line (on a PR, the base's) has
GitHub's "Merge pull request #<PR>" or squash commit "... (#<PR>)".

Prints one line a row and exits 1 when a proof or a rule did not hold. Needs
the repo's whole history. Runs as a plain script: python3, git, tar.
"""
import csv
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from io import BytesIO, StringIO
from pathlib import Path

FILE = 'tests/bugs.tsv'
RUNNERS_FILE = 'tests/bugs-runners.tsv'
COLUMNS = ['id', 'fix', 'area', 'bug', 'test', 'run', 'note']
# The words a row with no test starts its note with.
NOTES = ('config', 'docs', 'cluster', 'ci-only', 'candidate')
# A commit is a fix when its subject or body says so: the rule the first
# bugs.tsv files were built with (the platform repo docs/platform-shrink).
FIX_WORDS = re.compile(r'\b(fix(es|ed|ing)?|revert(s|ed)?|hotfix(es)?|regressions?|no longer|stop(s|ped)?)\b', re.I)
TIMEOUT = 1800
# Where a #<N> row's merge is looked for: the checked commit, or on a pull
# request its base (check() sets it).
MERGES = 'HEAD'

# name -> (argv with $1.. or $@, the fail pattern, the error pattern).
# A failing run counts as a failed assertion only when its output matches
# the fail pattern and not the error pattern; otherwise it is an error.
RUNNERS = {
    'go': (['go', 'test', '-count=1', '$1', '-run', '$2'], r'--- FAIL', r'\[(build|setup) failed\]|no Go files|no test files'),
    'unittest': (['python3', '-m', 'unittest', '$@'], r'failures=\d', r'errors=\d|Ran 0 tests'),
    'tests-run': (['tests/run', '$1'], r'(?m)^not ok|FAIL', None),
    'script': (['sh', 'tests/$1'], r'(?m)^not ok|FAIL', None),
}


def git(*args, cwd='.', check=True):
    r = subprocess.run(['git', *args], cwd=cwd, capture_output=True)
    if check and r.returncode:
        raise SystemExit(f'git {" ".join(args)}: {r.stderr.decode(errors="replace").strip()}')
    return r


def parse(text):
    """The rows of a bugs.tsv text, as dicts (missing columns are '')."""
    lines = [l for l in StringIO(text) if not l.startswith('#') and l.strip()]
    return [{k: (r.get(k) or '').strip() for k in COLUMNS} for r in csv.DictReader(lines, delimiter='\t')]


def rows_at(commit, path=FILE):
    """bugs.tsv as it is at COMMIT ([] when there is none)."""
    r = git('show', f'{commit}:{path}', check=False)
    return parse(r.stdout.decode()) if r.returncode == 0 else []


def runners(text):
    """RUNNERS plus a repo's own from bugs-runners.tsv TEXT."""
    out = dict(RUNNERS)
    for line in (text or '').splitlines():
        if not line.strip() or line.startswith('#'):
            continue
        name, cmd, fail = (line.split('\t') + ['', ''])[:3]
        if name.strip() and cmd.strip() and fail.strip() and name.strip() not in RUNNERS:
            out[name.strip()] = (cmd.split(), fail.strip(), None)
    return out


def argv(run, table):
    """The command a row's run asks for, or a reason why there is none."""
    words = run.split()
    if not words or words[0] not in table:
        return None, f'no runner {words[0] if words else "(empty)"}; runners: {" ".join(sorted(table))}'
    cmd, args = table[words[0]][0], words[1:]
    if words[0] == 'script' and (len(args) != 1 or args[0].startswith('/') or '..' in args[0].split('/')):
        return None, 'script takes one path under tests/'
    out = []
    for w in cmd:
        if w == '$@':
            out += args
            continue
        for i in range(len(args), 0, -1):
            w = w.replace(f'${i}', args[i - 1])
        if re.search(r'\$\d', w):
            return None, f'{words[0]} needs more arguments'
        out.append(w)
    return out, ''


def plain(p):
    return p and not p.startswith('/') and '..' not in p.split('/') and p not in ('.', '-')


def tree(commit, into):
    """COMMIT's whole tree, under INTO."""
    data = git('archive', '--format=tar', commit).stdout
    with tarfile.open(fileobj=BytesIO(data)) as t:
        t.extractall(into, filter='data')


def copy_tests(paths, into):
    """The row's test files and folders from the checkout, over INTO's."""
    for p in paths:
        src, dst = Path(p), Path(into) / p
        if src.is_symlink() or any(q.is_symlink() for q in src.parents):
            raise ValueError(f'{p} is a symlink')
        if dst.is_dir() and not dst.is_symlink():
            shutil.rmtree(dst)
        elif dst.exists() or dst.is_symlink():
            dst.unlink()
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_dir():
            shutil.copytree(src, dst, symlinks=True)
        else:
            shutil.copy2(src, dst)


def run(cmd, name, table, paths, root, side):
    """'pass', 'fail' (an assertion) or 'error', and the output's tail."""
    _, fail, error = table[name]
    pp = [str(root)] + sorted({str(Path(root) / (p if Path(p).is_dir() else str(Path(p).parent))) for p in paths})
    env = dict(os.environ, BUG_LEDGER_PROOF=side, PYTHONDONTWRITEBYTECODE='1',
               PYTHONPATH=os.pathsep.join(pp + [os.environ['PYTHONPATH']] if os.environ.get('PYTHONPATH') else pp))
    try:
        r = subprocess.run(cmd, cwd=root, env=env, capture_output=True, text=True, timeout=TIMEOUT)
    except FileNotFoundError as e:
        return 'error', f'cannot run {cmd[0]}: {e}'
    except subprocess.TimeoutExpired:
        return 'error', f'timed out after {TIMEOUT}s'
    out = (r.stdout or '') + (r.stderr or '')
    if r.returncode == 0:
        return ('error' if error and re.search(error, out) else 'pass'), out
    if re.search(fail, out) and not (error and re.search(error, out)):
        return 'fail', out
    return 'error', out


def resolve(fix, pr_rows):
    """(before, after) commits for a row's fix, or (None, why)."""
    if re.fullmatch(r'[0-9a-f]{7,40}', fix):
        r = git('rev-parse', '-q', '--verify', f'{fix}^{{commit}}', check=False)
        if r.returncode:
            return None, f'{fix} is not in this history'
        after = r.stdout.decode().strip()
        p = git('rev-parse', '-q', '--verify', f'{after}^', check=False)
        return ((p.stdout.decode().strip(), after), '') if p.returncode == 0 else (None, f'{fix} has no parent')
    m = re.fullmatch(r'#(\d+)', fix)
    if not m:
        return None, f'fix {fix!r} is neither a commit nor #<PR>'
    if pr_rows is not None:
        return pr_rows, ''
    n = m.group(1)
    # Merges on the default branch's own line only (its first parents; on a
    # PR, its base), made by GitHub: a plain commit whose subject cites a PR
    # or issue as "(#N)" is not that PR's squash merge.
    log = git('log', '--first-parent', '--format=%H %P%x09%ce%x09%s', MERGES, check=False).stdout.decode()
    for line in log.splitlines():
        shas, _, rest = line.partition('\t')
        committer, _, subject = rest.partition('\t')
        shas = shas.split()
        if committer != 'noreply@github.com':
            continue
        if len(shas) == 3 and re.match(rf'Merge pull request #{n}\b', subject):
            return (shas[1], shas[2]), ''
        if len(shas) == 2 and re.search(rf'\(#{n}\)\s*$', subject):
            return (shas[1], shas[0]), ''
    return None, f'no merge of PR #{n} on this branch yet'


def unmerged(fix):
    """Whether FIX is #<N> for a PR with no merge on this history yet."""
    return bool(re.fullmatch(r'#\d+', fix)) and resolve(fix, None)[0] is None


def prove(row, table, pr_pair=None):
    """(ok, line, detail) for one row."""
    label = f'#{row["id"]} {row["fix"][:8]}'
    paths = row['test'].split()
    bad = [p for p in paths if not plain(p) or not (Path(p).exists() or Path(p).is_symlink())]
    if bad:
        return False, f'NOT PROVEN  {label}  test path not in the checkout: {" ".join(bad)}', ''
    cmd, why = argv(row['run'], table)
    if not cmd:
        return False, f'NOT PROVEN  {label}  run {row["run"]!r}: {why}', ''
    pair, why = resolve(row['fix'], pr_pair)
    if not pair:
        return False, f'NOT PROVEN  {label}  {why}', ''
    name = row['run'].split()[0]
    with tempfile.TemporaryDirectory() as before, tempfile.TemporaryDirectory() as after:
        try:
            tree(pair[0], before)
            tree(pair[1], after)
            copy_tests(paths, before)
            copy_tests(paths, after)
        except ValueError as e:
            return False, f'NOT PROVEN  {label}  {e}', ''
        b, bout = run(cmd, name, table, paths, before, 'before')
        a, aout = run(cmd, name, table, paths, after, 'after')
    ok = b == 'fail' and a == 'pass'
    line = f'{"PROVEN" if ok else "NOT PROVEN"}  {label}  before fix: {b}, after: {a}  {row["run"]}'
    detail = ''
    if not ok:
        detail = '  before:\n' + '\n'.join('    ' + l for l in bout.strip().splitlines()[-25:])
        if a != 'pass':
            detail += '\n  after:\n' + '\n'.join('    ' + l for l in aout.strip().splitlines()[-25:])
    return ok, line, detail


def note_ok(row):
    word = re.split(r'[\s:;,(]', row['note'], maxsplit=1)[0]
    return word in NOTES


def key(row):
    return tuple(row[k] for k in COLUMNS)


def report(ok, line, detail):
    print(line, flush=True)
    if detail:
        print(detail, flush=True)
    return ok


def prove_all(ids):
    table = runners(Path(RUNNERS_FILE).read_text() if Path(RUNNERS_FILE).is_file() else '')
    rows = parse(Path(FILE).read_text())
    bad = 0
    for row in rows:
        if row['test'] in ('', '-') or (ids and row['id'] not in ids):
            continue
        bad += not report(*prove(row, table))
    return 1 if bad else 0


def check():
    """The _org Check: the PR rule, then the proof of every new row."""
    base = os.environ.get('CI_BASE_SHA', '')
    pr = bool(base)
    global MERGES
    if pr and git('cat-file', '-e', f'{base}^{{commit}}', check=False).returncode:
        print(f'the PR base {base[:12]} is not in this history (needs `# argo-ci history: full`)')
        return 1
    if not pr:
        p = git('rev-parse', '-q', '--verify', 'HEAD^', check=False)
        base = p.stdout.decode().strip() if p.returncode == 0 else ''
    head = git('rev-parse', 'HEAD').stdout.decode().strip()
    if pr:
        MERGES = base
    # The runner list: the base's file only (the Check put it in place with
    # ci_trusted; a hand run reads the base itself).
    rtext = git('show', f'{base}:{RUNNERS_FILE}', check=False).stdout.decode() if base else ''
    table = runners(rtext)
    now = parse(Path(FILE).read_text()) if Path(FILE).is_file() else []
    before = rows_at(base) if base else []
    # Added: a bug (id and fix) the base did not list. Re-proven: a row whose
    # bug, test or runner is new; an edit of its words alone proves nothing new.
    seen = {(r['id'], r['fix']) for r in before}
    proven = {(r['id'], r['fix'], r['test'], r['run']) for r in before}
    added = [r for r in now if (r['id'], r['fix']) not in seen]
    new = [r for r in now if (r['id'], r['fix'], r['test'], r['run']) not in proven]
    if not pr:
        # A push proves only the #<PR> rows it merges, on the merge: a
        # commit's row has the same before and after as on its PR, which
        # proved it then. (A file moved in whole is then not run again.)
        new = [r for r in new if re.fullmatch(r'#\d+', r['fix'])]
    bad = 0
    if pr:
        fixes = []
        for sha in git('rev-list', '--no-merges', f'{base}..{head}').stdout.decode().split():
            msg = git('log', '-1', '--format=%B', sha).stdout.decode()
            if FIX_WORDS.search(msg):
                fixes.append(f'{sha[:8]} {msg.splitlines()[0] if msg.strip() else ""}')
        # The PR's own rows: #<N> rows of a PR not merged on this history. A
        # merged PR's row that this PR only edits is not one (and is proven
        # on its merge below).
        mine = [r for r in added if unmerged(r['fix'])]
        if fixes and not mine:
            bad += 1
            print(f'NO ROW  this PR adds {len(fixes)} fix commit(s) and no {FILE} row with fix #<PR>:')
            for f in fixes:
                print(f'  {f}')
            print(f'  add a row: id, fix #<this PR>, area, bug, test, run, note (see {FILE} or the Engine\'s ledger.py)')
        elif fixes:
            print(f'{len(fixes)} fix commit(s); new row(s) with fix #<PR>: {" ".join("#" + r["id"] for r in mine)}')
        else:
            print('no fix commit in this PR')
    if not new and not added:
        print(f'no new or changed {FILE} rows' + ('' if Path(FILE).is_file() else f' (no {FILE} in this repo)'))
    for row in added if pr else []:
        # A new bug with no test: its note says why, from the list.
        if row['test'] in ('', '-'):
            if note_ok(row):
                print(f'NO TEST  #{row["id"]} {row["fix"][:8]}  note: {row["note"]}')
            else:
                bad += 1
                print(f'BAD NOTE  #{row["id"]} {row["fix"][:8]}  a row with no test needs a note starting with one of: {" ".join(NOTES)}')
    for row in new:
        if row['test'] in ('', '-'):
            continue
        pr_pair = (base, head) if pr and unmerged(row['fix']) else None
        bad += not report(*prove(row, table, pr_pair))
    return 1 if bad else 0


def main(args):
    if args[:1] == ['--check']:
        return check()
    if args[:1] in (['-h'], ['--help']):
        print(__doc__)
        return 0
    return prove_all(set(args))


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
