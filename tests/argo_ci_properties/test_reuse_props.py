"""Reusing a passing result (#545, #591): a Check that says
"# argo-ci reuse: tree" is not run again when an earlier commit of the same
PR passed it with the same inputs. github.sh's three helpers decide that:

  paths_tree_hash  a hash of the files under the Check's paths
  reuse_key        the Check's name, script, image and that hash, as one key
  reuse_lookup     the newest earlier commit whose result stands for the key

Each property states the rule over generated inputs and compares the real
shell with a model written from the rule. Before #591 none of the helpers
existed and nothing was reused, so each property fails there on an
assertion (a key or hash that never changes, a hit never found).

TreeOnlyGateProperties (#846) is about the other half: which Checks may say
"reuse: tree" at all. It runs repo-ci's own reading of a Check against the
render rule reuse-headers; before #846 there was no such rule, so the render
shipped any Check and the properties fail there on an assertion."""
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml
from hypothesis import example, given, settings, strategies as st

import props


def helper(name):
    """The shell text of github.sh's NAME, or None before #591."""
    try:
        return props.function(props.configmap('scripts.yaml', 'github.sh'), name)
    except KeyError:
        return None


def run(name, *args, shell=None):
    """NAME's output for ARGS, or '' when it does not exist (nothing reused,
    as before #591)."""
    src = helper(name)
    if src is None:
        return ''
    r = props.sh(src + name + ' "$@"', *args, shell=shell)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


# ---- reuse_lookup ------------------------------------------------------------

CHECK = 'lint'
KEYS = st.sampled_from(['k1', 'k2', 'k3'])
REPORT_ONLY = 'Report only, not enforced: x'


def lookup_model(name, key, prior):
    """The rule: the first commit (newest first) whose newest key marker for
    NAME carries KEY, and whose newest argo-ci/NAME was posted after that
    marker and passed for real (not a report-only pass)."""
    for c in prior:
        marks = [s for s in c['statuses'] if s['context'] == 'argo-ci-key/' + name]
        results = [s for s in c['statuses'] if s['context'] == 'argo-ci/' + name]
        if not marks or not results:
            continue
        m = max(marks, key=lambda s: s['id'])
        r = max(results, key=lambda s: s['id'])
        if (m['description'] == key and r['id'] > m['id'] and r['state'] == 'success'
                and not (r['description'] or '').startswith('Report only')):
            return f"{c['sha']} {r['target_url'] or ''}".strip()
    return ''


@st.composite
def priors(draw, key):
    """Up to four earlier commits, newest first. Each starts as a run that
    posted its key marker (KEY or another) and then a result for this Check,
    and goes on with more posts: a rerun's new marker, newer results, or
    another Check's. Ids rise in posting order, as GitHub's do; the list
    comes back in any order."""
    keys = st.one_of(st.just(key), KEYS, st.none())
    results = st.tuples(st.sampled_from(['success', 'failure', 'pending', 'error']),
                        st.sampled_from(['', 'Passed', REPORT_ONLY, None]))
    next_id = iter(range(1, 1000))
    out = []
    for i in range(draw(st.integers(0, 4))):
        url = st.sampled_from([f'run-{i}', None])

        def post(ctx, state, desc):
            return {'id': next(next_id), 'context': ctx, 'state': state, 'description': desc, 'target_url': draw(url)}
        statuses = [post('argo-ci-key/' + CHECK, 'success', draw(keys)), post('argo-ci/' + CHECK, *draw(results))]
        for kind in draw(st.lists(st.sampled_from(['marker', 'result', 'other']), max_size=4)):
            if kind == 'marker':
                statuses.append(post('argo-ci-key/' + CHECK, 'success', draw(keys)))
            elif kind == 'result':
                statuses.append(post('argo-ci/' + CHECK, *draw(results)))
            else:
                statuses.append(post(draw(st.sampled_from(['argo-ci/vet', 'argo-ci-key/vet'])), 'success', draw(keys)))
        out.append({'sha': f'c{i}', 'statuses': draw(st.permutations(statuses))})
    return out


@st.composite
def lookups(draw):
    key = draw(KEYS)
    return draw(priors(key)), key


def keyed(sha, key, result_state='success', result_desc='Passed', marker_id=1, result_id=2):
    return {'sha': sha, 'statuses': [
        {'id': marker_id, 'context': 'argo-ci-key/' + CHECK, 'state': 'success', 'description': key, 'target_url': None},
        {'id': result_id, 'context': 'argo-ci/' + CHECK, 'state': result_state, 'description': result_desc,
         'target_url': 'run-' + sha}]}


