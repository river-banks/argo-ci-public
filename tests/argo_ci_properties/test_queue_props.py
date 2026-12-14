"""Properties of how a run gets through the queue: the clone that starts it,
the commit it tests, the priority it waits at, and the directory its Check
starts in.

The janitor property drives ci-janitor's real script against the fake
Kubernetes of test_janitor_props.py (its harness, imported, not copied).

Each property names the bug it would have caught (tests/bugs.tsv); the ledger runs
it on the code from just before that bug's fix and expects it to fail."""
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from functools import lru_cache
from pathlib import Path, PurePosixPath

from hypothesis import example, given, settings, strategies as st

import props
import test_janitor_props as JP

J = JP.J
cluster = JP.cluster


def setUpModule():
    # test_janitor_props's fake Kubernetes, served afresh: its own module's
    # teardown (when both modules run) removed its folder.
    shutil.rmtree(JP.TMP, ignore_errors=True)
    JP.TMP.mkdir(parents=True)
    JP.setUpModule()


def tearDownModule():
    JP.tearDownModule()
    JP.TMP.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- #416

def argo_templates():
    """(file, template) for every template of every Argo file of the Engine."""
    for p in props.product_files('.yaml'):
        try:
            ds = props.docs(p)
        except Exception:  # a kustomize patch or a Helm file
            continue
        for d in ds:
            if not isinstance(d, dict) or d.get('kind') not in (
                    'WorkflowTemplate', 'ClusterWorkflowTemplate', 'CronWorkflow', 'Workflow'):
                continue
            spec = d.get('spec') or {}
            spec = spec.get('workflowSpec', spec)
            for t in spec.get('templates') or []:
                yield p, t


@lru_cache(None)
def foreign_image_containers():
    """(where, container, fixed uid) for each main container whose image is
    a parameter (an image the watched repo picks, with its own WORKDIR) and
    whose pod runs as a uid the template fixes, not the image's own user."""
    out = []
    for p, t in argo_templates():
        uid = (t.get('securityContext') or {}).get('runAsUser')
        if uid is None:
            continue
        for key in ('container', 'script'):
            c = t.get(key)
            if c and '{{' in str(c.get('image', '')):
                out.append((f'{p.relative_to(props.ROOT)}:{t["name"]}', c, uid))
    return out


workdirs = st.one_of(
    st.sampled_from(['/home/circleci/project', '/root', '/app', '/home/node/app', '/usr/src/app']),
    st.lists(st.text('abcdefgh_-.', min_size=1, max_size=8).filter(lambda s: s not in ('.', '..')),
             min_size=1, max_size=4).map(lambda parts: '/' + '/'.join(parts)))


class WorkingDirProperties(unittest.TestCase):

    @settings(max_examples=25)
    @example('/home/circleci/project')
    @given(workdirs)
    def test_a_check_in_a_repos_image_starts_in_a_directory_the_pod_provides_whatever_its_workdir(self, workdir):
        # #416 (9286f29f): run-sandbox ran a cimg/* image (WORKDIR
        # /home/circleci/project, uid 3434's) as uid 65534 with no workingDir,
        # so the container never started: "failed to find initial working
        # directory ... permission denied", exit 128. The directory a Check
        # starts in must be one of the pod's own mounts, never the image's.
        found = foreign_image_containers()
        self.assertTrue(found, 'no template runs a parameterised image as a fixed uid: teach this test to find them')
        for where, c, uid in found:
            cwd = PurePosixPath(c.get('workingDir') or workdir)
            mounts = [PurePosixPath(m['mountPath']) for m in c.get('volumeMounts', [])]
            self.assertTrue(any(cwd == m or m in cwd.parents for m in mounts),
                            f'{where} (uid {uid}) starts in {cwd}, the image\'s WORKDIR, not one of its mounts '
                            f'{[str(m) for m in mounts]}')


# ---------------------------------------------------------------- #273

def seconds(v):
    """An Argo duration ('10s', '20m', '1h', 600) in seconds; None if unset."""
    if v is None or v == '':
        return None
    if isinstance(v, (int, float)) or str(v).isdigit():
        return int(v)
    total = 0
    for n, unit in re.findall(r'(\d+)([smh])', str(v)):
        total += int(n) * {'s': 1, 'm': 60, 'h': 3600}[unit]
    return total


