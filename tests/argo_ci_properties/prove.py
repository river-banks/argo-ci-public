#!/usr/bin/env python3
"""Shows that each property test would have caught its bug: runs the test
against the Engine as it was just before the fix (it must fail on an
assertion, not on an error) and as the fix left it (it must pass).

  python3 tests/argo_ci_properties/prove.py            every bug in bugs.tsv with a test
  python3 tests/argo_ci_properties/prove.py 275 623    only these bug ids

bugs.tsv's `history` column says where a fix's commit is:

- `here`: this repo's history (a bug fixed after the Engine was imported).
  Needs this checkout's full history.
- `upstream`: the history the Engine was imported from (commit 2007045 names
  it), before this repo existed. Give a checkout of it with full history as
  ARGO_CI_PROPS_HISTORY=<path>. Its Engine is laid out as this repo's
  engine/: UPSTREAM_PREFIX/engine/ (from 18 Oct 2026) or UPSTREAM_PREFIX/
  itself (before the move), and its image-build folders (*-image/ in
  UPSTREAM_IMAGES) go to image-builds/. Without ARGO_CI_PROPS_HISTORY these
  rows print SKIPPED and do not fail the run.

Prints one line per bug and exits 1 if any test did not fail before its fix
or did not pass after it."""
import csv
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from io import BytesIO
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
# What a test reads from a tree of this repo: the Product's folders. The
# harnesses the tests reuse (tests/...) always come from this checkout.
PATHS_HERE = ['engine', 'run-record']
# Where the Engine and its image builds lived in the upstream history.
UPSTREAM_PREFIX = 'infrastructure/argo-ci'
UPSTREAM_IMAGES = 'infrastructure'


def rows():
    with open(HERE / 'bugs.tsv', newline='') as f:
        return [r for r in csv.DictReader((l for l in f if not l.startswith('#')), delimiter='\t')]


def extract(repo, commit, paths, into):
    """The PATHS that COMMIT of REPO has, under INTO."""
    have = [p for p in paths if subprocess.run(['git', 'cat-file', '-e', f'{commit}:{p}'], cwd=repo,
                                                capture_output=True).returncode == 0]
    if not have:
        raise FileNotFoundError(f'none of {paths} at {commit} in {repo}')
    data = subprocess.run(['git', 'archive', '--format=tar', commit, *have], cwd=repo,
                          capture_output=True, check=True).stdout
    with tarfile.open(fileobj=BytesIO(data)) as t:
        t.extractall(into, filter='data')


def tree_here(commit, into):
    extract(REPO, commit, PATHS_HERE, into)


def tree_upstream(history, commit, into):
    """The upstream tree at COMMIT, laid out as this repo: engine/,
    run-record/ (once it had one) and image-builds/<name>-image/."""
    names = subprocess.run(['git', 'ls-tree', '--name-only', f'{commit}:{UPSTREAM_IMAGES}'], cwd=history,
                           capture_output=True, text=True).stdout.split()
    images = [f'{UPSTREAM_IMAGES}/{n}' for n in names if n.endswith('-image')]
    into = Path(into)
    with tempfile.TemporaryDirectory() as raw:
        extract(history, commit, [UPSTREAM_PREFIX, *images], raw)
        old = Path(raw) / UPSTREAM_PREFIX
        if (old / 'engine').is_dir():
            shutil.move(str(old / 'engine'), into / 'engine')
            if (old / 'run-record').is_dir():
                shutil.move(str(old / 'run-record'), into / 'run-record')
        else:
            # Before the move the whole folder was the Engine.
            shutil.move(str(old), into / 'engine')
        for img in images:
            src = Path(raw) / img
            if src.is_dir():
                (into / 'image-builds').mkdir(exist_ok=True)
                shutil.move(str(src), into / 'image-builds' / src.name)


def run(test, root):
    env = dict(os.environ, ARGO_CI_PROPS_ROOT=str(root), ARGO_CI_PROPS_PROFILE='prove', PYTHONDONTWRITEBYTECODE='1')
    r = subprocess.run([sys.executable, '-m', 'unittest', '-q', *test.split()], cwd=HERE, env=env,
                       capture_output=True, text=True, timeout=1800)
    tail = r.stderr.strip().splitlines()[-1] if r.stderr.strip() else ''
    if r.returncode == 0:
        # A skipped test passed nothing.
        return ('skip' if 'skipped=' in tail else 'pass'), r.stderr
    # A proof is a failed assertion. An error (the test could not even run
    # the old code: a function missing, a file moved) proves nothing.
    return ('fail' if 'failures=' in tail and 'errors=' not in tail else 'error'), r.stderr


def main(ids):
    history = os.environ.get('ARGO_CI_PROPS_HISTORY')
    if history and not (Path(history) / '.git').exists():
        print(f'ARGO_CI_PROPS_HISTORY={history} is not a git checkout', file=sys.stderr)
        return 2
    bad = skipped = 0
    for row in rows():
        if not row['test'] or row['test'] == '-' or (ids and row['id'] not in ids):
            continue
        where = row['history']
        if where not in ('here', 'upstream'):
            print(f'bugs.tsv: #{row["id"]} has history {where!r}, not here or upstream', file=sys.stderr)
            return 2
        if where == 'upstream' and not history:
            skipped += 1
            print(f'SKIPPED  #{row["id"]} {row["fix"][:8]}  fixed upstream: set ARGO_CI_PROPS_HISTORY to a checkout '
                  f'of that history to prove it  {row["test"]}', flush=True)
            continue
        with tempfile.TemporaryDirectory() as before, tempfile.TemporaryDirectory() as after:
            for commit, into in ((f'{row["fix"]}^', before), (row['fix'], after)):
                if where == 'here':
                    tree_here(commit, into)
                else:
                    tree_upstream(history, commit, into)
            b, bout = run(row['test'], before)
            a, aout = run(row['test'], after)
        ok = b == 'fail' and a == 'pass'
        bad += not ok
        print(f'{"PROVEN" if ok else "NOT PROVEN"}  #{row["id"]} {row["fix"][:8]}  before fix: {b}, after: {a}  {row["test"]}',
              flush=True)
        if not ok:
            print('  before:\n' + '\n'.join('    ' + l for l in bout.strip().splitlines()[-25:]))
            if a != 'pass':
                print('  after:\n' + '\n'.join('    ' + l for l in aout.strip().splitlines()[-25:]))
    if skipped:
        print(f'{skipped} rows fixed upstream not proven: ARGO_CI_PROPS_HISTORY is not set')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main(set(sys.argv[1:])))