class ReuseLookupProperties(unittest.TestCase):
    """#591: an earlier pass stands for this commit exactly when its key
    marker matches and the pass was posted after the marker (the PR's second
    commit: a rerun that posted a new marker and died before its result left
    the old pass looking like one for the new key)."""

    @settings(report_multiple_bugs=False)  # explicit examples failing differently: one report
    @example(ask=([keyed('a', 'k1')], 'k1'), shell=props.shells()[0])
    @example(ask=([keyed('a', 'k1', result_desc=REPORT_ONLY), keyed('b', 'k1')], 'k1'), shell=props.shells()[0])
    @example(ask=([keyed('a', 'k2', marker_id=3, result_id=2), keyed('b', 'k2')], 'k2'), shell=props.shells()[0])
    @given(ask=lookups(), shell=st.sampled_from(props.shells()))
    def test_an_earlier_pass_is_reused_exactly_when_its_newest_marker_has_the_key_and_the_pass_came_after(self, ask, shell):
        prior, key = ask
        self.assertEqual(run('reuse_lookup', CHECK, key, json.dumps(prior), shell=shell),
                         lookup_model(CHECK, key, prior), prior)

    @settings(report_multiple_bugs=False)  # explicit examples failing differently: one report
    @example(ask=([keyed('a', 'k1', result_desc=REPORT_ONLY), keyed('b', 'k1')], 'k1'), shell=props.shells()[0])
    @example(ask=([keyed('a', 'k1', result_state='failure')], 'k1'), shell=props.shells()[0])
    @given(ask=lookups(), shell=st.sampled_from(props.shells()))
    def test_no_failed_pending_or_report_only_result_is_ever_reused(self, ask, shell):
        prior, key = ask
        hit = run('reuse_lookup', CHECK, key, json.dumps(prior), shell=shell)
        if hit:
            sha = hit.split()[0]
            c = next(c for c in prior if c['sha'] == sha)
            r = max((s for s in c['statuses'] if s['context'] == 'argo-ci/' + CHECK), key=lambda s: s['id'])
            self.assertEqual(r['state'], 'success')
            self.assertFalse((r['description'] or '').startswith('Report only'))


# ---- reuse_key ---------------------------------------------------------------

LINE = st.text('abcdefghij0123456789@:/.-', min_size=1, max_size=8)


class ReuseKeyProperties(unittest.TestCase):
    """#591: the key changes when, and only when, the Check's name, script,
    image or files under its paths change."""

    @settings(report_multiple_bugs=False)  # explicit examples failing differently: one report
    @example(a=('lint', 'echo a', 'i@1', 't'), b=('lint', 'echo b', 'i@1', 't'), shell=props.shells()[0])
    @given(a=st.tuples(LINE, LINE, LINE, LINE), b=st.tuples(LINE, LINE, LINE, LINE),
           shell=st.sampled_from(props.shells()))
    def test_two_keys_are_equal_exactly_when_name_script_image_and_tree_are(self, a, b, shell):
        def key(name, script, image, tree, d):
            f = Path(d) / 'check.sh'
            f.write_text(script)
            return run('reuse_key', name, str(f), image, tree, shell=shell)
        with tempfile.TemporaryDirectory() as d:
            ka, kb = key(*a, d), key(*b, d)
        self.assertEqual(ka == kb, a == b, (a, b, ka, kb))


# ---- paths_tree_hash -----------------------------------------------------------

FILE = st.sampled_from(['a.go', 'b.go', 'x/a.go', 'x/y/c.md', 'docs/r.md', 'go.mod', 'x/go.mod', 'c.txt'])
PATTERN = st.sampled_from(['*.go', '*.md', 'x/*', 'docs/*', 'go.mod', '*/go.mod', '**.md', 'nothing'])


def tree_hash(files, paths, shell=None):
    with tempfile.TemporaryDirectory() as d:
        def git(*a):
            subprocess.run(['git', '-C', d, '-c', 'user.email=a@b', '-c', 'user.name=a', *a],
                           check=True, capture_output=True)
        git('init', '-q')
        for f, body in files.items():
            p = Path(d) / f
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(body)
        git('add', '-A')
        git('commit', '-q', '--allow-empty', '-m', 'x')
        return run('paths_tree_hash', d, 'HEAD', paths, shell=shell)


def under(files, patterns):
    """The files a Check with these paths reads: patterns as repo-ci's
    touches(), * crossing / (fnmatch's * does too), ** the same as *."""
    if not patterns:
        return files
    pats = [p.replace('**', '*') for p in patterns]
    return {f: b for f, b in files.items() if any(fnmatch.fnmatchcase(f, p) for p in pats)}