@lru_cache(None)
def clone_bounds():
    """What bounds the clone step: its deadline, retries, backoff, the cap
    on starting a retry, and git's low-speed limit (bytes/s, seconds)."""
    t = props.template('repo-ci.yaml', 'clone')
    rs = t.get('retryStrategy') or {}
    backoff = rs.get('backoff') or {}
    c = t.get('script') or t.get('container') or {}
    env = {e['name']: str(e.get('value', '')) for e in c.get('env', []) if isinstance(e, dict)}
    src = str(c.get('source', ''))
    low_limit = int(env.get('GIT_HTTP_LOW_SPEED_LIMIT') or 0)
    low_time = int(env.get('GIT_HTTP_LOW_SPEED_TIME') or 0)
    # The first try of the fix set git's own config in the script instead.
    m = re.search(r'http\.lowSpeedLimit=(\d+)', src), re.search(r'http\.lowSpeedTime=(\d+)', src)
    if not low_limit and all(m):
        low_limit, low_time = int(m[0][1]), int(m[1][1])
    return {'deadline': seconds(t.get('activeDeadlineSeconds')), 'limit': int(rs.get('limit') or 0),
            'backoff': seconds(backoff.get('duration')) or 0, 'max': seconds(backoff.get('maxDuration')),
            'low_limit': low_limit, 'low_time': low_time}


def try_length(b, kind, secs, rate):
    """How long one try of clone runs. ok/fail: it ends by itself after
    SECS. stall: the transfer drops to RATE bytes/s after SECS, and git ends
    it only under its low-speed limit. hang: it never ends by itself. The
    pod's deadline cuts any of them."""
    if kind in ('ok', 'fail'):
        n = secs
    elif kind == 'stall':
        n = secs + b['low_time'] if b['low_limit'] and b['low_time'] and rate < b['low_limit'] else math.inf
    else:
        n = math.inf
    cut = b['deadline'] is not None and n > b['deadline']
    return (b['deadline'] if cut else n), (kind != 'ok' or cut)


def slot_held(b, tries):
    """Seconds the clone holds its slot, by Argo's retryStrategy: a failed
    try is followed by another while retries are left and maxDuration has
    not passed since the first started."""
    held = 0
    for i, (kind, secs, rate) in enumerate(tries):
        n, failed = try_length(b, kind, secs, rate)
        held += n
        if not failed or i >= b['limit'] or math.isinf(held):
            break
        if b['max'] is not None and held + b['backoff'] >= b['max']:
            break
        held += b['backoff']
    return held


tries = st.lists(st.tuples(st.sampled_from(['ok', 'fail', 'stall', 'hang']), st.integers(0, 3600),
                           st.integers(0, 999)), min_size=1, max_size=4)


class CloneBoundProperties(unittest.TestCase):

    @settings(max_examples=60)
    @example([('hang', 0, 0)])
    @given(tries)
    def test_a_clone_never_holds_its_slot_half_an_hour_however_its_tries_go(self, tries):
        # #273 (573ee0c9): clone had no deadline and no retry bound; on 17
        # Oct 2026 one ran 32 minutes holding a repo-ci slot. Whatever each
        # try does (ends, fails, stalls, hangs), the step ends within 30.
        # The time comes from the clone template's own deadline, retry and
        # low-speed settings; the rest is Argo's retryStrategy rule.
        b = clone_bounds()
        held = slot_held(b, tries)
        self.assertLessEqual(held, 30 * 60, f'tries {tries} hold the slot {held}s with {b}')

    @settings(max_examples=40)
    @given(st.integers(0, 3600), st.integers(0, 999))
    def test_a_git_transfer_that_stalls_fails_within_two_minutes_not_at_the_deadline(self, after, rate):
        # #273 (573ee0c9): a transfer trickling under 1 KB/s waited out the
        # whole clone. git now gives up on it (GIT_HTTP_LOW_SPEED_*, for
        # every git call, the PR merge-ref fetch too).
        b = clone_bounds()
        n, failed = try_length(dict(b, deadline=None), 'stall', after, rate)
        self.assertTrue(failed)
        self.assertLessEqual(n - after, 120, f'stalled at {rate} B/s: ends after {n - after}s with {b}')


# ---------------------------------------------------------------- #161

def scripts_function(name):
    for v in props.docs(props.engine('scripts.yaml'))[0]['data'].values():
        try:
            return props.function(v, name)
        except KeyError:
            continue
    return None


TIERS = {'TIER_URGENT': '10', 'TIER_CI_MAIN': '9', 'TIER_NORMAL': '1'}


def start_priority(repo, ref, ci_repo):
    """The priority the poller starts a run of REF at (no fast label, no
    fast paths): run_priority in scripts.yaml, or before Priority Tiers the
    poller's own case line."""
    fn = scripts_function('run_priority')
    stubs = (f'ci_repo() {{ {"true" if ci_repo else "false"}; }}\n'
             f'fast_repo() {{ {"true" if ci_repo else "false"}; }}\n'
             'gh_api() { echo "[]"; }\n')
    if fn:
        script = stubs + fn + 'run_priority "$1" "$2" deadbeef "[]"\n'
    else:
        text = props.engine('github-poller.yaml').read_text()
        m = re.search(r'case "\$ref" in pull/\*\) priority=.*?esac', text)
        if not m:
            raise KeyError('no start priority in github-poller.yaml')
        script = 'repo=$1 ref=$2\n' + m.group(0) + '\necho "$priority"\n'
    r = props.sh(script, repo, ref, env={**os.environ, **TIERS, 'FAST_LABEL': '', 'FAST_PATHS': ''})
    if r.returncode != 0 or not r.stdout.strip().lstrip('-').isdigit():
        raise RuntimeError(f'start priority of {ref}: {r.stdout!r} {r.stderr}')
    return int(r.stdout.strip())


VM_WAIT = f'Waiting for {J.VM_LOCK} lock'


class MainStarvationProperties(unittest.TestCase):

    def setUp(self):
        cluster.reset()

    @settings(max_examples=8)
    @given(waited=st.integers(61, 24 * 60), on_vm=st.booleans(), ci_repo=st.booleans(),
           prs=st.lists(st.integers(0, 24 * 60), min_size=1, max_size=3))
    def test_a_main_run_waiting_over_an_hour_is_never_below_a_pr_run(self, waited, on_vm, ci_repo, prs):
        # #161 (cbdc9f53): PR runs started at priority 1, default-branch runs
        # at 0, and Argo's semaphores go by priority, then age, so a steady
        # stream of PRs kept a platform main run queued 14 hours. However the
        # Engine does it (the janitor raising it then, Priority Tiers now), a
        # main run that has waited an hour is at no lower a priority than an
        # ordinary PR run, so PRs coming later can't pass it for ever.
        cluster.reset()  # once per example, not per test method
        repo = 'owner/app'
        main_p = start_priority(repo, 'main', ci_repo)
        pr_p = start_priority(repo, 'pull/7', ci_repo)
        if on_vm:
            J.workflow('ci-main', created=waited, priority=main_p, phase='Running', repo=repo,
                       nodes={'ci-main-1': {'phase': 'Pending', 'message': VM_WAIT}})
        else:
            J.waiting('ci-main', waited, priority=main_p, repo=repo)
        for i, age in enumerate(prs):
            J.waiting(f'ci-pr-{i}', age, priority=pr_p, repo=repo)
        JP.sweep()
        JP.settle()
        got = {n: (wf['spec'].get('priority') or 0) for (_, n), wf in cluster.workflows.items()}
        self.assertIn('ci-main', got, 'the main run was deleted')
        self.assertGreaterEqual(got['ci-main'], max(v for n, v in got.items() if n.startswith('ci-pr-')),
                                f'main waited {waited} min ({"VM" if on_vm else "slot"}); priorities {got}')

CI_REPO = 'org/ci'


def priority_at_start(repo, ref, labels, files):
    """run_priority in scripts.yaml, with its real ci_repo (fast_repo before
    Priority Tiers), CI_REPO's fast path infra/ci/ and the label
    ci-priority. FILES are the files GitHub lists for the PR or commit."""
    fns = ''.join(f for f in (scripts_function(n) for n in ('ci_repo', 'fast_repo', 'label_priority')) if f)
    listing = json.dumps([{'filename': f} for f in files])
    stub = ('gh_api() { case "$2" in */commits/*) printf \'%s\' "$COMMIT" ;; '
            '*page=1) printf \'%s\' "$LISTING" ;; *) echo "[]" ;; esac; }\n')
    script = stub + fns + scripts_function('run_priority') + 'run_priority "$1" "$2" deadbeef "$3"\n'
    r = props.sh(script, repo, ref, json.dumps(labels),
                 env={**os.environ, **TIERS, 'FAST_LABEL': 'ci-priority', 'FAST_PATHS': f'{CI_REPO}:infra/ci/',
                      'LISTING': listing, 'COMMIT': json.dumps({'files': json.loads(listing)})})
    if r.returncode != 0 or not r.stdout.strip().isdigit():
        raise RuntimeError(f'start priority of {repo} {ref}: {r.stdout!r} {r.stderr}')
    return int(r.stdout.strip())


# ---------------------------------------------------------------- #116