class PathsTreeHashProperties(unittest.TestCase):
    """#591: the hash follows exactly the files under the Check's paths (all
    of the tree when it has none): a change elsewhere keeps a reused pass, a
    change under them, or a file added or removed there, never does."""

    @settings(report_multiple_bugs=False)  # explicit examples failing differently: one report
    @example(a={'a.go': '1', 'docs/r.md': '1'}, b={'a.go': '2', 'docs/r.md': '1'}, patterns=['*.go'], shell=props.shells()[0])
    @example(a={'a.go': '1', 'docs/r.md': '1'}, b={'a.go': '1', 'docs/r.md': '2'}, patterns=['*.go'], shell=props.shells()[0])
    @given(a=st.dictionaries(FILE, st.sampled_from(['1', '2']), min_size=1, max_size=5),
           b=st.dictionaries(FILE, st.sampled_from(['1', '2']), min_size=1, max_size=5),
           patterns=st.lists(PATTERN, max_size=3, unique=True), shell=st.sampled_from(props.shells()))
    def test_two_hashes_are_equal_exactly_when_the_files_under_the_paths_are(self, a, b, patterns, shell):
        paths = ' '.join(patterns)
        ha, hb = tree_hash(a, paths, shell), tree_hash(b, paths, shell)
        same = under(a, patterns) == under(b, patterns)
        self.assertEqual(ha == hb, same, (a, b, patterns, ha, hb))


# ---- the call-site gate and the render rule (#846) ----------------------------

PIN = 'postgres:16@sha256:' + '0' * 64
# Header lines as Check authors write them, with the spellings the Engine's
# sed and the rule's regex might read apart: no space after the colon, two,
# a trailing space, a capital, a second line, a near-miss of the prefix.
REUSE = ['# argo-ci reuse: tree', '# argo-ci reuse:tree', '# argo-ci reuse:  tree', '# argo-ci reuse: tree ',
         '# argo-ci reuse: Tree', '# argo-ci reuse: none', '#  argo-ci reuse: tree', '# argo-ci reuse: tree\r']
# sandbox twice: the lane where Services are read, so the Service rule is reached.
LANES = ['# argo-ci lane: plain', '# argo-ci lane: sandbox', '# argo-ci lane: vm', '# argo-ci lane:vm',
         '# argo-ci lane:  vm', '# argo-ci lane: vm ', '# argo-ci lane: sandbox']
SERVICES = [f'# argo-ci service: db {PIN} 5432', f'# argo-ci service:cache {PIN} 6379']
FETCHES = ['# argo-ci fetch: acme/web', '# argo-ci fetch:acme/web', '# argo-ci fetch:']
NAMES = ['lint', 'render', 'api-e2e', 'E2E', 'e2e.smoke', 'be2e', 'e2etest', 'login_e2e']
REPOS = ['acme.app', 'acme.e2e', 'acme.web']


@st.composite
def check_sets(draw):
    """A few Checks, each a script of header lines in any order: a lane,
    maybe reuse lines, Services and fetch lines, and a body."""
    out = {}
    for _ in range(draw(st.integers(1, 6))):
        key = f'{draw(st.sampled_from(REPOS))}.{draw(st.sampled_from(NAMES))}.sh'
        lines = [draw(st.sampled_from(LANES))]
        lines += draw(st.lists(st.sampled_from(REUSE), min_size=1, max_size=2))
        lines += draw(st.lists(st.sampled_from(SERVICES), max_size=2, unique=True))
        lines += draw(st.lists(st.sampled_from(FETCHES), max_size=1))
        lines = draw(st.permutations(lines))
        out[key] = '#!/bin/sh\n' + '\n'.join(lines) + '\nexit 0\n'
    return out


def engine_gate():
    """repo-ci's own reading of a Check (field(), from the clone step) and
    its reuse condition, with the PR known: a shell loop that prints, per
    file, whether the Engine would look for a pass to reuse, its lane and
    how many Service lines it reads."""
    src = props.engine('repo-ci.yaml').read_text()
    field = re.search(r'^\s*(field\(\) \{.*\})\s*$', src, re.M)[1]
    cond = re.search(r'if (\[ "\$\(field reuse\)" = tree \][^\n]*?\[ -n "\$reuse_pr" \]); then', src)[1]
    return (field + '\nfor path in "$@"; do\n  fetch=$(field fetch) lane=$(field lane) reuse_pr=1\n'
            f'  if {cond}; then g=open; else g=shut; fi\n'
            '  printf "%s\\t%s\\t%s\\n" "$g" "$lane" "$(grep -c "^# argo-ci service:" "$path")"\ndone\n')