def git(*args, cwd=None):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@example.org', *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@lru_cache(None)
def clone_checkout():
    """clone's script from its fresh clone to just before the Checks are
    picked (touches()): the clone, the changed files and, since #116, the
    PR's merge commit."""
    src = props.template('repo-ci.yaml', 'clone')['script']['source']
    m = re.search(r'^[ \t]*rm -rf /work/src\n.*?(?=^[ \t]*# paths:|^[ \t]*touches\(\) \{)', src, re.M | re.S)
    if not m:
        raise KeyError('no clone in repo-ci.yaml clone')
    return m.group(0)


names = st.text('abcdefghij', min_size=1, max_size=6)


class MergeRefProperties(unittest.TestCase):

    @settings(max_examples=10)
    @given(base_files=st.lists(names, min_size=1, max_size=3, unique=True),
           pr_files=st.lists(names, min_size=1, max_size=3, unique=True))
    def test_a_prs_checks_see_every_file_its_base_branch_gained_after_it_was_cut(self, base_files, pr_files):
        # #116 (75ed3cc6): a PR's checks ran on its own head, so a PR cut
        # before main gained a file failed every check that read that file
        # (argo-ci/openbao-server, exit 2, on PRs 20, 21, 26 and 39). They
        # run on GitHub's merge of the PR into its base: the checked-out
        # tree holds the base's new files and the PR's own.
        pr_files = [f'pr-{f}' for f in pr_files]
        base_files = [f'base-{f}' for f in base_files]
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            up = d / 'up'
            up.mkdir()
            git('init', '-q', '-b', 'main', cwd=up)
            (up / 'README').write_text('r')
            git('add', '.', cwd=up)
            git('commit', '-q', '-m', 'root', cwd=up)
            git('checkout', '-q', '-b', 'pr', cwd=up)
            for f in pr_files:
                (up / f).write_text(f)
                git('add', f, cwd=up)
                git('commit', '-q', '-m', f, cwd=up)
            head = git('rev-parse', 'HEAD', cwd=up)
            git('checkout', '-q', 'main', cwd=up)
            for f in base_files:
                (up / f).write_text(f)
                git('add', f, cwd=up)
                git('commit', '-q', '-m', f, cwd=up)
            git('checkout', '-q', '--detach', 'main', cwd=up)
            git('merge', '-q', '--no-ff', '-m', 'merge', head, cwd=up)
            merge = git('rev-parse', 'HEAD', cwd=up)
            git('checkout', '-q', 'main', cwd=up)
            origin = d / 'gh' / 'o' / 'app.git'
            origin.parent.mkdir(parents=True)
            git('clone', '-q', '--bare', str(up), str(origin))
            git('push', '-q', str(origin), f'{head}:refs/pull/7/head', f'{merge}:refs/pull/7/merge', cwd=up)
            work = d / 'work'
            out = d / 'out'
            work.mkdir()
            out.mkdir()
            pr = {'head': {'sha': head}, 'mergeable': True, 'merge_commit_sha': merge,
                  'base': {'ref': 'main', 'repo': {'default_branch': 'main'}}}
            (d / 'pr.json').write_text(json.dumps(pr))
            stubs = (f'gh_api() {{ cat {d}/pr.json; }}\n'
                     f'set_status() {{ echo "$@" >>{out}/statuses; }}\n'
                     'sleep() { :; }\n'
                     'header="http.extraheader=X-Test: 1"\n')
            # /tmp/ first: the temp folders are under /tmp themselves.
            body = clone_checkout().replace('/tmp/', f'{out}/').replace('/work/', f'{work}/')
            env = {**os.environ, 'HOME': str(d), 'REPO': 'o/app', 'SHA': head, 'REF': 'pull/7',
                   'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': f'url.{(d / "gh").as_uri()}/.insteadOf',
                   'GIT_CONFIG_VALUE_0': 'https://github.com/'}
            r = props.sh('set -eu\n' + stubs + body, env=env)
            self.assertEqual(r.returncode, 0, f'the clone failed:\n{r.stdout}\n{r.stderr}')
            src = work / 'src'
            missing = [f for f in base_files + pr_files + ['README'] if not (src / f).exists()]
            self.assertEqual(missing, [], f'the checked-out tree lacks these (HEAD {git("rev-parse", "HEAD", cwd=src)}, '
                                          f'PR head {head}, merge {merge})')