def render_rule(checks):
    """The render's verdict on CHECKS in ci-checks: the keys reuse-headers
    fails, and those it lists as reusing. With no such rule (before #846)
    the render passes every Check and lists none."""
    rule = props.ROOT / 'tests/argo_ci_render/rules/reuse-headers.py'
    if not rule.exists():
        return set(), set()
    with tempfile.TemporaryDirectory() as d:
        f = Path(d, 'rendered.yaml')
        f.write_text(yaml.safe_dump({'apiVersion': 'v1', 'kind': 'ConfigMap',
                                     'metadata': {'name': 'ci-checks'}, 'data': checks}))
        r = subprocess.run([sys.executable, str(rule)], env=dict(os.environ, RENDERED=str(f)),
                           capture_output=True, text=True, timeout=60)
    failed = set(re.findall(r'^FAIL (\S+):', r.stdout, re.M))
    m = re.search(r'Checks reuse a passing result for an unchanged tree: (.*)$', r.stdout, re.M)
    if r.returncode not in (0, 1) or not m:
        raise RuntimeError(f'reuse-headers broke ({r.returncode}): {r.stdout[-500:]}{r.stderr[-1500:]}')
    listed = set() if m[1] == 'none' else set(m[1].split())
    return failed, listed


def own_name_e2e(key):
    return any(t.lower() == 'e2e' for t in re.split(r'[._-]', key.rsplit('.', 1)[0].split('.', 2)[-1]))


class TreeOnlyGateProperties(unittest.TestCase):
    """The Engine reuses a pass for any Check whose header says `reuse: tree`
    and that has no fetch line (repo-ci's clone step); its reuse condition
    does not look at the lane or Services. The render rule reuse-headers is
    what keeps a Check that is not tree-only from shipping with that header.

    Two facts of repo-ci's clone step are restated here, not run: a lane
    other than plain, sandbox or vm ends the run before the reuse condition
    ("lane must be plain, sandbox or vm"), and Services are read only in the
    sandbox lane (svc=$(services) under sandbox)."""

    def engine(self, checks, shell):
        with tempfile.TemporaryDirectory() as d:
            paths = []
            for k, text in checks.items():
                Path(d, k).write_text(text)
                paths.append(str(Path(d, k)))
            r = props.sh(engine_gate(), *paths, shell=shell)
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = [line.split('\t') for line in r.stdout.splitlines()]
        return {k: (g == 'open' and lane in ('plain', 'sandbox', 'vm'), lane, int(n))
                for k, (g, lane, n) in zip(checks, rows)}

    @settings(max_examples=40, report_multiple_bugs=False)
    @example(checks={'acme.app.cluster.sh': '# argo-ci lane: vm\n# argo-ci reuse: tree\n'},
             shell=props.shells()[0])
    @example(checks={'acme.web.api-e2e.sh': '# argo-ci lane: plain\n# argo-ci reuse:tree\n',
                     'acme.web.ledger.sh': f'# argo-ci lane: sandbox\n# argo-ci reuse: tree\n{SERVICES[0]}\n'},
             shell=props.shells()[0])
    @given(checks=check_sets(), shell=st.sampled_from(props.shells()))
    def test_a_check_the_engine_would_reuse_ships_only_if_it_reads_the_tree_alone(self, checks, shell):
        # #846 (d362cf94): reuse: tree was opt-in, but nothing stopped a VM
        # Check, a Check with a Service or an e2e Check from saying it, and
        # the Engine would then answer it with an old pass while the
        # machine, cluster or running system it tests had changed. Now the
        # render fails every Check the Engine would reuse (its own reading
        # of the header) whose lane is vm, that runs a Service, or that has
        # e2e in its own name.
        failed, _ = render_rule(checks)
        for k, (reuses, lane, services) in self.engine(checks, shell).items():
            if reuses and (lane == 'vm' or (lane == 'sandbox' and services) or own_name_e2e(k)):
                self.assertIn(k, failed, f'{k} ships though the Engine reuses it:\n{checks[k]}')

    @settings(max_examples=40, report_multiple_bugs=False)
    @example(checks={'acme.app.render.sh': '# argo-ci lane: plain\n# argo-ci reuse:  tree\n'},
             shell=props.shells()[0])
    @given(checks=check_sets(), shell=st.sampled_from(props.shells()))
    def test_the_checks_the_rule_lists_as_reusing_are_the_ones_the_engine_reuses(self, checks, shell):
        # #846 (d362cf94), its review fix: the rule reads the header as
        # the Engine does, so a value the Engine would not match fails
        # rather than reading as reuse. Each Check the rule lists as reusing
        # is one the Engine would reuse, and each the Engine would reuse is
        # listed or failed: never silently passed.
        failed, listed = render_rule(checks)
        got = self.engine(checks, shell)
        for k, (reuses, _, _) in got.items():
            if k in listed:
                self.assertTrue(reuses, f'{k} listed as reusing, but the Engine would not:\n{checks[k]!r}')
            elif reuses:
                self.assertIn(k, failed, f'the Engine reuses {k}, but the rule neither lists nor fails it:\n{checks[k]!r}')


if __name__ == '__main__':
    unittest.main()