class CiMainTierProperties(unittest.TestCase):

    @settings(max_examples=12, report_multiple_bugs=False)
    @given(labels=st.lists(st.sampled_from(['bug', 'ci-priority', 'docs']), max_size=2, unique=True),
           files=st.lists(st.sampled_from(['README.md', 'app/x.py', 'infra/ci/poller.yaml']), max_size=2, unique=True))
    @example(labels=[], files=[])
    @example(labels=[], files=['infra/ci/janitor.yaml'])
    def test_ci_mains_newest_commit_starts_above_an_ordinary_pr_and_below_an_urgent_one(self, labels, files):
        # #241 (c58d3a2b): CI's own default branch started at 0, below every
        # PR run at 1, and a main commit touching a fast path took the fast
        # lane at 10, so main's runs waited hours behind PRs (16 Oct 2026)
        # or, at 10 with a VM taken per check, starved Urgent PRs (17 Oct).
        # Whatever its labels or files, a run of CI's own default branch
        # starts strictly between an ordinary PR's run and an Urgent one's.
        ordinary = priority_at_start(CI_REPO, 'pull/7', [], ['app/x.py'])
        urgent = priority_at_start(CI_REPO, 'pull/8', ['ci-priority'], [])
        main = priority_at_start(CI_REPO, 'main', labels, files)
        # One assertion, so the old code's two ways to fail are one failure.
        self.assertTrue(ordinary < main < urgent,
                        f'main starts at {main} (files {files}); an ordinary PR at {ordinary}, an Urgent one at {urgent}')



class FastLaneProperties(unittest.TestCase):

    @staticmethod
    def priority(repo, ref, labels, files):
        # Before run_priority there was one PR priority, the poller's case line.
        if not scripts_function('run_priority'):
            return start_priority(repo, ref, False)
        return priority_at_start(repo, ref, labels, files)

    @settings(max_examples=16, report_multiple_bugs=False)
    @given(repo=st.sampled_from([CI_REPO, 'acme/other']),
           labels=st.lists(st.sampled_from(['bug', 'ci-priority', 'docs']), max_size=2, unique=True),
           files=st.lists(st.sampled_from(['README.md', 'app/x.py', 'infra/ci/poller.yaml', 'infra/cix.txt']),
                          max_size=3, unique=True))
    @example(repo=CI_REPO, labels=[], files=['infra/ci/poller.yaml'])
    @example(repo='acme/other', labels=['ci-priority'], files=[])
    def test_a_pr_with_the_fast_label_or_a_fast_path_starts_above_every_ordinary_pr_and_no_other_does(
            self, repo, labels, files):
        # #209 (dbf2f5e3): every PR run started at 1, so a fix to CI itself
        # waited in the queue it was fixing. The fast lane: a PR carrying
        # the fast label, or changing a path under one of its repo's fast
        # paths (here CI_REPO's infra/ci/), starts above every ordinary PR
        # run; any other PR, whatever its labels, files or repo, starts with
        # the ordinary ones (a path that only shares the prefix's letters,
        # infra/cix.txt, is not under it).
        ordinary = self.priority('acme/other', 'pull/1', [], ['app/x.py'])
        got = self.priority(repo, 'pull/7', labels, files)
        fast = 'ci-priority' in labels or (repo == CI_REPO and any(f.startswith('infra/ci/') for f in files))
        if fast:
            self.assertGreater(got, ordinary, f'{repo} pull/7 labels {labels} files {files}')
        else:
            self.assertEqual(got, ordinary, f'{repo} pull/7 labels {labels} files {files}')


class AgedOrderProperties(unittest.TestCase):

    def setUp(self):
        cluster.reset()

    @settings(max_examples=8)
    @given(ages=st.lists(st.integers(61, 24 * 60), min_size=2, max_size=4, unique=True),
           mains=st.lists(st.booleans(), min_size=4, max_size=4))
    def test_of_two_runs_waiting_over_an_hour_the_older_is_never_behind(self, ages, mains):
        # #190 (8165eb7b): ci-janitor raised only a default-branch run waiting
        # over an hour (to 2, above PR runs' 1), so an aged main run made
        # later passed PR runs that had waited longer, and those could wait
        # for ever. Now every aged run joins the same priority and creation
        # time breaks the tie. Argo's order: priority, then age. (A CI repo's
        # main starts in its own tier on purpose, so the repo here is not one.)
        cluster.reset()  # once per example, not per test method
        repo = 'acme/web'
        main_p = start_priority(repo, 'main', False)
        pr_p = start_priority(repo, 'pull/7', False)
        kinds = {}
        for i, age in enumerate(ages):
            name = f'ci-{"main" if mains[i] else "pr"}-{i}'
            kinds[name] = age
            J.waiting(name, age, priority=main_p if mains[i] else pr_p, repo=repo)
        JP.sweep()
        JP.settle()
        got = {n: (wf['spec'].get('priority') or 0) for (_, n), wf in cluster.workflows.items()}
        order = sorted(kinds, key=lambda n: (-got[n], -kinds[n]))
        self.assertEqual(order, sorted(kinds, key=lambda n: -kinds[n]), got)

if __name__ == '__main__':
    unittest.main()
