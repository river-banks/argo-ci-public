"""github-poller and ci-rerun against a fake GitHub and a fake Kubernetes.

run.sh runs this, in a container or in your shell; podbox.py moves the
pod's paths and ports to where any user can have them. Each test sets up
what GitHub shows, runs
the real script of github-poller's find step or of ci-rerun, as its
CronWorkflow gives it (its env from the workflow's parameters, its
mounts), and judges it by what reached GitHub and Kubernetes: the
commits the poller would start, the Statuses posted, the Workflows created.

The fake CI App has two installations that see eight repos between them;
the sample ci-checks (ci-checks/ here) has Checks for seven of them.
"""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock

import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fakes  # noqa: E402
import podbox  # noqa: E402

REPO = HERE.parents[1]
ENGINE = REPO / 'engine'
SEVEN = ['acme/platform', 'owner/app', 'owner/media',
         'owner/workflow', 'owner/docs', 'owner/plugin',
         'owner/labs']
# The App can see it, but the Config Repo has no Checks for it.
UNCHECKED = 'owner/no-checks'
ARGO_UI = 'https://argo.example'

# The pod's paths and the fakes' ports, set by setUpModule.
box = None
GITHUB_PORT = RECORD_PORT = None
# What the Overlay's record-send and record-url hold for the poll being run.
RECORD = {'send': '0', 'url': ''}
# What the Overlay's direct-route-login holds: empty, pull-host-1's direct route is off.
PULLHOST1 = {'login': '', 'repos': '', 'grace': '120', 'pull_only': ''}
PULLHOST1_LOGIN = 'argo-ci-pull-host-1[bot]'
gh = fakes.GitHub()
record = fakes.RunRecord()
kube = fakes.Kube()


def sha(repo, kind):
    return hashlib.sha1(f'{repo} {kind}'.encode()).hexdigest()


def run_name(repo, commit):
    return 'ci-' + repo.lower().replace('/', '-').replace('_', '-').replace('.', '-') + '-' + commit[:12]


def setUpModule():
    global box, GITHUB_PORT, RECORD_PORT
    box = podbox.Box('poller-test', ['/github-app', '/ci-checks', '/ci-limits', '/ci-scripts', '/verbs-config'])
    subprocess.run(['openssl', 'genrsa', '-out', str(box.root / 'app.pem'), '2048'], check=True, capture_output=True)
    GITHUB_PORT = box.serve(fakes.github_handler(gh))
    RECORD_PORT = box.serve(fakes.record_handler(record))
    box.serve_kube(fakes.kube_handler(kube))
    # The second github.sh waits after each Status it posts. The scripts'
    # longer waits, between tries, stay real.
    box.fake_sleep(only=1)


def tearDownModule():
    global box
    box.close()
    box = None


def cron(manifest, name=None):
    """A script template of a CronWorkflow (the first, or the one named),
    with what its pod would get."""
    doc = yaml.safe_load((ENGINE / manifest).read_text())
    spec = doc['spec']['workflowSpec']
    template = next(t for t in spec['templates'] if 'script' in t and name in (None, t['name']))
    params = {p['name']: p['value'] for p in spec['arguments']['parameters']}
    volumes = {v['name']: v for v in spec['volumes']}
    mounts = {m['mountPath']: volumes[m['name']] for m in template['script'].get('volumeMounts', [])}
    env = {}
    for e in template['script'].get('env', []):
        m = re.fullmatch(r'\{\{workflow\.parameters\.([\w-]+)\}\}', e['value'])
        env[e['name']] = fill(params[m[1]] if m else e['value'], '')
    return script_text(template), env, mounts


def script_text(template):
    """What TEMPLATE's script runs: its source, or the file under engine/ that
    source hands over to (find's /poller/find.sh is engine/poller/find.sh).
    An Engine from before #42 (cpu.py --engine) has find's inline."""
    source = template['script']['source']
    m = re.fullmatch(r'exec sh /(poller/[\w.-]+)', source.strip())
    return (ENGINE / m[1]).read_text() if m else source


def fill(text, namespace):
    """The Engine's kustomize vars, as an Overlay with this namespace fills them."""
    for var, value in [('CI_NAMESPACE', namespace), ('ARGO_UI', ARGO_UI), ('FAST_PATHS', ''),
                       ('TIER_URGENT', '10'), ('TIER_CI_MAIN', '9'), ('TIER_NORMAL', '1'),
                       ('RECORD_SEND', RECORD['send']), ('RECORD_URL', RECORD['url']), ('RECORD_PAGE_LINK', ''),
                       ('DIRECT_ROUTE_LOGIN', PULLHOST1['login']), ('DIRECT_ROUTE_REPOS', PULLHOST1['repos']),
                       ('DIRECT_ROUTE_GRACE', PULLHOST1['grace']), ('DIRECT_ROUTE_PULL_ONLY', PULLHOST1['pull_only']),
                       ('STALE_PR_DAYS', '30'), ('POLLER_SCHEDULE', '* * * * *'),
                       ('VERBS_SCHEDULE', VERBS_SCHEDULE[0])]:
        text = text.replace('$(' + var + ')', value)
    left = re.findall(r'\$\([A-Z_]+\)', text)
    assert not left, f'kustomize vars the test does not fill: {left}'
    return text


# The Overlay's verbs-schedule the tests fill in (VerbsTests changes it).
VERBS_SCHEDULE = ['*/3 * * * *']

# github-poller find's phases, in order (#893).
PHASES = ['setup', 'prefetch', 'statuses', 'loop', 'not_offered', 'cleanup', 'write_back']


def world(credentials='app', checks=()):
    """Eight repos; the App's two installations see them all; the stopgap
    token sees them on its second page of /user/repos, after 100 others."""
    gh.reset()
    kube.reset()
    record.reset()
    RECORD.update(send='0', url='')
    PULLHOST1.update(login='', repos='', grace='120', pull_only='')
    box.path('/tmp/record-failures').unlink(missing_ok=True)
    for r in SEVEN + [UNCHECKED]:
        gh.add_repo(fakes.Repo(r, sha(r, 'pr'), sha(r, 'main')))
    gh.installations = {
        11: {'account': 'acme', 'repos': ['acme/platform']},
        12: {'account': 'owner', 'repos': [r for r in SEVEN if r.startswith('owner/')] + [UNCHECKED]},
    }
    gh.user_repos = [f'elsewhere/repo-{i}' for i in range(100)] + SEVEN + [UNCHECKED]

    app = box.path('/github-app')
    shutil.rmtree(app, ignore_errors=True)
    app.mkdir()
    if credentials == 'app':
        (app / 'app-id').write_text('4242')
        shutil.copy(box.root / 'app.pem', app / 'private-key')
    else:
        (app / 'token').write_text(fakes.STOPGAP_TOKEN)

    target = box.path('/ci-checks')
    shutil.rmtree(target, ignore_errors=True)
    shutil.copytree(HERE / 'ci-checks', target)
    for key in checks:
        (target / key).write_text('# argo-ci lane: plain\ntrue\n')

    # No ci-limits by default: no start bound (start_bound sets one).
    shutil.rmtree(box.path('/ci-limits'), ignore_errors=True)

    scripts = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']
    box.path('/ci-scripts').mkdir(exist_ok=True)
    for key, text in scripts.items():
        (box.path('/ci-scripts') / key).write_text(box.point(text))


def run(manifest, namespace='argo-ci', name=None):
    source, env, mounts = cron(manifest, name)
    box.account(namespace)
    return box.run(fill(source, namespace), GITHUB_API=f'http://127.0.0.1:{GITHUB_PORT}',
                   **{'RECORD_RETRY_DELAY': '0', **env})


def poll_workflow(namespace='argo-ci'):
    """github-poller as Argo runs it: its find step, then (start being
    Argo's own resource step, not run here) each later step whose `when`
    holds on find's outputs. Returns the exit code of the first step that
    failed (0 if none), the commits find would start, and the log."""
    spec = yaml.safe_load((ENGINE / 'github-poller.yaml').read_text())['spec']['workflowSpec']
    templates = {t['name']: t for t in spec['templates']}
    groups = templates[spec['entrypoint']]['steps']
    assert groups[0][0]['template'] == 'find'
    outputs = templates['find'].get('outputs', {}).get('parameters', [])
    for o in outputs:
        box.path(o['valueFrom']['path']).unlink(missing_ok=True)
    find = run('github-poller.yaml', namespace, 'find')
    if find.returncode != 0:
        return find.returncode, None, find.stderr
    values = {o['name']: (box.path(o['valueFrom']['path']).read_text().strip() if box.path(o['valueFrom']['path']).exists()
                          else o['valueFrom']['default']) for o in outputs}
    rc, log = 0, find.stderr
    for group in groups[1:]:
        for step in group:
            # start and noticed are Argo's own (a resource and a suspend).
            if 'script' not in templates[step['template']]:
                continue
            when = re.sub(r'\{\{steps\.find\.outputs\.parameters\.([\w-]+)\}\}',
                          lambda m: values[m[1]], step.get('when', 'true == true'))
            left, op, right = when.split()
            assert op == '==', f'the test reads only "A == B" in when: {step}'
            if left != right:
                continue
            got = run('github-poller.yaml', namespace, step['template'])
            log += got.stderr
            rc = rc or got.returncode
    return rc, json.loads(find.stdout.strip().splitlines()[-1]), log


def poll(namespace='argo-ci'):
    rc, started, log = poll_workflow(namespace)
    if rc != 0:
        raise AssertionError(f'poll failed ({rc}):\n{log}')
    return started, log


def all_passed():
    """Every repo's PR head, main head and main's previous commit has CI's passed result."""
    bot = fakes.APP_SLUG + '[bot]'
    for name, r in gh.repos.items():
        r.main_history = [sha(name, 'h1')]
        for x in [r.main_sha, sha(name, 'pr'), sha(name, 'h1')]:
            gh.status(name, x, 'argo-ci/all', 'success', 'Passed', bot)


def alone(test):
    """Marks a test that compares real seconds: run.sh runs it by itself,
    after the classes it runs side by side. Check the order of the calls
    instead wherever that can tell the same thing."""
    test.alone = True
    return test


class Held:
    """While in use, one repo is slow until the others have got somewhere:
    GitHub answers each of its calls only once OTHERS other repos have made a
    call that COUNTS(method, path after the repo) takes, or after 8 s (the
    poller gives up on a read that is silent for 10). The slow repo is REPO,
    or else the first one the poll asks about. `early` is the other repos
    whose call had arrived when the slow repo's last prefetch read, its
    history, did."""

    def __init__(self, others, counts, repo=None):
        self.others, self.counts, self.repo = others, counts, repo
        self.arrived, self.early, self.all_there = set(), None, threading.Event()

    def __enter__(self):
        gh.on_request = self.on_request
        return self

    def __exit__(self, *exc):
        gh.on_request = None

    def on_request(self, method, path):
        m = re.fullmatch(r'/repos/([^/]+/[^/]+)(/.*)?', path)
        if not m:
            return
        repo, rest = m[1], m[2] or ''
        with gh.lock:
            self.repo = self.repo or repo
            if repo != self.repo:
                if self.counts(method, rest):
                    self.arrived.add(repo)
                if len(self.arrived) >= self.others:
                    self.all_there.set()
                return
            if rest == '/commits':
                self.early = set(self.arrived)
        self.all_there.wait(8)


def touched(repo):
    repo = repo.lower()
    return [c for c in gh.calls if c[1].lower().startswith(f'/repos/{repo}/') or c[1].lower() == f'/repos/{repo}']


def start_bound(cap, repo=None, made=(), minutes_ago=10):
    """ci-limits run-starts-per-hour = cap, and runs of repo, one per name in
    made, created minutes_ago (#1069)."""
    box.path('/ci-limits').mkdir(exist_ok=True)
    box.path('/ci-limits/run-starts-per-hour').write_text(str(cap))
    at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - minutes_ago * 60))
    for x in made:
        name = run_name(repo, sha(repo, x))
        kube.workflows['argo-ci', name] = {'metadata': {
            'name': name, 'resourceVersion': '1', 'creationTimestamp': at,
            'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'workflows.argoproj.io/phase': 'Succeeded',
                       'workflows.argoproj.io/completed': 'true'}}}


class MountTests(unittest.TestCase):
    def test_both_crons_get_what_the_test_puts_in_place(self):
        for manifest in ['github-poller.yaml', 'rerun.yaml']:
            _, _, mounts = cron(manifest)
            for path, kind, name in [('/github-app', 'secret', 'ci-github-app'),
                                     ('/ci-scripts', 'configMap', 'ci-scripts'),
                                     ('/ci-checks', 'configMap', 'ci-checks'),
                                     ('/ci-limits', 'configMap', 'ci-limits')]:
                with self.subTest(manifest=manifest, path=path):
                    got = mounts.get(path, {}).get(kind, {})
                    self.assertEqual(got.get('secretName' if kind == 'secret' else 'name'), name)

    def test_finds_script_is_the_file_its_configmap_serves(self):
        # Inline, it made the template too big for its pod's environment (#42).
        spec = yaml.safe_load((ENGINE / 'github-poller.yaml').read_text())['spec']['workflowSpec']
        find = next(t for t in spec['templates'] if t['name'] == 'find')
        self.assertEqual(find['script']['source'].strip(), 'exec sh /poller/find.sh')
        _, _, mounts = cron('github-poller.yaml', 'find')
        self.assertEqual(mounts['/poller']['configMap']['name'], 'ci-poller-script')
        generators = yaml.safe_load((ENGINE / 'kustomization.yaml').read_text())['configMapGenerator']
        [made] = [g for g in generators if g['name'] == 'ci-poller-script']
        self.assertEqual(made['files'], ['find.sh=poller/find.sh'])
        # Argo fills in {{...}} only inside a template, never in a mounted file.
        self.assertNotIn('{{', (ENGINE / 'poller/find.sh').read_text())


class PollerTests(unittest.TestCase):
    def assert_watches(self, repos, started):
        self.assertEqual(sorted({s['repo'] for s in started}), sorted(repos))
        self.assertEqual(sorted((s['repo'], s['ref']) for s in started),
                         sorted((r, ref) for r in repos for ref in ['main', 'pull/7']))
        for s in started:
            self.assertEqual(s['name'], run_name(s['repo'], s['sha']))
            self.assertEqual(s['sha'], sha(s['repo'], 'pr' if s['ref'] == 'pull/7' else 'main'))
        queued = sorted((r, x) for r, x, body in gh.posted
                        if body['context'] == 'argo-ci/all' and body['description'] == 'Queued')
        self.assertEqual(queued, sorted((s['repo'], s['sha']) for s in started))

    def test_the_seven_repos_with_checks_are_watched(self):
        for credentials in ['app', 'token']:
            with self.subTest(credentials=credentials):
                world(credentials)
                started, _ = poll()
                self.assert_watches(SEVEN, started)

    def test_a_repo_at_its_start_bound_waits_for_a_later_poll(self):
        # #1069: 16 runs of one repo in an hour took a worker down. A repo
        # that made run-starts-per-hour runs in the last hour starts no more;
        # its commits get "Queued" once (29 Nov 2026: 27 held heads showed
        # nothing for 90 minutes and looked dead) and no run, and the other
        # repos start as usual.
        world('app')
        repo = 'acme/platform'
        start_bound(2, repo, made=['old-1', 'old-2'])
        started, log = poll()
        self.assertEqual(sorted({s['repo'] for s in started}), sorted(r for r in SEVEN if r != repo))
        self.assertIn(f'run-starts-per-hour 2', log)
        held = [(x, b['context'], b['state'], b['description']) for r, x, b in gh.posted if r.lower() == repo]
        self.assertEqual(sorted(held), sorted((sha(repo, k), 'argo-ci/all', 'pending', 'Queued') for k in ['main', 'pr']), log)
        # Still held on the next poll: nothing posted again, nothing started.
        gh.posted.clear()
        started, log = poll()
        self.assertEqual([s for s in started if s['repo'] == repo], [], log)
        self.assertEqual([x for r, x, _ in gh.posted if r.lower() == repo], [], log)
        # Room again: both start, each with its first record (Time to Notice
        # and pushed-at, #894) and the run link on argo-ci/all. Review on #1116.
        start_bound(0)
        gh.posted.clear()
        started, log = poll()
        mine = [s for s in started if s['repo'] == repo]
        self.assertEqual(sorted(s['sha'] for s in mine), sorted(sha(repo, k) for k in ['main', 'pr']), log)
        for s in mine:
            self.assertNotEqual((s['notice'], s['pushed']), ('', ''), (s, log))
        linked = [(x, b['description']) for r, x, b in gh.posted
                  if r.lower() == repo and b['context'] == 'argo-ci/all' and b.get('target_url')]
        self.assertEqual(sorted(x for x, _ in linked), sorted(sha(repo, k) for k in ['main', 'pr']), log)

    def test_a_held_commit_whose_statuses_cant_be_read_gets_no_queued(self):
        # An empty read is not "no argo-ci/all": "Queued" over a final would
        # run a finished commit again. Review on #1116.
        world('app')
        repo = 'acme/platform'
        start_bound(2, repo, made=['old-1', 'old-2'])
        gh.fail_code.update({f'/repos/{repo}/commits/{sha(repo, k)}/statuses': (502, 'Server Error')
                             for k in ['main', 'pr']})
        started, log = poll()
        self.assertIn('run-starts-per-hour 2', log)
        self.assertEqual([x for r, x, _ in gh.posted if r.lower() == repo], [], log)

    def test_a_ci_priority_pr_starts_over_the_start_bound(self):
        # The project's rule: CI's own fixes never queue. A PR with the fast
        # label starts though its repo is at the bound; its main still waits.
        world('app')
        repo = 'acme/platform'
        gh.repos[repo].pulls[0]['labels'] = ['ci-priority']
        start_bound(2, repo, made=['old-1', 'old-2'])
        started, log = poll()
        self.assertEqual([(s['ref'], s['sha']) for s in started if s['repo'] == repo], [('pull/7', sha(repo, 'pr'))], log)
        self.assertIn('over the bound: its PR has ci-priority', log)

    def test_the_start_bound_counts_this_polls_starts_and_only_the_last_hour(self):
        world('app')
        repo = 'acme/platform'
        # One run in the last hour and one made two hours ago: one more
        # start fits under 2, so one of its two heads starts and one waits.
        start_bound(2, repo, made=['recent'])
        start_bound(2, repo, made=['older'], minutes_ago=120)
        started, log = poll()
        self.assertEqual(len([s for s in started if s['repo'] == repo]), 1, log)
        self.assertEqual(len([s for s in started if s['repo'] != repo]), 2 * (len(SEVEN) - 1), log)

    def test_the_start_bound_counts_the_starts_a_rerun_carries(self):
        # A ci-rerun re-run deletes its old run and takes its name, so it
        # carries the old starts (argo-ci/earlier-starts): one run object can
        # be several starts in the hour. Codex on #1076.
        world('app')
        repo = 'acme/platform'
        start_bound(2, repo, made=['rerun'])
        w = kube.workflows['argo-ci', run_name(repo, sha(repo, 'rerun'))]
        w['metadata']['annotations'] = {'argo-ci/earlier-starts': f'{int(time.time()) - 1200} {int(time.time()) - 7200}'}
        started, log = poll()
        self.assertEqual([s for s in started if s['repo'] == repo], [], log)

    def test_no_start_bound_when_it_is_zero(self):
        world('app')
        repo = 'acme/platform'
        start_bound(0, repo, made=['a', 'b', 'c'])
        started, _ = poll()
        self.assert_watches(SEVEN, started)

    def test_runs_start_in_their_priority_tier(self):
        # ADR 0014: Urgent (the label, in any Watched Repo), CI Main (the
        # default branch of CI's own repos: all of them with no fast-paths)
        # and Normal (a PR with neither). The numbers are the Overlay's.
        world('app')
        gh.repos['owner/app'].pulls[0]['labels'] = ['ci-priority']
        started, _ = poll()
        priority = {(s['repo'], s['ref']): s['priority'] for s in started}
        self.assertEqual(priority['owner/app', 'pull/7'], 10)
        self.assertEqual(priority['acme/platform', 'pull/7'], 1)
        self.assertEqual({v for (r, ref), v in priority.items() if ref == 'main'}, {9})

    def test_a_commit_with_a_run_costs_no_status_read(self):
        # 18 Oct 2026: find took 210 s of its 240 s because each poll read
        # the Statuses of every open PR and default branch, one call each,
        # one after another. A commit that already has a run is not read.
        world('app')
        started, _ = poll()
        self.assertEqual(len(started), 14)
        reads = lambda: [c for c in gh.calls if re.search(r'/commits/[0-9a-f]{40}/statuses', c[1])]
        self.assertEqual(len(reads()), 14)
        for s in started:
            kube.workflows['argo-ci', s['name']] = {'metadata': {
                'name': s['name'], 'resourceVersion': '1', 'labels': {'app.kubernetes.io/part-of': 'argo-ci'}}}
        gh.calls.clear()
        gh.posted.clear()
        started, _ = poll()
        self.assertEqual(started, [])
        self.assertEqual(reads(), [])
        self.assertEqual(gh.posted, [])

    def test_a_repo_with_no_checks_gets_no_run_and_no_status(self):
        for credentials in ['app', 'token']:
            with self.subTest(credentials=credentials):
                world(credentials)
                started, _ = poll()
                self.assertNotIn(UNCHECKED, {s['repo'] for s in started})
                self.assertEqual([p for p in gh.posted if p[0] == UNCHECKED], [])
                self.assertEqual(touched(UNCHECKED), [])

    def test_adding_checks_is_the_only_step(self):
        for credentials in ['app', 'token']:
            with self.subTest(credentials=credentials):
                world(credentials, checks=['owner.no-checks.lint.sh'])
                started, _ = poll()
                self.assert_watches(SEVEN + [UNCHECKED], started)

    def test_an_org_check_watches_every_visible_repo_but_archived_ones(self):
        for credentials in ['app', 'token']:
            with self.subTest(credentials=credentials):
                world(credentials, checks=['_org.gitleaks.sh'])
                started, _ = poll()
                self.assert_watches(SEVEN + [UNCHECKED], started)
        world('app', checks=['_org.gitleaks.sh'])
        gh.repos[UNCHECKED].archived = True
        started, _ = poll()
        self.assert_watches(SEVEN, started)

    def test_ring_keys_are_not_owners(self):
        # _org and _type- keys with extra dots must not name a phantom repo.
        world('app', checks=['_type-go.lint.sh', '_org.a.b.sh', '_type-go.x.y.sh'])
        started, _ = poll()
        self.assert_watches(SEVEN, started)

    def test_checks_for_a_repo_ci_cannot_see_start_nothing(self):
        # A repo dropping out of the watched set (lost access, a typo in a
        # key) gets no run and no Status, the repos CI can see are still
        # polled, and then the poll fails, naming it once, so
        # ArgoCICronFailing fires instead of the repo going quiet.
        world('app', checks=['someone.else.lint.sh', 'someone.else.unit.sh'])
        rc, started, log = poll_workflow()
        self.assertNotEqual(rc, 0, log)
        self.assert_watches(SEVEN, started)
        self.assertEqual(touched('someone/else'), [])
        self.assertEqual([p for p in gh.posted if p[0] == 'someone/else'], [])
        self.assertEqual(log.count("not watched: someone/else has Checks but CI can't see it"), 1, log)
        self.assertNotIn('not watched: owner/', log)

    def test_a_dotted_repo_name_marks_only_its_own_repo(self):
        # GitHub allows dots in repo names, and a key is <owner>.<repo>.<check>.sh,
        # so owner.foo.bar.lint.sh is foo.bar's Check "lint", not foo's
        # "bar.lint" (repo-ci takes no dots in a Check's name).
        for checks, watched in [(['owner.foo.bar.lint.sh'], ['owner/foo.bar']),
                                (['owner.foo.lint.sh'], ['owner/foo']),
                                (['owner.foo.bar.lint.sh', 'owner.foo.lint.sh'],
                                 ['owner/foo', 'owner/foo.bar'])]:
            with self.subTest(checks=checks):
                world('app', checks=checks)
                for r in ['owner/foo', 'owner/foo.bar']:
                    gh.add_repo(fakes.Repo(r, sha(r, 'pr'), sha(r, 'main')))
                    gh.installations[12]['repos'].append(r)
                started, _ = poll()
                self.assert_watches(SEVEN + watched, started)
                for r in {'owner/foo', 'owner/foo.bar'} - set(watched):
                    self.assertEqual(touched(r), [])

    def test_an_archived_repo_is_not_watched(self):
        world('app')
        gh.repos['owner/docs'].archived = True
        # Archived is a choice, not lost access: logged, and the poll passes.
        started, log = poll()
        self.assert_watches([r for r in SEVEN if r != 'owner/docs'], started)
        self.assertIn('not watched: owner/docs is archived', log)

    def test_a_commit_ci_has_posted_on_is_not_started_again(self):
        world('app')
        gh.status('acme/platform', sha('acme/platform', 'pr'), 'argo-ci/gitleaks',
                  'success', 'Passed', fakes.APP_SLUG + '[bot]')
        started, _ = poll()
        self.assertNotIn(('acme/platform', 'pull/7'), {(s['repo'], s['ref']) for s in started})
        self.assertIn(('acme/platform', 'main'), {(s['repo'], s['ref']) for s in started})

    # Head reconcile (#401, story 12): every head ends with a result or a
    # live run, and a merged commit that was never a head is ended as
    # superseded.
    def test_commits_merged_between_polls_end_as_superseded(self):
        world('app')
        repo = 'acme/platform'
        r = gh.repos[repo]
        new, mid, seen, old = (sha(repo, f'merged-{i}') for i in range(4))
        r.main_history = [new, mid, seen, old]
        # CI posted on `seen` (it was a head once); `old` is older still.
        gh.status(repo, seen, 'argo-ci/all', 'success', 'Passed', fakes.APP_SLUG + '[bot]')
        poll()
        ended = {x: body for rp, x, body in gh.posted if rp == repo and x in (new, mid, seen, old)}
        self.assertEqual(set(ended), {new, mid})
        for body in ended.values():
            self.assertEqual((body['context'], body['state']), ('argo-ci/all', 'error'))
            self.assertIn(f'Superseded by {sha(repo, "main")[:12]}', body['description'])
        self.assertIn(run_name(repo, sha(repo, 'main')), ended[new]['target_url'])
        # Caught up: the next poll posts nothing on them.
        gh.posted.clear()
        poll()
        self.assertEqual([x for rp, x, _ in gh.posted if x in (new, mid)], [])

    def test_a_ci_result_past_the_first_page_of_statuses_still_counts(self):
        world('app')
        repo = 'acme/platform'
        new, seen = sha(repo, 'merged-0'), sha(repo, 'merged-1')
        gh.repos[repo].main_history = [new, seen]
        gh.status(repo, seen, 'argo-ci/all', 'success', 'Passed', fakes.APP_SLUG + '[bot]')
        for i in range(100):
            gh.status(repo, seen, f'other/{i}', 'success', 'ok', 'other-bot[bot]')
        poll()
        self.assertEqual([x for rp, x, _ in gh.posted if x == seen], [])

    def test_a_merged_commit_with_a_run_or_older_than_a_day_is_left_alone(self):
        world('app')
        repo = 'acme/platform'
        r = gh.repos[repo]
        with_run, stale = sha(repo, 'merged-run'), sha(repo, 'merged-stale')
        r.main_history = [with_run, stale]
        r.commit_age[stale] = 3 * 86400
        kube.workflows['argo-ci', run_name(repo, with_run)] = {'metadata': {
            'name': run_name(repo, with_run), 'resourceVersion': '1', 'labels': {'app.kubernetes.io/part-of': 'argo-ci'}}}
        poll()
        self.assertEqual([x for rp, x, _ in gh.posted if x in (with_run, stale)], [])

    def test_a_commit_status_that_cannot_be_read_is_not_ended(self):
        world('app')
        repo = 'acme/platform'
        merged = sha(repo, 'merged-unread')
        gh.repos[repo].main_history = [merged]
        gh.fail.add(f'/repos/{repo}/commits/{merged}/statuses')
        poll()
        self.assertEqual([x for rp, x, _ in gh.posted if x == merged], [])

    def lost(self, state='pending', description='Running 2/5', minutes=20):
        world('app')
        repo = 'acme/platform'
        head = sha(repo, 'pr')
        gh.status(repo, head, 'argo-ci/all', state, description, fakes.APP_SLUG + '[bot]')
        then = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        gh.repos[repo].statuses[head][-1]['created_at'] = then.strftime('%Y-%m-%dT%H:%M:%SZ')
        return repo, head

    def test_a_head_pending_with_no_run_is_queued_again(self):
        repo, head = self.lost()
        started, log = poll()
        self.assertIn((repo, 'pull/7'), {(s['repo'], s['ref']) for s in started})
        self.assertIn((repo, head, 'argo-ci/all', 'pending', 'Queued again: its run was lost'),
                      [(rp, x, b['context'], b['state'], b['description']) for rp, x, b in gh.posted])
        self.assertIn('queued again', log)

    def test_a_head_queued_again_is_started_without_a_second_post(self):
        repo, head = self.lost(description='Queued again: its run was lost')
        started, _ = poll()
        self.assertIn((repo, 'pull/7'), {(s['repo'], s['ref']) for s in started})
        self.assertEqual([b for rp, x, b in gh.posted if x == head], [])

    def test_a_head_queued_again_after_a_failed_start_is_tried_again_despite_older_history(self):
        # An earlier Running status stays in the history; only the newest
        # argo-ci/all status says whether the commit has a run.
        repo, head = self.lost(description='Running 2/5', minutes=40)
        gh.status(repo, head, 'argo-ci/all', 'pending', 'Queued again: its run was lost', fakes.APP_SLUG + '[bot]')
        started, _ = poll()
        self.assertIn((repo, 'pull/7'), {(s['repo'], s['ref']) for s in started})

    def test_a_pending_head_is_left_while_it_is_fresh_final_or_has_a_live_vm_run(self):
        for what, make in [('fresh', lambda: self.lost(minutes=2)),
                           ('final', lambda: self.lost(state='success', description='Passed')),
                           ('vm run', lambda: self.lost())]:
            with self.subTest(what):
                repo, head = make()
                if what == 'vm run':
                    kube.workflows['argo-ci', run_name(repo, head) + '-vm'] = {'metadata': {
                        'name': run_name(repo, head) + '-vm', 'resourceVersion': '1',
                        'labels': {'app.kubernetes.io/part-of': 'argo-ci',
                                   'argo-ci/parent': run_name(repo, head)}}}
                started, _ = poll()
                self.assertNotIn((repo, 'pull/7'), {(s['repo'], s['ref']) for s in started})
                self.assertEqual([b for rp, x, b in gh.posted if x == head], [])

    def test_the_poll_fails_when_github_cannot_list_the_repos(self):
        for credentials, path in [('app', '/app/installations'), ('token', '/user/repos')]:
            with self.subTest(credentials=credentials):
                world(credentials)
                gh.fail.add(path)
                rc, _, log = poll_workflow()
                self.assertNotEqual(rc, 0, log)
                self.assertEqual(gh.posted, [])

    def test_the_poll_fails_when_ci_can_see_no_repo_at_all(self):
        # A total loss of access (no installation gives a token, the App is
        # on no account, the token reaches nothing) fails the poll, so
        # ArgoCICronFailing fires, rather than pass with nothing to do.
        def no_tokens():
            gh.fail.update({'/app/installations/11/access_tokens', '/app/installations/12/access_tokens'})

        def no_installations():
            gh.installations = {}

        def no_user_repos():
            gh.user_repos = []

        for credentials, lose in [('app', no_tokens), ('app', no_installations), ('token', no_user_repos)]:
            with self.subTest(credentials=credentials, lose=lose.__name__):
                world(credentials)
                lose()
                rc, _, log = poll_workflow()
                self.assertNotEqual(rc, 0, log)
                self.assertIn('CI can see no repo', log)
                self.assertEqual(gh.posted, [])

    def test_a_commit_with_hundreds_of_statuses_still_updates_the_flaky_list(self):
        # #827: a commit's whole status list went to jq as one argument, and
        # past 128 KiB jq failed ("Argument list too long"), so the poller
        # logged "couldn't read the statuses" every poll and the flaky list
        # never saw that commit. GitHub's statuses each carry about a
        # kilobyte of creator links, padded in here.
        world('app')
        repo, head = 'acme/platform', sha('acme/platform', 'pr')
        kube.configmaps['argo-ci', 'ci-flaky'] = {}
        bot = fakes.APP_SLUG + '[bot]'
        for i in range(6):
            for n in range(25):
                gh.status(repo, head, f'argo-ci/pad-{i}', 'pending', f'Running step {n}', bot)
            gh.status(repo, head, f'argo-ci/pad-{i}', 'success', 'Passed', bot)
        gh.status(repo, head, 'argo-ci/lint', 'failure', 'Failed', bot)
        gh.status(repo, head, 'argo-ci/lint', 'success', 'Passed', bot)
        for s in gh.repos[repo].statuses[head]:
            s['creator']['avatar_url'] = 'https://avatars.example/' + 'x' * 1000
        _, log = poll()
        self.assertNotIn('Argument list too long', log)
        self.assertNotIn("couldn't read the statuses", log)
        self.assertIn('acme.platform.lint', kube.configmaps['argo-ci', 'ci-flaky'])

    def test_an_empty_repo_costs_one_read_and_logs_no_error(self):
        # #827: a repo with no commits answered 409 to the branch head and
        # again to the history walk, every poll, each logged as an error.
        world('app', checks=['owner.empty-one.lint.sh'])
        empty = gh.add_repo(fakes.Repo('owner/empty-one', sha('owner/empty-one', 'pr'), ''))
        empty.pulls, empty.empty = [], True
        gh.installations[12]['repos'].append('owner/empty-one')
        started, log = poll()
        self.assert_watches(SEVEN, started)
        self.assertEqual(len([c for c in touched('owner/empty-one') if '/commits' in c[1]]), 1)
        self.assertNotIn('HTTP 409', log)

    @alone
    def test_repos_with_no_new_commit_cost_the_loop_no_github_round_trip(self):
        # #827: the per-repo loop read each head's Statuses and the default
        # branch's history one repo after another, about 1.4 s a repo, so 53
        # repos made the poll longer than its 2-minute cycle. The reads that
        # don't depend on one another are made up front, many at a time,
        # and the loop over repos with nothing new waits on none of them.
        world('app')
        all_passed()
        gh.delay = 1
        try:
            started, log = poll()
        finally:
            gh.delay = 0
        self.assertEqual(started, [])
        at = [int(s) for s in re.findall(r'^poll: \S+, \d+ open PRs, (\d+)s in$', log, re.M)]
        self.assertEqual(len(at), 7)
        # Each repo is looked at as its reads land (#827 step 3), so the
        # loop's own time is what it takes after the last read landed.
        self.assertLessEqual(int(box.path('/tmp/phase-loop').read_text()), 2, log)

    def test_a_slow_repo_holds_up_no_other_repos_loop(self):
        # #827 step 3: the loop began only once every repo's reads had
        # landed, so one slow GitHub answer held up every repo (timing
        # read 8, 24 Nov 2026: 3 of the 10 runs over 100 s spent 72-83 s
        # in the prefetch, and the other 7 began their 48-89 s loop only
        # after 40-60 s of reads). Now each repo is looked at as soon as
        # its own reads land. Here app's reads wait for the loop to reach the
        # six other repos: each has a PR head that never ran, on which the
        # loop posts Queued. A loop that waited for app's reads would post
        # none of them before app's last read.
        world('app')
        all_passed()
        others = [r for r in SEVEN if r != 'owner/app']
        for r in others:
            del gh.repos[r].statuses[sha(r, 'pr')]
        with Held(len(others), lambda method, rest: method == 'POST' and rest.startswith('/statuses/'), 'owner/app') as held:
            started, log = poll()
        self.assertEqual(sorted(s['repo'] for s in started), sorted(others), log)
        self.assertEqual(sorted(held.early), sorted(others), log)

    def test_a_slow_repo_holds_up_no_other_repos_prefetch(self):
        # #827: the prefetch ran 12 repos at a time and waited for all 12
        # before the next 12, so each batch took as long as its slowest
        # repo (prefetch p95 60 s, mean 31 s, 24 Nov 2026). Now a repo
        # starts as soon as any of the 12 ends. Here the reads of one repo of
        # 25, the first asked about (so it is in the first 12, wherever the
        # poll starts), wait until each other repo's first read has come.
        # Batches would make the second 12 wait for the slow repo, so its last
        # read would come before their first.
        more = [f'owner/many-{i}' for i in range(18)]
        world('app', checks=[r.replace('/', '.') + '.lint.sh' for r in more])
        for name in more:
            gh.add_repo(fakes.Repo(name, sha(name, 'pr'), sha(name, 'main')))
            gh.installations[12]['repos'].append(name)
        all_passed()
        with Held(24, lambda method, rest: True) as held:
            started, log = poll()
        self.assertEqual(started, [])
        self.assertRegex(log, r'prefetched 25 repos')
        self.assertEqual(sorted(held.early), sorted(r for r in SEVEN + more if r != held.repo), log)

    def test_a_stalled_github_read_gives_up_and_is_asked_again(self):
        # #827: after step 3 the slow polls each lost 11-35 s to one GitHub
        # read that stalled, on a repo with 0 or 1 PRs (timing read 9,
        # 25 Nov 2026), while a read gave up only after 60 s. A poller read
        # that has sent nothing for 10 s now gives up and is asked once
        # more, so a read that stalls costs about 11 s, not the stall. Here app's first
        # read of its default branch's head stalls for 20 s: a read that waited
        # that long would get its answer, and not be asked again.
        world('app')
        all_passed()
        gh.stall_once = {'/repos/owner/app/commits/main': 20}
        try:
            started, log = poll()
        finally:
            gh.stall_once = {}
        self.assertEqual(started, [])
        self.assertEqual(sorted(re.findall(r'^poll: (\S+), \d+ open PRs, \d+s in$', log, re.M)), sorted(SEVEN), log)
        heads = [c for c in touched('owner/app') if c[1] == '/repos/owner/app/commits/main']
        self.assertEqual(len(heads), 2, log)

    def test_repo_names_match_whatever_their_case(self):
        # GitHub's names are case-insensitive. The poller uses the key's
        # spelling, which repo-ci builds its prefix from.
        for credentials in ['app', 'token']:
            with self.subTest(credentials=credentials):
                world(credentials, checks=['owner.mixed-case.lint.sh'])
                gh.add_repo(fakes.Repo('Owner/Mixed-Case', sha('owner/mixed-case', 'pr'),
                                       sha('owner/mixed-case', 'main')))
                gh.installations[12]['repos'].append('Owner/Mixed-Case')
                gh.user_repos.append('Owner/Mixed-Case')
                started, _ = poll()
                self.assert_watches(SEVEN + ['owner/mixed-case'], started)


class MadeByFindTests(unittest.TestCase):
    """#1265: find makes each run as soon as it decides, not the start step
    once the whole find has ended; start makes only those find couldn't."""

    @staticmethod
    def same(made):
        """A Workflow find made, as its create sent it."""
        made = json.loads(json.dumps(made))
        for k in ('uid', 'resourceVersion'):
            made['metadata'].pop(k, None)
        return made

    def test_find_makes_the_start_templates_own_workflow(self):
        world('app')
        gh.repos['owner/app'].pulls[0]['labels'] = ['ci-priority']
        started, _ = poll()
        self.assertEqual(len(started), 2 * len(SEVEN))
        tiers = set()
        for s in started:
            self.assertEqual(s['made'], '1')
            want, _ = start(s)
            self.assertEqual(self.same(kube.workflows['argo-ci', s['name']]), want)
            tiers.add((want['spec']['priority'], want['spec']['podPriorityClassName']))
        # Both sides of the Urgent rule were compared.
        self.assertIn((10, 'argo-ci-urgent'), tiers)
        self.assertTrue(any(c == '' for _, c in tiers), tiers)

    def test_a_run_find_could_not_make_is_left_to_the_start_step(self):
        world('app')
        kube.fail_create = True
        started, log = poll()
        self.assertEqual(len(started), 2 * len(SEVEN))
        self.assertTrue(all(s['made'] == '' for s in started))
        self.assertIn('the start step makes it', log)
        self.assertEqual(kube.workflows, {})

    def test_a_run_that_exists_already_is_left_as_it_is(self):
        world('app')
        repo = 'owner/app'
        head = sha(repo, 'pr')
        name = run_name(repo, head)

        # Made by someone else (a ci-rerun) between find's list and its create.
        def race(method, path):
            if method == 'POST' and path == f'/repos/{repo}/statuses/{head}':
                gh.on_request = None
                kube.workflows['argo-ci', name] = {'metadata': {'name': name, 'resourceVersion': '3', 'labels': {
                    'app.kubernetes.io/part-of': 'argo-ci'}}}
        gh.on_request = race
        started, log = poll()
        [item] = [s for s in started if s['name'] == name]
        self.assertEqual(item['made'], '1')
        self.assertIn(f'made {name}: it exists already', log)
        self.assertEqual(kube.workflows['argo-ci', name]['metadata']['resourceVersion'], '3')

    def test_a_pr_head_the_pr_moved_past_is_not_started(self):
        world('app')
        repo = 'owner/docs'
        old, new = sha(repo, 'pr'), sha(repo, 'pushed')
        pr = gh.repos[repo].pulls[0]

        def push(method, path):
            if method == 'GET' and path == f'/repos/{repo}/pulls/{pr["number"]}':
                gh.on_request = None
                pr['sha'] = new
        gh.on_request = push
        started, log = poll()
        self.assertNotIn(old, [s['sha'] for s in started])
        self.assertNotIn(('argo-ci', run_name(repo, old)), kube.workflows)
        self.assertFalse([b for _, x, b in gh.posted if x == old])
        self.assertIn('has moved on to', log)
        # The next poll lists the new head and starts it.
        started, _ = poll()
        self.assertIn(new, [s['sha'] for s in started])

    def test_the_poll_counts_time_to_notice_without_a_pod_for_every_item(self):
        spec = yaml.safe_load((ENGINE / 'github-poller.yaml').read_text())['spec']['workflowSpec']
        templates = {t['name']: t for t in spec['templates']}
        steps = {x['name']: x for g in templates[spec['entrypoint']]['steps'] for x in g}
        self.assertNotIn('when', steps['noticed'])
        self.assertEqual(steps['noticed']['withParam'], steps['start']['withParam'])
        self.assertEqual(steps['start']['when'], "'{{item.made}}' != '1'")
        self.assertIn('suspend', templates['noticed'])
        self.assertNotIn('metrics', templates['start'])


def days_ago(days):
    return (datetime.now(timezone.utc) - timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%SZ')


def lists_read(moved=0, minutes_ago=0, repos=None):
    """The poller cache as if each repo's fields in the repo list last moved
    at MOVED (epoch; 0: long ago) and its PR list was read MINUTES_AGO. The
    list is then read again only once it is 5 minutes old (#54), and the
    default branch's head only after a push (#56)."""
    cm = kube.configmaps['argo-ci', 'ci-poller-cache']
    for key in [k for k in cm if not k.startswith('_')]:
        if repos and key.replace('.', '/', 1) not in repos:
            continue
        entry = json.loads(cm[key])
        entry['pulls'].update(moved=moved, read=int(time.time()) - minutes_ago * 60)
        if 'commit' in entry:
            entry['commit'].update(moved=moved)
        cm[key] = json.dumps(entry, separators=(',', ':'))


def pulls_asked():
    """The repos whose PR list GitHub was asked for."""
    return {p.split('/', 2)[2][:-len('/pulls')] for _, p, _ in gh.replies if re.fullmatch(r'/repos/[^/]+/[^/]+/pulls', p)}


class CacheTests(unittest.TestCase):
    """#838: a poll reads of each repo only what can have changed since its
    last answers (the ConfigMap ci-poller-cache), and a pull request with no
    push in stale-pr-days (30 here) is skipped until its next push."""

    def setUp(self):
        world('app')
        kube.configmaps['argo-ci', 'ci-poller-cache'] = {}

    def settle(self):
        """A first poll, with every commit it starts given its run."""
        started, _ = poll()
        self.give_runs(started)
        gh.replies.clear()
        gh.posted.clear()
        return started

    def give_runs(self, started):
        for s in started:
            kube.workflows['argo-ci', s['name']] = {'metadata': {
                'name': s['name'], 'resourceVersion': '1', 'labels': {'app.kubernetes.io/part-of': 'argo-ci'}}}

    def repo_reads(self):
        """GitHub's answers about the watched repos, but the token mint's
        look-up of each repo's installation."""
        return [(m, p, c) for m, p, c in gh.replies if p.startswith('/repos/') and not p.endswith('/installation')]

    def test_a_poll_with_nothing_new_asks_github_nothing_about_a_repo(self):
        self.settle()
        started, log = poll()
        self.assertEqual(started, [])
        self.assertEqual(gh.posted, [])
        # While a repo is newly seen, its PR list (#54) and its branch's head
        # (#56) are asked for on each poll, and nothing else: not the repo
        # itself, nor the history of a head that is the same.
        self.assertEqual(sorted(p for _, p, _ in self.repo_reads()),
                         sorted(f'/repos/{r}/{x}' for r in SEVEN for x in ('pulls', 'commits/main')))
        lists_read()
        gh.replies.clear()
        started, log = poll()
        self.assertEqual((started, gh.posted, self.repo_reads()), ([], [], []), log)

    def test_a_repo_with_no_commits_is_asked_for_its_head_once(self):
        # #56: its 409 counts as a call, and was asked for on every poll.
        app = gh.repos['owner/app']
        app.empty, app.pulls = True, []
        head = '/repos/owner/app/commits/main'
        self.settle()
        lists_read()
        for loop in (poll, lambda: run('rerun.yaml')):
            gh.replies.clear()
            loop()
            self.assertEqual([p for _, p, _ in gh.replies if p.startswith('/repos/owner/app/commits')], [], gh.replies)
        # Its first push is noticed on the next poll.
        app.empty, app.main_sha = False, sha('owner/app', 'first')
        started, log = poll()
        self.assertIn(('GET', head, 200), gh.replies)
        self.assertEqual([(s['repo'], s['sha']) for s in started], [('owner/app', app.main_sha)], log)

    def test_a_head_that_could_not_be_read_after_a_push_is_read_on_the_next_poll(self):
        # The PR list was read under the new pushed_at, so it alone would
        # vouch for the old head (#56).
        self.settle()
        lists_read()
        app = gh.repos['owner/app']
        app.main_sha = sha('owner/app', 'merged')
        gh.fail_code['/repos/owner/app/commits/main'] = (502, 'Bad Gateway')
        self.assertEqual(poll()[0], [])
        gh.fail_code.clear()
        lists_read()
        started, log = poll()
        self.assertEqual([(s['repo'], s['sha']) for s in started], [('owner/app', app.main_sha)], log)

    def test_a_head_that_lags_the_repo_list_is_noticed_once_it_is_there(self):
        # The list says pushed, the commit read still gives the old head: it
        # is read for 5 minutes after the push, as the PR list is (#56).
        self.settle()
        lists_read()
        app = gh.repos['owner/app']
        app.pushes += 1
        self.assertEqual(poll()[0], [])
        app.main_sha, app._heads = sha('owner/app', 'merged'), (sha('owner/app', 'merged'), app._heads[1])
        started, log = poll()
        self.assertEqual([(s['repo'], s['sha']) for s in started], [('owner/app', app.main_sha)], log)

    def test_a_history_that_lags_the_head_is_read_again(self):
        # #56: the old commits list was kept under the new head until the next
        # push, and a commit merged between two polls never got its Status.
        self.settle()
        lists_read()
        app = gh.repos['owner/app']
        old, middle = app.main_sha, sha('owner/app', 'middle')
        app.lagging = [old]
        app.main_sha, app.main_history = sha('owner/app', 'merged'), [middle, old]
        self.give_runs(poll()[0])
        app.lagging = None
        lists_read()
        gh.posted.clear()
        _, log = poll()
        self.assertEqual([(x, b['state']) for _, x, b in gh.posted], [(middle, 'error')], log)
        lists_read()
        gh.replies.clear()
        poll()
        self.assertNotIn('/repos/owner/app/commits', [p for _, p, _ in self.repo_reads()])

    def outputs(self):
        """find's #893 outputs, as Argo reads them after the step."""
        names = ['requests-200', 'requests-304', 'requests-other', 'repos-watched', 'repos-polled',
                 'repos-zero-prs', 'stale-prs'] + [f'phase-{p}' for p in PHASES]
        return {n: box.path(f'/tmp/{n}' if not n.startswith('phase-') else '/tmp/phase-' + n[6:].replace('-', '_'))
                .read_text().strip() for n in names}

    def test_each_poll_says_where_its_time_went_and_how_many_answers_were_not_modified(self):
        # #893: the split no longer depends on the log reaching Loki.
        poll()
        first = self.outputs()
        self.assertEqual((first['requests-304'], first['requests-other']), ('0', '0'), first)
        self.assertGreater(int(first['requests-200']), 0, first)
        self.assertEqual((first['repos-watched'], first['repos-polled']), (str(len(SEVEN)), str(len(SEVEN))), first)
        self.assertEqual(first['stale-prs'], '0', first)
        for p in PHASES:
            self.assertRegex(first[f'phase-{p}'], r'^\d+$', p)
        # Nothing new: the PR lists and heads are still read for 5 minutes
        # after a repo is first seen (#54, #56), with no ETag hit, and then
        # not at all.
        poll()
        again = self.outputs()
        self.assertEqual((again['requests-200'], again['requests-304'], again['requests-other']),
                         (str(2 * len(SEVEN)), '0', '0'), again)
        lists_read()
        poll()
        self.assertEqual([box.path(f'/tmp/requests-{c}').read_text().strip() for c in ('200', '304', 'other')], ['0'] * 3)

    def test_a_new_head_is_read_in_full_and_started_that_poll(self):
        self.settle()
        lists_read()
        app, head = gh.repos['owner/app'], sha('owner/app', 'pushed')
        app.pulls[0].update(sha=head, updated_at=fakes.now())
        started, _ = poll()
        self.assertEqual([(s['repo'], s['ref'], s['sha']) for s in started], [('owner/app', 'pull/7', head)])
        self.assertIn(('GET', '/repos/owner/app/pulls', 200), gh.replies)
        self.assertEqual([p for _, p, _ in self.repo_reads() if not p.startswith('/repos/owner/app/')], [])

    def test_a_pr_with_no_push_in_30_days_is_skipped_until_its_next_push(self):
        app = gh.repos['owner/app']
        quiet = sha('owner/app', 'pr')
        app.pulls[0]['updated_at'] = days_ago(31)
        app.pulls.append({'number': 8, 'sha': sha('owner/app', 'pr8'), 'labels': [], 'updated_at': days_ago(29)})
        started, log = poll()
        refs = {(s['repo'], s['ref']) for s in started}
        self.assertNotIn(('owner/app', 'pull/7'), refs)
        self.assertIn(('owner/app', 'pull/8'), refs)
        self.assertEqual([b for _, x, b in gh.posted if x == quiet], [])
        said = [line for line in log.splitlines() if 'owner/app#7' in line]
        self.assertEqual(len(said), 1, log)
        self.assertIn('no push in 30 days', said[0])
        # Said once: the next poll skips it without a word.
        self.give_runs(started)
        started, log = poll()
        self.assertNotIn(('owner/app', 'pull/7'), {(s['repo'], s['ref']) for s in started})
        self.assertNotIn('owner/app#7', log)
        # A push moves its head, and that poll starts it.
        pushed = sha('owner/app', 'pushed')
        app.pulls[0].update(sha=pushed, updated_at=fakes.now())
        started, _ = poll()
        self.assertIn(('owner/app', 'pull/7', pushed), [(s['repo'], s['ref'], s['sha']) for s in started])

    def test_a_quiet_pr_stuck_pending_is_left_until_a_push_or_a_comment_then_queued_again(self):
        # #895 item 1: a PR whose argo-ci/all is stuck pending (its run was
        # lost) and that has had no update in 30 days is skipped like any
        # quiet PR: no Status read, no post, no start. That is the point
        # of the skip. It is not stuck for good: any update to the PR (a
        # push, a comment such as /argo-ci rerun, a label) moves its
        # updated_at and the list's ETag, and the poll that reads it
        # finds the lost run and queues the head again.
        repo, head = 'owner/app', sha('owner/app', 'pr')
        pr = gh.repos[repo].pulls[0]
        pr['updated_at'] = days_ago(31)
        gh.status(repo, head, 'argo-ci/all', 'pending', 'Running 2/5', fakes.APP_SLUG + '[bot]')
        gh.repos[repo].statuses[head][-1]['created_at'] = days_ago(31)
        self.settle()
        lists_read()
        started, log = poll()
        self.assertNotIn((repo, 'pull/7'), {(s['repo'], s['ref']) for s in started})
        self.assertEqual([b for _, x, b in gh.posted if x == head], [])
        self.assertNotIn(f'/repos/{repo}/commits/{head}/statuses', self.status_reads())
        self.assertEqual(pulls_asked(), set())
        # Someone comments on it: GitHub moves the PR's updated_at, which
        # the poll sees once the list it holds is 5 minutes old.
        pr['updated_at'] = fakes.now()
        lists_read(minutes_ago=5)
        started, log = poll()
        self.assertIn(('GET', f'/repos/{repo}/pulls', 200), gh.replies)
        self.assertIn((repo, 'pull/7', head), [(s['repo'], s['ref'], s['sha']) for s in started])
        self.assertIn((repo, head, 'argo-ci/all', 'pending', 'Queued again: its run was lost'),
                      [(r, x, b['context'], b['state'], b['description']) for r, x, b in gh.posted])

    def test_the_urgent_label_added_or_removed_takes_effect_with_the_cached_pulls_list(self):
        # #895 item 2: the Urgent label is read from the pulls list the
        # poller cache keeps. Adding or removing a label changes the list
        # (and the PR's updated_at), so GitHub answers it with a new ETag:
        # the cached copy is never read in place of a changed list.
        repo, head = 'owner/app', sha('owner/app', 'pr')
        name = run_name(repo, head)
        pr = gh.repos[repo].pulls[0]
        self.settle()
        # Added while the head's run waits: that poll raises the run.
        pr.update(labels=['ci-priority'], updated_at=fakes.now())
        started, log = poll()
        self.assertEqual(started, [])
        self.assertIn(('GET', f'/repos/{repo}/pulls', 200), gh.replies)
        self.assertEqual([(n, b['spec'].get('priority')) for _, n, b in kube.patched], [(name, 10)], log)
        self.assertIn(f'raised {name} to priority 10', log)
        # The run is lost on a poll that does not ask for the list: the
        # head starts again from the cached one, still Urgent.
        def lose():
            del kube.workflows['argo-ci', name]
            gh.status(repo, head, 'argo-ci/all', 'pending', 'Running 2/5', fakes.APP_SLUG + '[bot]')
            gh.repos[repo].statuses[head][-1]['created_at'] = (
                datetime.now(timezone.utc) - timedelta(minutes=20)).strftime('%Y-%m-%dT%H:%M:%SZ')
            gh.replies.clear()
            lists_read()
        lose()
        started, _ = poll()
        self.assertEqual(pulls_asked(), set())
        self.assertEqual([(s['ref'], s['priority']) for s in started if s['repo'] == repo], [('pull/7', 10)])
        self.give_runs(started)
        # Removed: the next lost run starts at Normal from the cached list.
        pr.update(labels=[], updated_at=fakes.now())
        lists_read(minutes_ago=5)
        kube.patched.clear()
        poll()
        self.assertEqual(kube.patched, [])
        lose()
        started, _ = poll()
        self.assertEqual(pulls_asked(), set())
        self.assertEqual([(s['ref'], s['priority']) for s in started if s['repo'] == repo], [('pull/7', 1)])

    def test_a_repo_that_answers_not_modified_still_gets_its_lost_run_queued_again(self):
        repo, head = 'acme/platform', sha('acme/platform', 'pr')
        gh.repos[repo].pulls[0].update(title='fix: a thing', body='What it fixes.\n')
        self.settle()
        del kube.workflows['argo-ci', run_name(repo, head)]
        gh.status(repo, head, 'argo-ci/all', 'pending', 'Running 2/5', fakes.APP_SLUG + '[bot]')
        gh.repos[repo].statuses[head][-1]['created_at'] = (
            datetime.now(timezone.utc) - timedelta(minutes=20)).strftime('%Y-%m-%dT%H:%M:%SZ')
        recording()
        lists_read()
        started, log = poll()
        self.assertNotIn(repo, pulls_asked())
        self.assertEqual([(s['repo'], s['ref']) for s in started], [(repo, 'pull/7')])
        self.assertIn((repo, head, 'argo-ci/all', 'pending', 'Queued again: its run was lost'),
                      [(r, x, b['context'], b['state'], b['description']) for r, x, b in gh.posted])
        # The Run Record still gets the PR's words.
        [e] = [e for e in by_type('queued') if e['repo'] == repo]
        self.assertEqual((e['title'], e['git_title']), ('What it fixes.', 'fix: a thing'))

    def test_a_cache_over_128_kib_is_still_written_and_read(self):
        # The whole cache went to jq and to curl as one argument each, and
        # an argument past 128 KiB is refused ("Argument list too long", as
        # #827's statuses were), so the 512 KiB cap never applied. 53 repos
        # make about that much; here, eleven repos with 99 quiet PRs each.
        more = [f'owner/quiet-{i}' for i in range(4)]
        world('app', checks=[r.replace('/', '.') + '.lint.sh' for r in more])
        kube.configmaps['argo-ci', 'ci-poller-cache'] = {}
        for name in more:
            gh.add_repo(fakes.Repo(name, sha(name, 'pr'), sha(name, 'main')))
            gh.installations[12]['repos'].append(name)
        for name in SEVEN + more:
            gh.repos[name].pulls += [{'number': n, 'sha': sha(name, f'quiet-{n}'), 'labels': [],
                                      'updated_at': days_ago(40)} for n in range(100, 198)]
        self.settle()
        cached = kube.configmaps['argo-ci', 'ci-poller-cache']
        # A key a repo, the runs fingerprint and the last full pass's time
        # (#34), and what the installations listed (#54).
        self.assertEqual(set(cached), {r.replace('/', '.') for r in SEVEN + more} | {'_runs', '_full', '_repos'})
        self.assertGreater(len(json.dumps(cached, separators=(',', ':'))), 128 * 1024)
        lists_read()
        started, log = poll()
        self.assertEqual(started, [])
        self.assertNotIn('Argument list too long', log)
        self.assertEqual(self.repo_reads(), [])

    def finish(self, started, running=()):
        """Every started head's runs end: argo-ci/all passed (pending for
        the heads in running), and a day later the runs are deleted."""
        for s in started:
            state, words = ('pending', 'Running 2/5') if s['sha'] in running else ('success', 'Passed')
            gh.status(s['repo'], s['sha'], 'argo-ci/all', state, words, fakes.APP_SLUG + '[bot]')
            del kube.workflows['argo-ci', s['name']]

    def status_reads(self):
        return [p for _, p, _ in gh.replies if re.search(r'/commits/[0-9a-f]{40}/status', p)]

    def test_a_quiet_repo_whose_runs_are_gone_costs_no_call(self):
        # A run is deleted a day after it finishes (repo-ci's ttl). From
        # then on every head with no run had its Statuses read in full,
        # every poll. A head whose argo-ci/all is final is read once after
        # its run goes, and not again while it stays the head. One still
        # pending is read every poll: the lost-run reconcile needs it.
        running = sha('owner/app', 'pr')
        self.finish(self.settle(), running=[running])
        started, _ = poll()
        self.assertEqual(started, [])
        gh.replies.clear()
        gh.posted.clear()
        lists_read()
        started, _ = poll()
        self.assertEqual(started, [])
        self.assertEqual(gh.posted, [])
        self.assertEqual(self.status_reads(), [f'/repos/owner/app/commits/{running}/statuses'])
        self.assertEqual([p for _, p, _ in self.repo_reads() if p not in self.status_reads()], [])

    def test_a_head_run_again_is_read_again_once_that_run_is_gone(self):
        # /argo-ci rerun makes a run. Once that run is gone too, the head's
        # Statuses are read, so the flaky list sees a Check that failed
        # and then passed.
        repo, head = 'acme/platform', sha('acme/platform', 'pr')
        kube.configmaps['argo-ci', 'ci-flaky'] = {}
        bot = fakes.APP_SLUG + '[bot]'
        started = self.settle()
        gh.status(repo, head, 'argo-ci/lint', 'failure', 'Failed', bot)
        self.finish(started)
        poll()
        self.give_runs([{'name': run_name(repo, head)}])
        poll()
        gh.status(repo, head, 'argo-ci/lint', 'success', 'Passed', bot)
        gh.status(repo, head, 'argo-ci/all', 'success', 'Passed', bot)
        del kube.workflows['argo-ci', run_name(repo, head)]
        gh.replies.clear()
        poll()
        self.assertIn(f'/repos/{repo}/commits/{head}/statuses', self.status_reads())
        self.assertIn('acme.platform.lint', kube.configmaps['argo-ci', 'ci-flaky'])


def recording():
    """The poll sends events to the stub Run Record."""
    RECORD.update(send='1', url=f'http://127.0.0.1:{RECORD_PORT}')


def by_type(type_):
    return [e for e in record.events if e['type'] == type_]


class Pullhost1RouteTests(unittest.TestCase):
    """pull-host-1's direct route (owner/pull-host-runner docs/primary-ci.md, build
    ticket 5): with the Overlay's direct-route-login set, the cluster waits
    direct-route-grace-seconds (120 here) from its first sighting for pull-host-1
    to claim a head, leaves a commit pull-host-1
    owns alone, and takes it over when pull-host-1's claim goes stale or a Check
    needs the cluster. Judged by the runs started and the Statuses posted."""
    REPO = 'acme/platform'

    def route(self, cm=True):
        world('app')
        PULLHOST1.update(login=PULLHOST1_LOGIN)
        if cm:
            kube.configmaps[('argo-ci', 'ci-first-seen')] = {}
        return self.REPO, sha(self.REPO, 'pr')

    def pullhost1(self, head, context, state, description, minutes=0):
        gh.status(self.REPO, head, context, state, description, PULLHOST1_LOGIN)
        then = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        gh.repos[self.REPO].statuses[head][-1]['created_at'] = then.strftime('%Y-%m-%dT%H:%M:%SZ')

    def seen(self, minutes):
        """Every first sighting moved back by MINUTES."""
        cm = kube.configmaps[('argo-ci', 'ci-first-seen')]
        for k in cm:
            cm[k] = str(int(cm[k]) - minutes * 60)

    def posted_on(self, head):
        return [(b['context'], b['state'], b['description']) for _, x, b in gh.posted if x == head]

    def owner(self, head):
        """Who owns HEAD as pull-host-1 reads it: the lowest-id claim on argo-ci/all
        (ci-pull-agent's owner(); no takeovers here)."""
        claims = [(s['id'], m[1]) for s in gh.repos[self.REPO].statuses[head]
                  if s['context'] == 'argo-ci/all' and (m := re.match(r'(.+?): (claimed|took over)', s['description']))]
        return min(claims)[1] if claims else None

    def refs(self, started):
        return {(s['repo'], s['ref']) for s in started}

    def test_off_by_default_a_pullhost1_claim_changes_nothing(self):
        world('app')
        repo, head = self.REPO, sha(self.REPO, 'pr')
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z')
        started, _ = poll()
        self.assertIn((repo, 'pull/7'), self.refs(started))
        self.assertEqual(len(started), 2 * len(SEVEN))

    def test_a_new_head_waits_out_the_grace_whatever_its_commit_date(self):
        repo, head = self.route()
        # A rebased or cherry-picked commit keeps an old date: it still waits.
        gh.repos[repo].commit_age[head] = 7 * 86400
        started, log = poll()
        self.assertEqual(started, [])
        self.assertEqual(gh.posted, [])
        self.assertIn(head, kube.configmaps[('argo-ci', 'ci-first-seen')])
        self.assertIn('waits for the pull host', log)
        # Under the grace later: still waiting, and the first sighting is kept.
        self.seen(1)
        first = kube.configmaps[('argo-ci', 'ci-first-seen')][head]
        started, _ = poll()
        self.assertEqual(started, [])
        self.assertEqual(kube.configmaps[('argo-ci', 'ci-first-seen')][head], first)
        # Past the grace with no pull-host-1 claim: the cluster runs every head.
        self.seen(1)
        started, _ = poll()
        self.assertEqual(len(started), 2 * len(SEVEN))
        # Its "Queued" is a claim, so pull-host-1's own read-back sees it too.
        [(_, state, desc)] = [p for p in self.posted_on(head) if p[0] == 'argo-ci/all']
        self.assertEqual(state, 'pending')
        self.assertRegex(desc, r'^cluster: claimed \d\d:\d\d:\d\dZ$')
        self.assertNotIn(head, kube.configmaps[('argo-ci', 'ci-first-seen')])

    def test_a_fresh_pullhost1_claim_keeps_the_cluster_off(self):
        repo, head = self.route()
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=10)
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:51:07Z', minutes=2)
        poll()
        self.seen(10)
        started, _ = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertIn((repo, 'main'), self.refs(started))
        self.assertEqual(self.posted_on(head), [])
        self.assertNotIn(head, kube.configmaps[('argo-ci', 'ci-first-seen')])

    def test_a_finished_pullhost1_commit_is_left_alone(self):
        repo, head = self.route()
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=60)
        self.pullhost1(head, 'argo-ci/check', 'success', 'pull-host-1: passed in 1m', minutes=50)
        self.pullhost1(head, 'argo-ci/all', 'success', 'pull-host-1: 1 of 1 checks passed', minutes=50)
        started, _ = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertEqual(self.posted_on(head), [])

    def test_a_claim_30_minutes_old_is_taken_over(self):
        repo, head = self.route()
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=31)
        started, log = poll()
        self.assertIn((repo, 'pull/7'), self.refs(started))
        got = [(c, st, d) for c, st, d in self.posted_on(head) if c == 'argo-ci/all']
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0][1], 'pending')
        self.assertRegex(got[0][2], r'^cluster: took over from pull-host-1 \d\d:\d\d:\d\dZ$')
        self.assertIn('its claim is stale', log)

    def handed_over(self):
        """pull-host-1 owns the PR head, runs lint itself and hands windows and
        vault to the cluster (#1249)."""
        repo, head = self.route()
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=1)
        self.pullhost1(head, 'argo-ci/lint', 'pending', 'pull-host-1: queued', minutes=1)
        self.pullhost1(head, 'argo-ci/windows', 'pending', 'pull-host-1: needs the cluster', minutes=1)
        self.pullhost1(head, 'argo-ci/vault', 'pending', 'pull-host-1: needs the cluster', minutes=1)
        return repo, head

    def subset_run(self, name, completed=True, minutes=11):
        """NAME's run of only some Checks, made MINUTES ago."""
        made = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime('%Y-%m-%dT%H:%M:%SZ')
        kube.workflows['argo-ci', name] = {'metadata': {'name': name, 'uid': 'u-' + name, 'resourceVersion': '1',
            'creationTimestamp': made, 'labels': {
            'app.kubernetes.io/part-of': 'argo-ci', 'argo-ci/subset': '1',
            **({'workflows.argoproj.io/completed': 'true', 'workflows.argoproj.io/phase': 'Succeeded'} if completed else {})}}}

    def test_checks_that_need_the_cluster_run_there_alone(self):
        # #1249: before, one such Check made the cluster take the whole commit
        # over and run every Check pull-host-1 had run already.
        repo, head = self.handed_over()
        started, log = poll()
        [mine] = [s for s in started if s['sha'] == head]
        self.assertEqual(mine['only'], 'vault windows')
        self.assertEqual(mine['takeover'], '')
        self.assertEqual(self.posted_on(head), [])            # argo-ci/all stays pull-host-1's claim
        self.assertIn('running only vault windows', log)
        # find makes the run itself (#1265): the start template's own
        # Workflow, so it too runs only those Checks.
        self.assertEqual(mine['made'], '1')
        made = MadeByFindTests.same(kube.workflows['argo-ci', mine['name']])
        self.assertEqual(made, start(mine)[0])
        self.assertEqual(made['metadata']['labels']['argo-ci/subset'], '1')
        self.assertIn({'name': 'only', 'value': 'vault windows'}, made['spec']['arguments']['parameters'])

    def test_a_subset_run_is_started_once(self):
        repo, head = self.handed_over()
        [mine] = [s for s in poll()[0] if s['sha'] == head]
        self.subset_run(mine['name'], completed=False)
        self.assertNotIn(head, [s['sha'] for s in poll()[0]])
        # Its Checks done, pull-host-1 still running lint: nothing more to do.
        bot = fakes.APP_SLUG + '[bot]'
        for c in ('vault', 'windows'):
            gh.status(repo, head, f'argo-ci/{c}', 'success', 'Passed', bot)
        self.subset_run(mine['name'])
        started, _ = poll()
        self.assertNotIn(head, [s['sha'] for s in started])
        self.assertEqual(kube.deleted, [])
        self.assertEqual(self.posted_on(head), [])

    def test_a_rerun_on_pull_host_1_runs_the_handed_over_checks_again(self):
        repo, head = self.handed_over()
        [mine] = [s for s in poll()[0] if s['sha'] == head]
        bot = fakes.APP_SLUG + '[bot]'
        for c in ('vault', 'windows'):
            gh.status(repo, head, f'argo-ci/{c}', 'success', 'Passed', bot)
        self.subset_run(mine['name'])
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:50:00Z, rerun 42')
        self.pullhost1(head, 'argo-ci/windows', 'pending', 'pull-host-1: needs the cluster')
        self.pullhost1(head, 'argo-ci/vault', 'pending', 'pull-host-1: needs the cluster')
        _, log = poll()
        self.assertIn(('argo-ci', mine['name']), kube.deleted, log)
        [again] = [s for s in poll()[0] if s['sha'] == head]
        self.assertEqual(again['only'], 'vault windows')

    def test_a_refused_subset_run_under_10_minutes_old_is_not_made_again(self):
        # a run Argo refused before any step never answers its Checks,
        # so the gate keeps saying subset; it was deleted and made again on
        # every poll. Like any refused run, it goes once 10 minutes old.
        repo, head = self.handed_over()
        [mine] = [s for s in poll()[0] if s['sha'] == head]
        self.subset_run(mine['name'], minutes=2)
        kube.workflows['argo-ci', mine['name']]['metadata']['labels']['workflows.argoproj.io/phase'] = 'Failed'
        started, log = poll()
        self.assertEqual(kube.deleted, [], log)
        self.assertNotIn(head, [s['sha'] for s in started])
        self.assertIn('under 10 minutes old', log)
        self.subset_run(mine['name'], minutes=11)
        kube.workflows['argo-ci', mine['name']]['metadata']['labels']['workflows.argoproj.io/phase'] = 'Failed'
        _, log = poll()
        self.assertIn(('argo-ci', mine['name']), kube.deleted, log)
        [again] = [s for s in poll()[0] if s['sha'] == head]
        self.assertEqual(again['only'], 'vault windows')

    def test_a_stale_claim_after_a_subset_run_is_taken_over_whole(self):
        repo, head = self.handed_over()
        [mine] = [s for s in poll()[0] if s['sha'] == head]
        bot = fakes.APP_SLUG + '[bot]'
        for c in ('vault', 'windows'):
            gh.status(repo, head, f'argo-ci/{c}', 'success', 'Passed', bot)
        self.subset_run(mine['name'])
        for st_ in gh.repos[repo].statuses[head]:
            if st_['creator']['login'] == PULLHOST1_LOGIN:
                st_['created_at'] = (datetime.now(timezone.utc) - timedelta(minutes=31)).strftime('%Y-%m-%dT%H:%M:%SZ')
        _, log = poll()
        self.assertIn(('argo-ci', mine['name']), kube.deleted, log)
        [again] = [s for s in poll()[0] if s['sha'] == head]
        self.assertEqual((again['only'], again['takeover']), ('', '1'))
        self.assertTrue(any(d.startswith('cluster: took over from pull-host-1 ') for _, _, d in self.posted_on(head)))

    def pull_only_kept(self, gate):
        """Backup review of #6 (P3): on a pull-only repo the kept run was
        deleted on stale or stalled, but the pull-only guard then stopped any
        takeover run, so the run, its logs and the page its Check Statuses
        link to were lost. Only subset deletes it there."""
        repo, head = self.handed_over()
        PULLHOST1.update(pull_only=repo)
        [mine] = [s for s in poll()[0] if s['sha'] == head]
        bot = fakes.APP_SLUG + '[bot]'
        for c in ('vault', 'windows'):
            gh.status(repo, head, f'argo-ci/{c}', 'success', 'Passed', bot)
        self.subset_run(mine['name'])
        if gate == 'stale':
            for st_ in gh.repos[repo].statuses[head]:
                if st_['creator']['login'] == PULLHOST1_LOGIN:
                    st_['created_at'] = (datetime.now(timezone.utc) - timedelta(minutes=31)).strftime('%Y-%m-%dT%H:%M:%SZ')
        else:
            # Only claim refreshes since its results, the first 95 minutes ago.
            self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 08:00:00Z', minutes=95)
            self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:34:00Z', minutes=1)
        for _ in range(2):
            started, log = poll()
            self.assertEqual(kube.deleted, [], log)
            self.assertIn(('argo-ci', mine['name']), kube.workflows, log)
            self.assertNotIn(head, [s['sha'] for s in started])
            self.assertIn(f"claim is {gate}; its run of only some Checks is kept: {repo} is pull-only", log)
        self.assertFalse(any(d.startswith('cluster: took over') for _, _, d in self.posted_on(head)))

    def test_a_pull_only_repos_kept_subset_run_stays_on_a_stale_claim(self):
        self.pull_only_kept('stale')

    def test_a_pull_only_repos_kept_subset_run_stays_on_a_stalled_claim(self):
        self.pull_only_kept('stalled')

    def test_a_pull_only_repos_kept_subset_run_still_goes_on_a_fresh_hand_over(self):
        repo, head = self.handed_over()
        PULLHOST1.update(pull_only=repo)
        [mine] = [s for s in poll()[0] if s['sha'] == head]
        bot = fakes.APP_SLUG + '[bot]'
        for c in ('vault', 'windows'):
            gh.status(repo, head, f'argo-ci/{c}', 'success', 'Passed', bot)
        self.subset_run(mine['name'])
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:50:00Z, rerun 42')
        self.pullhost1(head, 'argo-ci/windows', 'pending', 'pull-host-1: needs the cluster')
        _, log = poll()
        self.assertIn(('argo-ci', mine['name']), kube.deleted, log)
        [again] = [s for s in poll()[0] if s['sha'] == head]
        self.assertEqual((again['only'], again['takeover']), ('windows', ''))

    def vm_run(self, parent, completed=False):
        """PARENT's vm run (repo-ci-vm.yaml), unfinished unless COMPLETED."""
        kube.workflows['argo-ci', parent + '-vm'] = {'metadata': {
            'name': parent + '-vm', 'uid': 'u-vm', 'resourceVersion': '1',
            'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'argo-ci/parent': parent,
                       **({'workflows.argoproj.io/completed': 'true'} if completed else {})}}}

    def test_a_rerun_on_pull_host_1_waits_for_the_open_vm_run(self):
        # Backup review of #1264 (P2): the kept run was deleted while its vm
        # run still ran, so the new run's create-vm-run hit that run's 409 and
        # closed the vm Check "Did not finish"; the old vm run posted later.
        repo, head = self.handed_over()
        [mine] = [s for s in poll()[0] if s['sha'] == head]
        bot = fakes.APP_SLUG + '[bot]'
        gh.status(repo, head, 'argo-ci/windows', 'success', 'Passed', bot)
        self.subset_run(mine['name'])
        self.vm_run(mine['name'])
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:50:00Z, rerun 42')
        self.pullhost1(head, 'argo-ci/windows', 'pending', 'pull-host-1: needs the cluster')
        started, log = poll()
        self.assertEqual(kube.deleted, [], log)
        self.assertNotIn(head, [s['sha'] for s in started])
        self.assertIn('waits for its vm run', log)
        # The vm run ends: now the kept run goes and the Checks run again.
        self.vm_run(mine['name'], completed=True)
        _, log = poll()
        self.assertIn(('argo-ci', mine['name']), kube.deleted, log)
        [again] = [s for s in poll()[0] if s['sha'] == head]
        self.assertTrue(again['only'])

    def test_a_stale_claim_waits_for_the_open_vm_run(self):
        repo, head = self.handed_over()
        [mine] = [s for s in poll()[0] if s['sha'] == head]
        # The run itself is gone (deleted above, or never kept); its vm run is not.
        del kube.workflows['argo-ci', mine['name']]
        self.vm_run(mine['name'])
        for st_ in gh.repos[repo].statuses[head]:
            if st_['creator']['login'] == PULLHOST1_LOGIN:
                st_['created_at'] = (datetime.now(timezone.utc) - timedelta(minutes=31)).strftime('%Y-%m-%dT%H:%M:%SZ')
        started, log = poll()
        self.assertNotIn(head, [s['sha'] for s in started])
        self.assertFalse(any(d.startswith('cluster: took over') for _, _, d in self.posted_on(head)))
        self.assertIn('waits for its vm run', log)

    def cluster_waiting(self, repo, head, minutes):
        """The subset run marked vault and windows pending MINUTES ago."""
        bot = fakes.APP_SLUG + '[bot]'
        then = (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime('%Y-%m-%dT%H:%M:%SZ')
        for c in ('vault', 'windows'):
            gh.status(repo, head, f'argo-ci/{c}', 'pending', 'Waiting to run', bot)
            gh.repos[repo].statuses[head][-1]['created_at'] = then

    def test_a_lost_subset_run_runs_its_checks_again(self):
        # Backup review of #1264: a subset run deleted before its exit handler
        # left "Waiting to run" newest on its Checks, route_gate said fresh, and
        # pull-host-1 renewing its claim kept it from going stale: stuck for ever.
        repo, head = self.handed_over()
        [mine] = [s for s in poll()[0] if s['sha'] == head]
        # find made the run (#1265); it is lost before its exit handler.
        del kube.workflows['argo-ci', mine['name']]
        self.cluster_waiting(repo, head, minutes=11)
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z, renewed')
        started, log = poll()                       # no run object: it was lost
        [again] = [s for s in started if s['sha'] == head]
        self.assertEqual((again['only'], again['takeover']), ('vault windows', ''))
        self.assertIn('was lost', log)
        self.assertEqual(self.posted_on(head), [])  # argo-ci/all stays pull-host-1's

    def test_a_subset_run_pending_under_10_minutes_is_not_lost(self):
        repo, head = self.handed_over()
        poll()
        self.cluster_waiting(repo, head, minutes=5)
        self.assertNotIn(head, [s['sha'] for s in poll()[0]])

    def test_a_subset_run_whose_vm_run_is_open_is_not_lost(self):
        repo, head = self.handed_over()
        [mine] = [s for s in poll()[0] if s['sha'] == head]
        self.cluster_waiting(repo, head, minutes=11)
        kube.workflows['argo-ci', mine['name'] + '-vm'] = {'metadata': {
            'name': mine['name'] + '-vm', 'uid': 'u-vm', 'resourceVersion': '1',
            'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'argo-ci/parent': mine['name']}}}
        self.assertNotIn(head, [s['sha'] for s in poll()[0]])

    def race(self, head, hook, minutes=0):
        """pull-host-1 claims HEAD as the cluster posts its own claim: just before
        it lands (hook 'before_post') or just after (hook 'after_post')."""
        def claim(r, x, body):
            if x == head and body['context'] == 'argo-ci/all':
                setattr(gh, hook, None)
                self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=minutes)
        setattr(gh, hook, claim)

    def test_pullhost1_claiming_just_before_the_cluster_wins_the_read_back(self):
        repo, head = self.route()
        poll()
        self.seen(6)
        self.race(head, 'before_post')
        started, log = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertIn((repo, 'main'), self.refs(started))
        self.assertIn('leaving it to pull-host-1', log)

    def test_pullhost1_claiming_just_after_the_cluster_loses_to_its_claim(self):
        # pull-host-1 read no Status before the cluster posted, then claimed: its
        # read-back sees the cluster's lower id and yields, so the cluster runs it.
        repo, head = self.route()
        poll()
        self.seen(6)
        self.race(head, 'after_post')
        started, log = poll()
        self.assertIn((repo, 'pull/7'), self.refs(started))
        self.assertNotIn('leaving it to', log)
        self.assertEqual(self.owner(head), 'cluster')
        # Its start failed (no run exists): the next poll starts it again as
        # its own, with no takeover.
        kube.workflows.clear()
        started, _ = poll()
        self.assertIn((repo, 'pull/7'), self.refs(started))
        self.assertFalse(any(d.startswith('cluster: took over') for _, _, d in self.posted_on(head)))

    def test_a_read_back_that_lags_both_claims_starts_nothing(self):
        # pull-host-1 claims just before the cluster, and GitHub's list lags both
        # posts: the read-back shows no claim at all. Starting then ran the
        # commit on both sides (docs/argo-ci-invariants, finding F2); the
        # cluster waits for a read-back that shows its own claim first.
        repo, head = self.route()
        poll()
        self.seen(6)

        def claim(r, x, body):
            if x == head and body['context'] == 'argo-ci/all':
                gh.before_post = None
                self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z')
                gh.lag_from[head] = gh.repos[self.REPO].statuses[head][-1]['id']
        gh.before_post = claim
        started, log = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertIn((repo, 'main'), self.refs(started))
        self.assertIn("doesn't show its claim yet", log)
        # Once the list catches up, pull-host-1's lower id owns it: still not started.
        gh.lag_from.clear()
        started, log = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertEqual(self.owner(head), 'pull-host-1')

    def test_a_lost_race_still_ends_in_a_takeover_when_pullhost1_goes_quiet(self):
        repo, head = self.route()
        poll()
        self.seen(6)
        self.race(head, 'before_post', minutes=31)
        started, _ = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        started, log = poll()
        self.assertIn((repo, 'pull/7'), self.refs(started))
        self.assertIn('its claim is stale', log)

    # Finding F3 (docs/argo-ci-invariants, #1032): a pull host that froze
    # while posting lands that post after the cluster took the commit over and
    # posted its final argo-ci/all. Nothing else ends it, so the poller puts
    # the cluster's own newest Status of that context back.
    LINT_LOG = 'https://logs.example/argo-ci/lint/main.log#argo-ci-run=1'

    def taken_over_and_passed(self, keep_run=False):
        """pull-host-1's claim goes stale, the cluster takes the commit over, its run
        passes the commit, and the run is gone (or kept, finished)."""
        repo, head = self.route()
        kube.configmaps['argo-ci', 'ci-poller-cache'] = {}
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=31)
        started, _ = poll()
        mine = [s for s in started if s['sha'] == head]
        self.assertEqual(len(mine), 1)
        self.takeover_label = mine[0].get('takeover')
        bot = fakes.APP_SLUG + '[bot]'
        gh.status(repo, head, 'argo-ci/lint', 'success', 'Passed in 40s', bot)
        gh.repos[repo].statuses[head][-1]['target_url'] = self.LINT_LOG
        gh.status(repo, head, 'argo-ci/all', 'success', '1 of 1 checks passed', bot)
        name = mine[0]['name']
        kube.workflows.pop(('argo-ci', name), None)
        if keep_run:
            kube.workflows['argo-ci', name] = {'metadata': {'name': name, 'resourceVersion': '1', 'labels': {
                'app.kubernetes.io/part-of': 'argo-ci', 'argo-ci/takeover': '1',
                'workflows.argoproj.io/completed': 'true', 'workflows.argoproj.io/phase': 'Succeeded'}}}
        poll()
        gh.posted.clear()
        return repo, head

    def cached_final(self, repo):
        got = kube.configmaps['argo-ci', 'ci-poller-cache'].get(repo.replace('/', '.'))
        return json.loads(got).get('final', []) if got else []

    def test_a_late_pullhost1_post_after_the_takeovers_final_is_put_back(self):
        for keep_run in (False, True):
            with self.subTest(keep_run=keep_run):
                repo, head = self.taken_over_and_passed(keep_run)
                self.assertNotIn(head, self.cached_final(repo))
                self.assertEqual(self.takeover_label, '1')
                # pull-host-1 wakes: its queued heartbeat and a Check's post land on top.
                self.pullhost1(head, 'argo-ci/lint', 'pending', 'pull-host-1: running')
                self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z')
                _, log = poll()
                self.assertEqual(self.posted_on(head), [('argo-ci/lint', 'success', 'Passed in 40s'),
                                                        ('argo-ci/all', 'success', '1 of 1 checks passed')])
                self.assertIn("put the cluster's argo-ci/all back", log)
                # A Check put back keeps its own log link, not the run page.
                links = {b['context']: b.get('target_url') for _, x, b in gh.posted if x == head}
                self.assertEqual(links['argo-ci/lint'], self.LINT_LOG)
                self.assertTrue(links['argo-ci/all'], links)
                # Put back once: the next poll finds the cluster's newest.
                gh.posted.clear()
                poll()
                self.assertEqual(self.posted_on(head), [])

    def test_a_takeover_head_is_cached_final_two_hours_on(self):
        repo, head = self.taken_over_and_passed()
        for st in gh.repos[repo].statuses[head]:
            st['created_at'] = (datetime.now(timezone.utc) - timedelta(hours=3)).strftime('%Y-%m-%dT%H:%M:%SZ')
        poll()
        self.assertIn(head, self.cached_final(repo))
        self.assertEqual(self.posted_on(head), [])

    def test_with_no_takeover_a_stray_pullhost1_post_is_not_put_back(self):
        repo, head = self.route()
        kube.configmaps['argo-ci', 'ci-poller-cache'] = {}
        bot = fakes.APP_SLUG + '[bot]'
        gh.status(repo, head, 'argo-ci/all', 'pending', 'cluster: claimed 09:40:00Z', bot)
        gh.status(repo, head, 'argo-ci/all', 'success', '1 of 1 checks passed', bot)
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z')
        started, _ = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertEqual(self.posted_on(head), [])
        self.assertIn(head, self.cached_final(repo))

    def test_leaving_a_head_to_pullhost1_still_stops_the_prs_older_run(self):
        repo, head = self.route()
        old = sha('platform', 'old')
        key = hashlib.sha1(f'{repo} pull/7'.encode()).hexdigest()
        kube.workflows['argo-ci', 'ci-old'] = {
            'metadata': {'name': 'ci-old', 'resourceVersion': '5', 'labels': {
                'app.kubernetes.io/part-of': 'argo-ci', 'argo-ci/head': key, 'argo-ci/sha': old,
                'workflows.argoproj.io/phase': 'Pending'}},
            'spec': {'arguments': {'parameters': [
                {'name': 'repo', 'value': repo}, {'name': 'sha', 'value': old}, {'name': 'ref', 'value': 'pull/7'}]}}}
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=1)
        started, log = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertNotIn(('argo-ci', 'ci-old'), kube.workflows, log)

    def test_only_the_repos_the_route_claims_wait_for_it(self):
        repo, head = self.route()
        PULLHOST1.update(repos='Acme/Platform')
        started, _ = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertEqual(len(started), 2 * (len(SEVEN) - 1))
        self.assertEqual(sorted(kube.configmaps[('argo-ci', 'ci-first-seen')]), sorted([head, sha(repo, 'main')]))

    def test_a_pull_only_repos_handed_over_checks_still_run_there_alone(self):
        # #1264 with #1331: a run of only the Checks the pull host handed over
        # takes nothing over and posts no argo-ci/all, so the pull host still
        # sums the commit up and its argo-ci/all is the one that counts.
        repo, head = self.route()
        PULLHOST1.update(pull_only=repo)
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 19:30:07Z', minutes=1)
        self.pullhost1(head, 'argo-ci/windows', 'pending', 'pull-host-1: needs the cluster', minutes=1)
        started, log = poll()
        [mine] = [s for s in started if s['sha'] == head]
        self.assertEqual(mine['only'], 'windows')
        self.assertEqual(mine['takeover'], '')
        self.assertEqual(self.posted_on(head), [])
        self.assertNotIn('not taking over', log)

    # #1265 (3 Dec 2026): a head pull-host-1 left waited 8 to 12 minutes for any
    # run: a 5-minute grace that often took two polls, then a run made only
    # once the whole find step ended, by when the PR had a newer head.

    def test_an_unclaimed_head_has_its_run_made_within_the_grace_by_find_itself(self):
        repo, head = self.route()
        poll()
        self.seen(2)
        started, log = poll()
        [item] = [s for s in started if s['sha'] == head]
        # find made the run itself (the poll's start step is not run here),
        # and start is told to leave it.
        self.assertIn(('argo-ci', item['name']), kube.workflows, log)
        self.assertEqual(item['made'], '1')
        self.assertIn(f"made {item['name']}", log)
        self.assertTrue(any(d.startswith('cluster: claimed ') for _, _, d in self.posted_on(head)))

    def test_the_grace_is_the_overlays_direct_route_grace_seconds(self):
        for grace, waits_at_3m in (('600', True), ('60', False), ('not-a-number', False)):
            with self.subTest(grace=grace):
                repo, head = self.route()
                PULLHOST1.update(grace=grace)
                poll()
                self.seen(3)
                started, log = poll()
                self.assertEqual((repo, 'pull/7') not in self.refs(started), waits_at_3m, log)

    def moved_on(self, repo, to):
        """The PR is pushed to TO as the poll reads its current head, after its
        list was read: the list still shows the old head."""
        pr = gh.repos[repo].pulls[0]

        def push(method, path):
            if method == 'GET' and path == f'/repos/{repo}/pulls/{pr["number"]}':
                gh.on_request = None
                pr['sha'] = to
        gh.on_request = push

    def test_a_head_the_pr_moved_past_is_not_claimed_and_its_new_head_is_claimed_next_poll(self):
        repo, head = self.route()
        new = sha(repo, 'pushed during the wait')
        poll()
        self.seen(3)
        self.moved_on(repo, new)
        started, log = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertEqual(self.posted_on(head), [])
        self.assertIn(f'has moved on to {new[:12]}', log)
        self.assertFalse(any(n.endswith(head[:12]) for _, n in kube.workflows))
        # The new head has waited out the grace already: the next poll claims
        # and makes it at once, with no second wait.
        cm = kube.configmaps[('argo-ci', 'ci-first-seen')]
        self.assertNotIn(head, cm)
        self.assertLessEqual(int(cm[new]), time.time() - 120)
        started, log = poll()
        [item] = [s for s in started if s['ref'] == 'pull/7']
        self.assertEqual(item['sha'], new)
        self.assertEqual(item['made'], '1')
        self.assertTrue(any(d.startswith('cluster: claimed ') for _, _, d in self.posted_on(new)), log)

    def test_skipping_a_head_the_pr_moved_past_still_stops_the_prs_older_run(self):
        repo, head = self.route()
        old = sha('platform', 'old')
        key = hashlib.sha1(f'{repo} pull/7'.encode()).hexdigest()
        poll()
        self.seen(3)
        kube.workflows['argo-ci', 'ci-old'] = {
            'metadata': {'name': 'ci-old', 'resourceVersion': '5', 'labels': {
                'app.kubernetes.io/part-of': 'argo-ci', 'argo-ci/head': key, 'argo-ci/sha': old,
                'workflows.argoproj.io/phase': 'Pending'}},
            'spec': {'arguments': {'parameters': [
                {'name': 'repo', 'value': repo}, {'name': 'sha', 'value': old}, {'name': 'ref', 'value': 'pull/7'}]}}}
        self.moved_on(repo, sha(repo, 'pushed during the wait'))
        started, log = poll()
        self.assertIn('has moved on to', log)
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertNotIn(('argo-ci', 'ci-old'), kube.workflows, log)

    def test_a_takeover_of_a_head_the_pr_moved_past_waits_for_the_new_head(self):
        repo, head = self.route()
        new = sha(repo, 'pushed after the claim went stale')
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=31)
        self.moved_on(repo, new)
        started, log = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertFalse(any(d.startswith('cluster: took over') for _, _, d in self.posted_on(head)), log)
        # pull-host-1 has posted nothing on the new head: the next poll claims it.
        started, _ = poll()
        self.assertIn((repo, 'pull/7'), self.refs(started))
        self.assertTrue(any(d.startswith('cluster: claimed ') for _, _, d in self.posted_on(new)))

    def test_with_no_first_sightings_nothing_passes_the_grace(self):
        repo, head = self.route(cm=False)
        started, log = poll()
        self.assertEqual(started, [])
        self.assertIn("can't read ci-first-seen", log)

    def test_a_queued_commit_pullhost1_keeps_refreshing_is_taken_over(self):
        # A pull host refreshed claims every 5 minutes on Checks queued on a stalled lane.
        repo, head = self.route()
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:00:07Z', minutes=45)
        self.pullhost1(head, 'argo-ci/check', 'success', 'nothing changed', minutes=44)
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:43:07Z', minutes=2)
        started, log = poll()
        self.assertIn((repo, 'pull/7'), self.refs(started))
        got = [(c, st, d) for c, st, d in self.posted_on(head) if c == 'argo-ci/all']
        self.assertEqual(len(got), 1, got)
        self.assertRegex(got[0][2], r'^cluster: took over from pull-host-1 \d\d:\d\d:\d\dZ$')
        self.assertIn('claim is stale', log)

    def test_a_long_check_pullhost1_says_is_running_is_left_to_it(self):
        # #48: claimed 31 minutes ago, no result for 16, the renewals say a run is going.
        for tail, taken in ((', running 1', False), ('', True)):
            with self.subTest(tail=tail):
                repo, head = self.route()
                self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=31)
                self.pullhost1(head, 'argo-ci/check', 'success', 'pull-host-1: passed in 9m', minutes=16)
                self.pullhost1(head, 'argo-ci/all', 'pending', f'pull-host-1: claimed 10:10:07Z{tail}', minutes=2)
                started, log = poll()
                self.assertEqual((repo, 'pull/7') in self.refs(started), taken, log)
                self.assertEqual(any('took over' in d for _, _, d in self.posted_on(head)), taken, log)

    def test_a_claim_15_minutes_old_is_taken_over(self):
        repo, head = self.route()
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=16)
        started, log = poll()
        self.assertIn((repo, 'pull/7'), self.refs(started))
        got = [(c, st, d) for c, st, d in self.posted_on(head) if c == 'argo-ci/all']
        self.assertEqual(len(got), 1, got)
        self.assertEqual(got[0][1], 'pending')
        self.assertRegex(got[0][2], r'^cluster: took over from pull-host-1 \d\d:\d\d:\d\dZ$')
        self.assertIn('claim is stale', log)

    def test_a_claim_only_refreshed_for_90_minutes_is_taken_over(self):
        # A live pull host whose jobs never start refreshes its claim every 5 minutes.
        repo, head = self.route()
        for m in range(95, 0, -5):
            self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=m)
        started, log = poll()
        self.assertIn((repo, 'pull/7'), self.refs(started))
        got = [(c, st, d) for c, st, d in self.posted_on(head) if c == 'argo-ci/all']
        self.assertEqual(len(got), 1, got)
        self.assertRegex(got[0][2], r'^cluster: took over from pull-host-1 \d\d:\d\d:\d\dZ$')
        self.assertIn('only refreshed its claim, with no other post, for 90 minutes', log)

    def test_a_refreshed_claim_with_a_recent_result_is_left_alone(self):
        repo, head = self.route()
        # A result 10 minutes ago: not stalled, and held-but-stuck (no result for 15) does not apply.
        for m in range(95, 10, -5):
            self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=m)
        self.pullhost1(head, 'argo-ci/check', 'success', 'pull-host-1: passed in 50m', minutes=10)
        for m in range(5, 0, -5):
            self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=m)
        started, _ = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertEqual(self.posted_on(head), [])

    def test_a_pull_only_repos_head_is_never_claimed_however_long_it_waits(self):
        repo, head = self.route()
        PULLHOST1.update(pull_only='Acme/Platform')
        poll()
        self.seen(60)
        started, log = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertNotIn((repo, 'main'), self.refs(started))
        self.assertEqual(self.posted_on(head), [])
        self.assertEqual(self.posted_on(sha(repo, 'main')), [])
        self.assertFalse(any(n.endswith(head[:12]) for _, n in kube.workflows), log)
        self.assertIn(f'is left for the pull host to claim: {repo} is pull-only', log)
        # Every other repo is claimed past the grace, as before.
        self.assertEqual(len(started), 2 * (len(SEVEN) - 1))
        self.assertTrue(any(d.startswith('cluster: claimed ') for _, _, d in
                            self.posted_on(sha('owner/app', 'pr'))), log)
        # pull host claims it later, when it has a slot: the cluster stays off.
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 20:31:07Z')
        started, _ = poll()
        self.assertNotIn((repo, 'pull/7'), self.refs(started))
        self.assertEqual(self.posted_on(head), [])

    def test_a_pull_only_repos_stale_or_stalled_claim_is_not_taken_over(self):
        stale_why = 'its claim is stale: no refresh for 15 minutes, or held 30 minutes with no result for 15'
        for kind in ('stale', 'held', 'stalled'):
            with self.subTest(kind=kind):
                repo, head = self.route()
                PULLHOST1.update(pull_only=repo)
                if kind == 'stale':
                    self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 19:30:07Z', minutes=31)
                    why = stale_why
                elif kind == 'held':
                    # Refreshed a minute ago, but held 35 minutes with no Check result.
                    self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 19:30:07Z', minutes=35)
                    self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 19:30:07Z', minutes=1)
                    why = stale_why
                elif kind == 'stalled':
                    for m in range(95, 0, -5):
                        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 19:30:07Z', minutes=m)
                    why = 'it has only refreshed its claim, with no other post, for 90 minutes'
                started, log = poll()
                self.assertNotIn((repo, 'pull/7'), self.refs(started), log)
                self.assertEqual(self.posted_on(head), [])
                self.assertIn(f'not taking over {run_name(repo, head)} from pull-host-1 ({why}): {repo} is pull-only', log)

    def test_a_stale_claim_on_a_repo_not_pull_only_is_still_taken_over(self):
        repo, head = self.route()
        PULLHOST1.update(pull_only='owner/app')
        self.pullhost1(head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z', minutes=31)
        started, _ = poll()
        self.assertIn((repo, 'pull/7'), self.refs(started))
        self.assertTrue(any(d.startswith('cluster: took over from pull-host-1 ') for _, _, d in self.posted_on(head)))


class DependencyTests(unittest.TestCase):
    """Health signals (#476): the find step writes down what each dependency
    answered, as its `deps` output, whatever the poll does next."""

    def deps(self):
        box.path('/tmp/deps').unlink(missing_ok=True)
        box.path('/tmp/dep-notes').unlink(missing_ok=True)
        rc, _, log = poll_workflow()
        return rc, json.loads(box.path('/tmp/deps').read_text()), log

    def test_a_poll_where_everything_answers_notes_every_dependency_ok(self):
        world('app')
        rc, deps, log = self.deps()
        self.assertEqual(rc, 0, log)
        self.assertEqual(deps, {'kubernetes-api': 'ok', 'github-token-mint': 'ok', 'github-api': 'ok'})

    def test_the_stopgap_token_has_no_mint_to_fail(self):
        world('token')
        rc, deps, log = self.deps()
        self.assertEqual(rc, 0, log)
        self.assertEqual(deps['github-token-mint'], 'ok')
        self.assertEqual(deps['github-api'], 'ok')

    def test_a_refused_token_mint_says_why(self):
        # An expired CI App key: GitHub answers 401 to the JWT.
        for code, message, reason in [(401, 'Bad credentials', 'unauthorized_401'),
                                      (403, 'Resource not accessible by integration', 'forbidden_403'),
                                      (404, 'Not Found', 'not_found_404')]:
            with self.subTest(code=code):
                world('app')
                gh.fail_code.update({f'/app/installations/{i}/access_tokens': (code, message) for i in (11, 12)})
                rc, deps, log = self.deps()
                self.assertEqual(deps['github-token-mint'], reason, log)
                self.assertEqual(deps['kubernetes-api'], 'ok')

    def test_a_github_api_error_says_why(self):
        # A 404 is an answer about that one repo: GitHub is up (#787).
        for code, reason in [(401, 'unauthorized_401'), (404, 'ok'), (500, 'server_5xx')]:
            with self.subTest(code=code):
                world('app')
                gh.fail_code['/repos/acme/platform/pulls'] = (code, 'no')
                rc, deps, log = self.deps()
                self.assertEqual(deps['github-api'], reason, log)
                self.assertEqual(deps['github-token-mint'], 'ok')


class RecordTests(unittest.TestCase):
    def test_off_by_default_nothing_is_sent_and_the_poll_is_unchanged(self):
        world('app')
        started, _ = poll()
        self.assertEqual((record.events, len(started)), ([], 14))

    @alone
    def test_a_slow_run_record_holds_up_no_other_heads(self):
        # #827: each PR head that starts tells the Run Record and GitHub
        # (queued_head, post_check_run), and the loop waited for those
        # writes before its next head. They now run in the pool beside it.
        # With each Run Record call taking 2 s, a start's two calls (a
        # Queued event, the check run's read) cost the loop 4 s each in
        # series: seven PR heads, 28 s more than with no delay. In the pool
        # the loop waits only for the last of them.
        def loop_seconds(delay):
            world('app')
            recording()
            record.delay = delay
            try:
                started, log = poll()
            finally:
                record.delay = 0
            return int(box.path('/tmp/phase-loop').read_text()), started, log
        base, _, _ = loop_seconds(0)
        slow, started, log = loop_seconds(2)
        prs = [s for s in started if s['ref'].startswith('pull/')]
        self.assertGreaterEqual(len(prs), 5, log)
        # Every start still told the Run Record before the poll ended.
        self.assertEqual(sorted({(e['repo'], e['head']) for e in by_type('queued')}),
                         sorted({(s['repo'], s['sha']) for s in prs}))
        self.assertLess(slow - base, 12, f'loop {slow} s, {base} s with no delay\n{log}')

    def test_a_pr_head_that_starts_is_queued_per_check_with_seen_and_the_attempt_it_will_run_as(self):
        world('app')
        recording()
        started, _ = poll()
        run = next(s for s in started if s['repo'] == 'acme/platform' and s['ref'] == 'pull/7')
        [e] = [e for e in by_type('queued') if e['repo'] == 'acme/platform']
        self.assertEqual((e['check'], e['ring'], e['lane'], e['reason_code'], e['pr'], e['head']),
                         ('gitleaks', 'repo', 'plain', 'poller_pending', 7, run['sha']))
        self.assertEqual((e['run'], e['attempt']), (run['name'], run['attempt']))
        self.assertEqual(e['key'], f"{run['name']}/gitleaks/{run['attempt']}/queued")
        self.assertRegex(e['seen'], r'^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$')

    def test_the_plain_title_and_blurb_skip_the_attribution_and_the_git_title_rides_along(self):
        world('app')
        gh.repos['acme/platform'].pulls[0].update(
            title='feat(argo-ci): words (#676)',
            body='<!-- claude-projects-attribution: {"github_login":"x"} -->\n_Requested by **maintainer** (thread)_\n\n'
                 'Checks now say what they look for.\n\nFirst line of the blurb\nsecond line.\n\nLater paragraph.\n')
        recording()
        poll()
        [e] = [e for e in by_type('queued') if e['repo'] == 'acme/platform']
        self.assertEqual((e['title'], e['blurb'], e['git_title']),
                         ('Checks now say what they look for.', 'First line of the blurb second line.', 'feat(argo-ci): words (#676)'))

    def test_a_pr_with_no_body_sends_the_git_title_alone(self):
        world('app')
        gh.repos['acme/platform'].pulls[0].update(title='fix: a thing', body=None)
        recording()
        poll()
        [e] = [e for e in by_type('queued') if e['repo'] == 'acme/platform']
        self.assertEqual((e.get('title'), e.get('blurb'), e['git_title']), (None, None, 'fix: a thing'))

    def test_a_queued_check_carries_its_words_and_band(self):
        world('app')
        box.path('/ci-checks/acme.platform.gitleaks.sh').write_text(
            '# argo-ci lane: plain\n# argo-ci name: Secret scan\n# argo-ci looks-for: Keys committed by mistake.\n'
            '# argo-ci plain: Reads every changed file.\ntrue\n')
        recording()
        poll()
        [e] = [e for e in by_type('queued') if e['repo'] == 'acme/platform']
        self.assertEqual((e['name'], e['looks_for'], e['plain'], e['band']),
                         ('Secret scan', 'Keys committed by mistake.', 'Reads every changed file.', 'this repo only'))

    def test_a_ring_check_the_repo_covers_itself_is_skipped_not_queued_on_its_prs(self):
        world('app')
        box.path('/ci-checks/_org.secret-scan.sh').write_text(
            '# argo-ci lane: sandbox\n# argo-ci pr-skip-when: gitleaks\ntrue\n')
        recording()
        started, log = poll()
        prs = {s['repo'] for s in started if s['ref'].startswith('pull/')}
        self.assertIn('acme/platform', prs, log)
        self.assertIn('owner/app', prs, log)
        mine = {(e['type'], e['check']): e for e in record.events if e['repo'] == 'acme/platform'}
        self.assertIn(('queued', 'gitleaks'), mine)
        self.assertNotIn(('queued', 'secret-scan'), mine)
        e = mine[('skipped', 'secret-scan')]
        self.assertEqual((e['ring'], e['lane'], e['reason_code'], e['band']),
                         ('org', 'sandbox', 'covered_by_repo_check', 'every repo'))
        self.assertIn('own gitleaks Check', e['reason_text'])
        # A repo with no gitleaks Check of its own still waits for the scan.
        app = {(e['type'], e['check']) for e in record.events if e['repo'] == 'owner/app'}
        self.assertIn(('queued', 'secret-scan'), app)
        self.assertNotIn(('skipped', 'secret-scan'), app)

    def test_a_default_branch_commit_is_not_recorded(self):
        world('app')
        recording()
        started, _ = poll()
        main_heads = {s['sha'] for s in started if s['ref'] == 'main'}
        self.assertFalse([e for e in record.events if e['head'] in main_heads])

    def test_the_run_is_started_with_the_attempt_the_poller_recorded(self):
        world('app')
        started, _ = poll()
        self.assertTrue(all(isinstance(s['attempt'], int) and s['attempt'] > 0 for s in started))
        spec = yaml.safe_load((ENGINE / 'github-poller.yaml').read_text())['spec']['workflowSpec']
        start = next(t for t in spec['templates'] if t['name'] == 'start')
        self.assertIn('name: attempt', start['resource']['manifest'])
        self.assertIn('{{inputs.parameters.attempt}}', start['resource']['manifest'])
        step = next(x for g in spec['templates'][0]['steps'] for x in g if x['name'] == 'start')
        self.assertIn('{{item.attempt}}', [p['value'] for p in step['arguments']['parameters']])

    def test_a_fork_pr_is_not_offered(self):
        world('app')
        repo = gh.repos['owner/app']
        repo.pulls.append({'number': 9, 'sha': sha('app', 'fork'), 'labels': [], 'updated_at': '2026-10-16T00:00:00Z',
                           'fork': 'someone/app'})
        recording()
        started, _ = poll()
        [e] = [e for e in by_type('not_offered') if e['repo'] == 'owner/app']
        self.assertEqual((e['repo'], e['pr'], e['head'], e['check'], e['reason_code']),
                         ('owner/app', 9, sha('app', 'fork'), 'all', 'fork_pr'))
        self.assertNotIn(sha('app', 'fork'), {s['sha'] for s in started})

    def test_a_pr_past_the_first_100_is_not_offered(self):
        world('app')
        repo = gh.repos['owner/docs']
        for n in range(8, 8 + 103):
            repo.pulls.append({'number': n, 'sha': sha('docs', f'p{n}'), 'labels': [], 'updated_at': '2026-10-16T00:00:00Z'})
        recording()
        poll()
        late = [e for e in by_type('not_offered') if e['repo'] == 'owner/docs']
        # 104 open PRs: the poller reads the first 100, so the last four are past it.
        self.assertEqual([(e['pr'], e['reason_code']) for e in late], [(n, 'past_first_100') for n in range(107, 111)])

    def test_a_repo_ci_can_see_but_does_not_watch_is_not_offered(self):
        world('app')
        recording()
        poll()
        [e] = [e for e in by_type('not_offered') if e['repo'] == UNCHECKED]
        self.assertEqual((e['pr'], e['check'], e['reason_code']), (7, 'all', 'repo_not_watched'))
        self.assertEqual([p for p in gh.posted if p[0] == UNCHECKED], [])

    def test_a_service_that_is_down_never_fails_the_poll_is_noted_and_is_tried_once_not_per_event(self):
        # #1063: one look before anything else. Down, it is noted as the
        # dependency run-record and sent nothing, so no event is lost.
        world('app')
        for name in ('dep-notes', 'deps'):
            box.path(f'/tmp/{name}').unlink(missing_ok=True)
        RECORD.update(send='1', url='http://127.0.0.1:1')
        started, log = poll()
        self.assertEqual(len(started), 14)
        self.assertEqual(log.count('run-record: not answering at http://127.0.0.1:1/healthz'), 1, log)
        self.assertEqual(json.loads(box.path('/tmp/deps').read_text())['run-record'], 'other', log)
        self.assertNotIn('not recorded', log)
        self.assertFalse(box.path('/tmp/record-failures').exists(), log)

    def test_a_service_that_goes_down_mid_poll_loses_one_event_and_is_sent_no_more(self):
        # #922 review: the side work runs in pool jobs, and a job can't turn
        # the loop's sending off. Each job and the loop read the count a
        # lost event leaves (record_on). The Run Record answers three calls
        # (the poll's one look at it, #1063, then two of the side work's),
        # then is down: that falls in the poll's first side work, which runs
        # in the loop's shell (side_run), so one event is lost after its 3
        # tries and nothing after it sends again: no job, no Entries read
        # when an older run is cleared, no Not Offered. Before, the loop and
        # those reads kept trying (6 calls, 2 events lost).
        world('app')
        recording()
        record.answer = 3
        started, log = poll()
        self.assertEqual(len(started), 14, log)
        self.assertEqual(record.calls - 3, 3, log)
        self.assertEqual(box.path('/tmp/record-failures').read_text().strip(), '1', log)
        self.assertEqual(len(box.path('/tmp/record-failures.log').read_text().splitlines()), 1, log)

    def test_a_service_that_refuses_never_fails_the_poll(self):
        world('app')
        recording()
        record.refuse = True
        started, _ = poll()
        self.assertEqual(len(started), 14)

    def test_the_failure_count_is_an_output_and_a_metric_of_the_find_step(self):
        spec = yaml.safe_load((ENGINE / 'github-poller.yaml').read_text())['spec']['workflowSpec']
        find = next(t for t in spec['templates'] if t['name'] == 'find')
        out = {p['name']: p for p in find['outputs']['parameters']}
        self.assertEqual(out['record-failures']['valueFrom'], {'path': '/tmp/record-failures', 'default': '0'})
        [m] = [m for m in find['metrics']['prometheus'] if m['name'] == 'ci_record_send_failures_total']
        self.assertEqual(m['counter']['value'], '{{outputs.parameters.record-failures}}')

    def test_the_poll_split_is_published_as_metrics_of_the_find_step(self):
        # #893: one sample per phase, per answer code and per repo state,
        # and none for what a poll cut short never wrote ("none").
        spec = yaml.safe_load((ENGINE / 'github-poller.yaml').read_text())['spec']['workflowSpec']
        find = next(t for t in spec['templates'] if t['name'] == 'find')
        out = {p['name']: p['valueFrom'] for p in find['outputs']['parameters']}
        values = {'outputs.parameters.' + n: 'none' for n in out}
        self.assertEqual(emitted(find, 'ci_poller_phase_seconds', values), [])
        for i, p in enumerate(PHASES):
            self.assertEqual(out[f'phase-{p.replace("_", "-")}'], {'path': f'/tmp/phase-{p}', 'default': 'none'})
            values[f'outputs.parameters.phase-{p.replace("_", "-")}'] = str(i)
        values.update({'outputs.parameters.requests-200': '3', 'outputs.parameters.requests-304': '18',
                       'outputs.parameters.requests-other': '0', 'outputs.parameters.repos-watched': '7',
                       'outputs.parameters.repos-polled': '7', 'outputs.parameters.repos-zero-prs': '2',
                       'outputs.parameters.stale-prs': '1'})
        self.assertEqual(emitted(find, 'ci_poller_phase_seconds', values),
                         [({'phase': p, 'install': 'test'}, float(i)) for i, p in enumerate(PHASES)])
        self.assertEqual(emitted(find, 'ci_poller_github_requests_total', values),
                         [({'code': c, 'install': 'test'}, v) for c, v in [('200', 3.0), ('304', 18.0), ('other', 0.0)]])
        self.assertEqual(emitted(find, 'ci_poller_repos', values),
                         [({'state': st, 'install': 'test'}, v) for st, v in [('watched', 7.0), ('polled', 7.0), ('zero_prs', 2.0)]])
        self.assertEqual(emitted(find, 'ci_poller_stale_prs', values), [({'install': 'test'}, 1.0)])

    def old_run(self, name, sha_, pr, phase='Pending'):
        key = hashlib.sha1(f'acme/platform pull/{pr}'.encode()).hexdigest()
        kube.workflows['argo-ci', name] = {
            'metadata': {'name': name, 'resourceVersion': '5', 'labels': {
                'app.kubernetes.io/part-of': 'argo-ci', 'argo-ci/head': key, 'argo-ci/sha': sha_,
                'workflows.argoproj.io/phase': phase}},
            'spec': {'arguments': {'parameters': [
                {'name': 'repo', 'value': 'acme/platform'}, {'name': 'sha', 'value': sha_}, {'name': 'ref', 'value': f'pull/{pr}'}]}}}

    def test_a_queued_run_replaced_by_a_newer_commit_closes_the_old_heads_open_entries_as_stopped(self):
        world('app')
        recording()
        old = sha('platform', 'old')
        self.old_run('ci-old', old, 7)
        entry = lambda name, state, attempt: {'check': name, 'state': state, 'run': 'ci-old', 'attempts': [{'attempt': attempt}]}
        record.heads['acme/platform', 7, old] = [entry('gitleaks', 'Queued', 3), entry('unit', 'Running', 4),
                                                      entry('lint', 'Passed', 3), entry('docs', 'Skipped', 3)]
        poll()
        closed = {e['check']: e for e in by_type('stopped')}
        self.assertEqual(sorted(closed), ['gitleaks', 'unit'])
        e = closed['unit']
        self.assertEqual((e['head'], e['pr'], e['run'], e['attempt'], e['reason_code']), (old, 7, 'ci-old', 4, 'newer_commit'))
        self.assertEqual(e['key'], 'ci-old/unit/4/stopped')

    def test_a_pr_closed_or_merged_closes_its_runs_entries_as_stopped_pr_closed(self):
        world('app')
        recording()
        gone = sha('platform', 'gone')
        self.old_run('ci-gone', gone, 99)
        record.heads['acme/platform', 99, gone] = [{'check': 'gitleaks', 'state': 'Queued', 'run': 'ci-gone', 'attempts': [{'attempt': 1}]}]
        poll()
        [e] = by_type('stopped')
        self.assertEqual((e['pr'], e['check'], e['reason_code']), (99, 'gitleaks', 'pr_closed'))

    def test_closing_a_waiting_runs_entries_refreshes_the_argo_ci_check_run(self):
        world('app')
        recording()
        old = sha('platform', 'old')
        self.old_run('ci-old', old, 7)
        record.heads['acme/platform', 7, old] = [
            {'check': 'gitleaks', 'state': 'Queued', 'run': 'ci-old', 'attempts': [{'attempt': 3}]}]
        poll()
        runs = [c for c in gh.repos['acme/platform'].check_runs if c['head_sha'] == old]
        self.assertEqual([c['name'] for c in runs], ['Argo CI'])


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def push_event(head, at):
    return {'type': 'PushEvent', 'created_at': iso(at), 'payload': {'ref': 'refs/heads/x', 'head': head}}


def argo_fill(text, values):
    """Argo's own substitution of {{inputs.parameters.x}} and the like, from values."""
    return re.sub(r'\{\{((?:inputs|outputs|workflow)\.parameters\.[\w-]+)\}\}', lambda m: values[m[1]], text)


def used_up(inst, until=3000):
    """Installation INST has no calls left for UNTIL more seconds, to a whole
    second, as GitHub's header says it."""
    gh.used[inst], gh.resets[inst] = gh.limit, int(time.time()) + until


class CallsLeftTests(unittest.TestCase):
    """#54: the control loops used up an installation's hourly GitHub calls,
    and one empty installation held back every repo's new commits."""

    def setUp(self):
        world('app')
        kube.configmaps['argo-ci', 'ci-poller-cache'] = {}
        all_passed()
        for _ in range(2):
            poll()
        lists_read()
        gh.calls.clear()
        gh.replies.clear()
        gh.posted.clear()

    def path(self):
        return box.path('/tmp/path').read_text().strip()

    def cache(self):
        return kube.configmaps['argo-ci', 'ci-poller-cache']

    def push(self, repo, **pr):
        head = sha(repo, 'pushed')
        gh.repos[repo].pulls[0].update(sha=head, updated_at=fakes.now(), **pr)
        return head

    def test_quiet_polls_are_idle_and_ask_for_no_repo_and_no_pr_list(self):
        # The fake's ETags change with the token, as GitHub's do: no poll
        # was ever idle (#54, #56).
        for _ in range(2):
            started, log = poll()
            self.assertEqual((started, self.path()), ([], 'idle'), log)
        self.assertEqual(pulls_asked(), set())
        self.assertEqual([p for _, p, _ in gh.calls if re.fullmatch(r'/repos/[^/]+/[^/]+', p)], [])

    def test_a_list_read_for_its_age_leaves_the_poll_idle_and_is_not_read_again(self):
        lists_read(minutes_ago=5)
        self.assertEqual((poll()[0], self.path()), ([], 'idle'))
        self.assertEqual(pulls_asked(), set(SEVEN))
        gh.replies.clear()
        self.assertEqual((poll()[0], self.path()), ([], 'idle'))
        self.assertEqual(pulls_asked(), set())

    def test_a_push_or_a_new_pr_is_noticed_on_the_next_poll(self):
        head = self.push('owner/app')
        new = sha('acme/platform', 'pr9')
        gh.repos['acme/platform'].pulls.append({'number': 9, 'sha': new, 'labels': [], 'updated_at': fakes.now()})
        started, log = poll()
        self.assertEqual({(s['ref'], s['sha']) for s in started}, {('pull/7', head), ('pull/9', new)}, log)
        self.assertEqual(pulls_asked(), {'owner/app', 'acme/platform'})

    def test_a_pr_of_a_branch_already_pushed_is_noticed_on_the_next_poll(self):
        # Only open_issues_count moves: its branch was pushed before.
        repo = gh.repos['owner/app']
        repo.pulls.append({'number': 9, 'sha': repo.pulls[0]['sha'], 'labels': [], 'updated_at': fakes.now()})
        poll()
        self.assertEqual(pulls_asked(), {'owner/app'})

    def test_a_label_that_follows_its_push_is_noticed_on_the_next_poll(self):
        # A label moves nothing in the repo list, so the list is read on
        # every poll for 5 minutes after the push that did.
        head = self.push('owner/app')
        started, _ = poll()
        [s] = started
        self.assertEqual(s['priority'], 1)
        gh.repos['owner/app'].pulls[0].update(labels=['ci-priority'], updated_at=fakes.now())
        _, log = poll()
        self.assertIn(f'raised {run_name("owner/app", head)} to priority 10', log)

    def test_an_empty_installation_holds_back_no_other(self):
        # 25 Dec 2026: the other installation's waiting commits were claimed
        # 11 minutes late, by when the pod had been killed once.
        before = {k: v for k, v in self.cache().items() if k.startswith('owner.')}
        used_up(12)
        waiting, held = self.push('acme/platform'), self.push('owner/app')
        t = time.time()
        rc, started, log = poll_workflow()
        self.assertLess(time.time() - t, 60, log)
        self.assertEqual(rc, 0, log)   # not failed through "unwatched"
        self.assertEqual([(s['repo'], s['sha']) for s in started], [('acme/platform', waiting)], log)
        self.assertNotIn('not watched', log)
        self.assertEqual(log.count("skip owner's repos: its GitHub installation has no calls left"), 1, log)
        self.assertEqual({k: v for k, v in self.cache().items() if k.startswith('owner.')}, before)
        # After the reset they are taken up from the cache.
        gh.used.clear()
        gh.replies.clear()
        started, log = poll()
        self.assertEqual([(s['repo'], s['sha']) for s in started], [('owner/app', held)], log)

    def test_an_installation_that_runs_out_mid_poll_ends_there(self):
        before = {k: v for k, v in self.cache().items() if k.startswith('owner.')}
        # Enough for its list, and little more.
        gh.used[12], gh.resets[12] = gh.limit - 3, time.time() + 3000
        for r in SEVEN:
            self.push(r)
        t = time.time()
        started, log = poll()
        self.assertLess(time.time() - t, 60, log)
        self.assertIn('acme/platform', [s['repo'] for s in started], log)
        self.assertNotIn('not watched', log)
        self.assertEqual(set(self.cache()) & set(before), set(before))
        for key in before:
            self.assertEqual(set(json.loads(self.cache()[key])), set(json.loads(before[key])), key)

    def test_an_empty_installation_with_nothing_known_of_it_is_not_lost(self):
        kube.configmaps['argo-ci', 'ci-poller-cache'] = {}
        used_up(12)
        rc, _, log = poll_workflow()
        self.assertEqual(rc, 0, log)
        self.assertNotIn('not watched', log)

    def test_the_only_installation_being_empty_fails_no_loop(self):
        # Nothing is known of it either: no cache, and ci-verbs has none.
        del gh.installations[11]
        del gh.repos['acme/platform']
        for f in box.path('/ci-checks').glob('acme.platform.*'):
            f.unlink()
        used_up(12)
        for loop in (poll_workflow, lambda: run('rerun.yaml'), lambda: run('components/verbs/verbs.yaml')):
            kube.configmaps['argo-ci', 'ci-poller-cache'] = {}
            r = loop()
            rc, log = (r[0], r[2]) if isinstance(r, tuple) else (r.returncode, r.stderr)
            self.assertEqual(rc, 0, log)
            self.assertIn("skip owner's repos: its GitHub installation has no calls left", log)
            self.assertNotIn('not watched', log)

    def test_a_new_pr_is_noticed_while_the_repo_list_cannot_be_read(self):
        # GitHub's list fails but the repo answers: what the list said
        # before can't show the PR, so the repo is asked itself.
        app = gh.repos['owner/app']
        app.pulls.clear()
        poll()
        lists_read(minutes_ago=80)
        gh.fail_code['/installation/repositories'] = (502, 'Server Error')
        new = sha('owner/app', 'pr9')
        app.pulls.append({'number': 9, 'sha': new, 'labels': [], 'updated_at': fakes.now()})
        started, log = poll()
        self.assertEqual([(s['ref'], s['sha']) for s in started], [('pull/9', new)], log)

    def test_a_reset_seconds_away_is_waited_for(self):
        used_up(12, until=4)
        gh.on_request = lambda *_: gh.used.pop(12, None) if time.time() > gh.resets.get(12, 0) else None
        head = self.push('owner/app')
        started, log = poll()
        self.assertEqual([s['sha'] for s in started], [head], log)

    def test_the_poll_says_what_each_installation_had_left(self):
        gh.limit, gh.used = 1000, {11: 0, 12: 940}
        poll()
        left = json.loads(box.path('/tmp/calls-left').read_text())
        self.assertGreater(left['acme'], 0.9)
        self.assertTrue(0 < left['owner'] < 0.06, left)


class IdleTests(unittest.TestCase):
    """#34: a poll that finds nothing new (every repo's reads unchanged, no
    run changed since the last full pass, nothing carried over) ends after
    the prefetch, with no loop, not_offered, cleanup or write_back, and
    says so (its path output and ci_poller_polls_total). Anything that
    changed still gets the full pass and starts or posts what it did
    before."""

    def setUp(self):
        world('app')
        kube.configmaps['argo-ci', 'ci-poller-cache'] = {}
        all_passed()

    def runs(self, started):
        for s in started:
            gh.status(s['repo'], s['sha'], 'argo-ci/all', 'success', 'Passed', fakes.APP_SLUG + '[bot]')
            self.finished(s['name'])

    def finished(self, name, phase='Succeeded', **labels):
        kube.workflows['argo-ci', name] = {'metadata': {
            'name': name, 'uid': 'uid-' + name, 'resourceVersion': '1', 'creationTimestamp': days_ago(0.1),
            'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'workflows.argoproj.io/phase': phase,
                       'workflows.argoproj.io/completed': 'true' if phase != 'Running' else 'false', **labels}}}

    def settle(self):
        """Polls until the next would be idle: every head has its run and a
        result, and the cache holds the runs' fingerprint."""
        for _ in range(4):
            started, _ = poll()
            self.runs(started)
            if not started:
                break
        poll()
        gh.replies.clear()
        gh.posted.clear()
        kube.created.clear()

    def path(self):
        return box.path('/tmp/path').read_text().strip()

    def phases_written(self):
        return [p for p in PHASES if box.path(f'/tmp/phase-{p}').exists()]

    def test_an_idle_poll_skips_the_loop_and_records_success(self):
        self.settle()
        lists_read()
        cache = dict(kube.configmaps['argo-ci', 'ci-poller-cache'])
        rc, started, log = poll_workflow()
        self.assertEqual(rc, 0, log)
        self.assertEqual(started, [])
        self.assertEqual(self.path(), 'idle', log)
        self.assertIn('poll path: idle', log)
        # The loop, not_offered, cleanup and write_back never ran.
        self.assertEqual(self.phases_written(), ['setup', 'prefetch', 'statuses'])
        self.assertNotIn('poll: ', log)
        self.assertEqual(gh.posted, [])
        self.assertEqual(kube.created, [])
        self.assertEqual([p for _, p, _ in gh.replies if p.startswith('/repos/') and not p.endswith('/installation')], [])
        self.assertEqual(kube.configmaps['argo-ci', 'ci-poller-cache'], cache)
        # Its metrics still say what GitHub answered.
        self.assertEqual(box.path('/tmp/requests-200').read_text().strip(), '0')
        self.assertEqual(box.path('/tmp/repos-watched').read_text().strip(), str(len(SEVEN)))

    def test_the_path_is_published_as_a_metric_of_the_find_step(self):
        spec = yaml.safe_load((ENGINE / 'github-poller.yaml').read_text())['spec']['workflowSpec']
        find = next(t for t in spec['templates'] if t['name'] == 'find')
        out = {p['name']: p['valueFrom'] for p in find['outputs']['parameters']}
        self.assertEqual(out['path'], {'path': '/tmp/path', 'default': 'none'})
        for path in ('idle', 'full'):
            self.assertEqual(emitted(find, 'ci_poller_polls_total', {'outputs.parameters.path': path}),
                             [({'path': path, 'install': 'test'}, 1.0)])
        self.assertEqual(emitted(find, 'ci_poller_polls_total', {'outputs.parameters.path': 'none'}), [])

    def full(self):
        rc, started, log = poll_workflow()
        self.assertEqual(rc, 0, log)
        self.assertEqual(self.path(), 'full', log)
        self.assertIn('loop', self.phases_written())
        return started, log

    def test_a_new_push_takes_the_full_path_and_starts_that_head_alone(self):
        self.settle()
        pushed = sha('owner/app', 'pushed')
        gh.repos['owner/app'].pulls[0].update(sha=pushed, updated_at=fakes.now())
        started, log = self.full()
        self.assertEqual([(s['repo'], s['ref'], s['sha']) for s in started], [('owner/app', 'pull/7', pushed)])
        self.assertEqual([(r, x, b['description']) for r, x, b in gh.posted],
                         [('owner/app', pushed, 'Queued')])

    def test_a_new_pr_takes_the_full_path_and_starts_it(self):
        self.settle()
        new = sha('owner/docs', 'pr9')
        gh.repos['owner/docs'].pulls.append({'number': 9, 'sha': new, 'labels': [], 'updated_at': fakes.now()})
        started, _ = self.full()
        self.assertEqual([(s['repo'], s['ref'], s['sha']) for s in started], [('owner/docs', 'pull/9', new)])

    def test_a_run_that_finishes_takes_the_full_path_and_starts_nothing(self):
        repo = 'owner/media'
        name = run_name(repo, sha(repo, 'pr'))
        self.settle()
        self.finished(name, phase='Running')
        poll()
        gh.posted.clear()
        self.assertEqual(self.path(), 'full')
        # Nothing changed since that full pass: idle.
        poll()
        self.assertEqual(self.path(), 'idle')
        self.finished(name)
        started, _ = self.full()
        self.assertEqual(started, [])
        self.assertEqual(gh.posted, [])

    def test_a_head_whose_statuses_are_due_a_read_takes_the_full_path(self):
        # A lost run: argo-ci/all pending for 20 minutes and no run left.
        repo, head = 'acme/platform', sha('acme/platform', 'pr')
        # Its run is kept (finished), so the cache never holds it final.
        self.finished(run_name(repo, head))
        self.settle()
        del kube.workflows['argo-ci', run_name(repo, head)]
        gh.status(repo, head, 'argo-ci/all', 'pending', 'Running 2/5', fakes.APP_SLUG + '[bot]')
        gh.repos[repo].statuses[head][-1]['created_at'] = (
            datetime.now(timezone.utc) - timedelta(minutes=20)).strftime('%Y-%m-%dT%H:%M:%SZ')
        started, _ = self.full()
        self.assertEqual([(s['repo'], s['ref']) for s in started], [(repo, 'pull/7')])
        self.assertIn((repo, head, 'argo-ci/all', 'pending', 'Queued again: its run was lost'),
                      [(r, x, b['context'], b['state'], b['description']) for r, x, b in gh.posted])

    def test_a_quiet_head_due_for_a_requeue_takes_the_full_path(self):
        # #895: a quiet PR's lost run is queued again once the PR is updated.
        repo, head = 'owner/app', sha('owner/app', 'pr')
        pr = gh.repos[repo].pulls[0]
        pr['updated_at'] = days_ago(31)
        gh.status(repo, head, 'argo-ci/all', 'pending', 'Running 2/5', fakes.APP_SLUG + '[bot]')
        gh.repos[repo].statuses[head][-1]['created_at'] = days_ago(31)
        self.settle()
        poll()
        self.assertEqual(self.path(), 'idle')
        pr['updated_at'] = fakes.now()
        started, _ = self.full()
        self.assertIn((repo, 'pull/7', head), [(s['repo'], s['ref'], s['sha']) for s in started])

    def test_an_older_run_left_to_stop_takes_the_full_path(self):
        # A run of the PR's older head that a poll could not end is ended by
        # the next one, idle or not.
        repo = 'owner/plugin'
        self.settle()
        key = hashlib.sha1(f'{repo} pull/7'.encode()).hexdigest()
        old = run_name(repo, sha(repo, 'older'))
        kube.workflows['argo-ci', old] = {'metadata': {
            'name': old, 'uid': 'uid-' + old, 'resourceVersion': '5', 'creationTimestamp': days_ago(0.1),
            'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'argo-ci/head': key,
                       'workflows.argoproj.io/phase': 'Running'}}}
        poll()
        self.assertEqual(self.path(), 'full')
        self.assertIn((old, {'argo-ci/stopped': 'true'}),
                      [(n, b['metadata'].get('labels')) for _, n, b in kube.patched])
        # It stays unfinished, and was told to stop: the next poll leaves it,
        # and is idle.
        kube.workflows['argo-ci', old]['metadata']['labels']['argo-ci/stopped'] = 'true'
        poll()
        poll()
        self.assertEqual(self.path(), 'idle')

    def test_an_orphan_takes_the_full_path_and_is_stopped(self):
        self.settle()
        key = hashlib.sha1(b'owner/app pull/99').hexdigest()
        old = run_name('owner/app', sha('owner/app', 'closed'))
        kube.workflows['argo-ci', old] = {'metadata': {
            'name': old, 'uid': 'uid-' + old, 'resourceVersion': '5', 'creationTimestamp': days_ago(0.1),
            'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'argo-ci/head': key, 'argo-ci/stopped': 'true',
                       'workflows.argoproj.io/phase': 'Running'}}}
        poll()
        # The runs changed (a new one): full, and its fingerprint is kept.
        self.assertEqual(self.path(), 'full')
        kube.patched.clear()
        # Started and told to stop already, so nothing more is done to it:
        # with nothing else new, the next poll is idle.
        poll()
        self.assertEqual(self.path(), 'idle')
        self.assertEqual(kube.patched, [])

    def test_an_orphan_not_yet_stopped_keeps_polls_full_until_it_is(self):
        self.settle()
        key = hashlib.sha1(b'owner/app pull/99').hexdigest()
        old = run_name('owner/app', sha('owner/app', 'closed'))
        kube.workflows['argo-ci', old] = {'metadata': {
            'name': old, 'uid': 'uid-' + old, 'resourceVersion': '5', 'creationTimestamp': days_ago(0.1),
            'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'argo-ci/head': key,
                       'workflows.argoproj.io/phase': 'Running'}}}
        poll()
        poll()
        # The fake keeps the stop's patch in its spec, not its labels: the
        # run still reads as not stopped, so every poll tries again.
        self.assertEqual(self.path(), 'full')
        self.assertEqual([n for _, n, _ in kube.patched], [old, old])

    def test_a_grace_deadline_due_takes_the_full_path_and_claims_the_head(self):
        PULLHOST1.update(login=PULLHOST1_LOGIN)
        kube.configmaps[('argo-ci', 'ci-first-seen')] = {}
        repo = 'acme/platform'
        self.settle()
        head = sha(repo, 'grace')
        gh.repos[repo].pulls[0].update(sha=head, updated_at=fakes.now())
        started, log = self.full()
        self.assertEqual(started, [])
        self.assertIn('waits for the pull host', log)
        # Waiting out the grace: a head with no run is due a read every poll.
        cm = kube.configmaps[('argo-ci', 'ci-first-seen')]
        cm[head] = str(int(cm[head]) - 200)
        started, _ = self.full()
        self.assertEqual([(s['repo'], s['sha']) for s in started], [(repo, head)])
        self.assertRegex([b['description'] for _, x, b in gh.posted if x == head][0], r'^cluster: claimed ')

    def test_full_and_idle_polls_start_and_post_the_same_as_before_the_change(self):
        # The full pass's work for one change is the same however many
        # repos are quiet around it: the run it makes is the start
        # template's own (MadeByFindTests), and nothing else is made.
        self.settle()
        pushed = sha('owner/labs', 'pushed')
        gh.repos['owner/labs'].pulls[0].update(sha=pushed, updated_at=fakes.now())
        started, _ = self.full()
        [made] = [w for _, w in kube.created]
        self.assertEqual(made['metadata']['name'], run_name('owner/labs', pushed))
        self.assertEqual(made['metadata']['labels']['argo-ci/head'],
                         hashlib.sha1(b'owner/labs pull/7').hexdigest())

    def test_with_the_direct_route_a_head_the_pull_host_passed_is_cached_and_the_next_poll_is_idle(self):
        # An Install with the direct route on: a head the pull host summed up
        # (no run of the cluster's) was due a Statuses read every poll, so
        # no poll was idle. It is cached final like CI's own, and so is a
        # history commit only the pull host posted on (the walk's "walked").
        PULLHOST1.update(login=PULLHOST1_LOGIN)
        kube.configmaps[('argo-ci', 'ci-first-seen')] = {}
        repo = 'acme/platform'
        h1 = sha(repo, 'h1')
        gh.repos[repo].statuses[h1] = []
        gh.status(repo, h1, 'argo-ci/all', 'success', 'pull-host-1: all checks passed', PULLHOST1_LOGIN)
        self.settle()
        poll()
        self.assertEqual(self.path(), 'idle')
        head = sha(repo, 'pulled')
        gh.status(repo, head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 10:00:00Z', PULLHOST1_LOGIN)
        gh.status(repo, head, 'argo-ci/all', 'success', 'pull-host-1: all checks passed', PULLHOST1_LOGIN)
        gh.repos[repo].pulls[0].update(sha=head, updated_at=fakes.now())
        started, _ = self.full()
        self.assertEqual(started, [])
        self.assertEqual(gh.posted, [])
        gh.replies.clear()
        rc, started, log = poll_workflow()
        self.assertEqual(rc, 0, log)
        self.assertEqual(started, [])
        self.assertEqual(self.path(), 'idle', log)
        self.assertEqual(gh.posted, [])
        self.assertEqual([p for _, p, _ in gh.replies if '/statuses' in p or p.endswith('/status')], [])

    def pullhost_passed(self):
        """The direct route on, every head settled, and the PR head of
        acme/platform summed up by the pull host with no run of the
        cluster's: cached as the pull host's final, the next poll idle."""
        PULLHOST1.update(login=PULLHOST1_LOGIN)
        kube.configmaps[('argo-ci', 'ci-first-seen')] = {}
        repo = 'acme/platform'
        h1 = sha(repo, 'h1')
        gh.repos[repo].statuses[h1] = []
        gh.status(repo, h1, 'argo-ci/all', 'success', 'pull-host-1: all checks passed', PULLHOST1_LOGIN)
        self.settle()
        head = sha(repo, 'pulled')
        self.pullhost(repo, head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 10:00:00Z', 30)
        self.pullhost(repo, head, 'argo-ci/all', 'success', 'pull-host-1: all checks passed', 25)
        gh.repos[repo].pulls[0].update(sha=head, updated_at='2026-12-23T10:00:00Z')
        self.full()
        rc, started, log = poll_workflow()
        self.assertEqual((rc, started, self.path()), (0, [], 'idle'), log)
        return repo, head

    def pullhost(self, repo, head, context, state, description, minutes):
        gh.status(repo, head, context, state, description, PULLHOST1_LOGIN)
        then = datetime.now(timezone.utc) - timedelta(minutes=minutes)
        gh.repos[repo].statuses[head][-1]['created_at'] = then.strftime('%Y-%m-%dT%H:%M:%SZ')

    def age_pullhost_finals(self, repo, minutes):
        """The cache's last read of the pull host's finals moved back by MINUTES."""
        cm = kube.configmaps['argo-ci', 'ci-poller-cache']
        entry = json.loads(cm[repo.replace('/', '.')])
        for f in entry.get('phfinal', []):
            f['read'] -= minutes * 60
        cm[repo.replace('/', '.')] = json.dumps(entry)

    def test_a_rerun_on_the_pull_host_that_hands_a_check_over_is_seen(self):
        # #34 review of 176adf6d, first row: a head the pull host passed was
        # cached final for good, so its rerun that hands argo-ci/windows to
        # the cluster went unseen. Its PR's update makes it read again.
        repo, head = self.pullhost_passed()
        self.pullhost(repo, head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 10:30:00Z, rerun 2', 2)
        self.pullhost(repo, head, 'argo-ci/windows', 'pending', 'pull-host-1: needs the cluster', 2)
        gh.repos[repo].pulls[0].update(updated_at='2026-12-23T10:30:00Z')
        mine = []
        for _ in range(3):
            started, _ = poll()
            mine += [s for s in started if s['sha'] == head]
        self.assertEqual([(s['only'], s['takeover']) for s in mine], [('windows', '')])

    def test_a_rerun_on_the_pull_host_whose_claim_goes_stale_is_taken_over(self):
        # The same review, second row: the pull host's rerun claims the head
        # and stops renewing; 20 minutes on, the cluster takes it over. Seen
        # whether the PR was updated or not (then once the last read is
        # older than the limit).
        for updated in (True, False):
            with self.subTest(updated=updated):
                world('app')
                kube.configmaps['argo-ci', 'ci-poller-cache'] = {}
                all_passed()
                repo, head = self.pullhost_passed()
                self.pullhost(repo, head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 10:30:00Z, rerun 2', 20)
                if updated:
                    gh.repos[repo].pulls[0].update(updated_at='2026-12-23T10:30:00Z')
                else:
                    self.age_pullhost_finals(repo, 6)
                mine = []
                for _ in range(3):
                    started, log = poll()
                    mine += [s for s in started if s['sha'] == head]
                self.assertEqual(len(mine), 1, log)
                self.assertNotEqual(mine[0]['takeover'], '')

    def test_two_prs_on_a_head_the_pull_host_passed_still_let_polls_go_idle(self):
        # #34 review of 6894f72e: with two open PRs on one head updated at
        # different times, the write kept the first PR's updated_at and the
        # check the last's, so the head was due a read on every poll. Both
        # now keep the newest; an update to either PR still reads it again.
        PULLHOST1.update(login=PULLHOST1_LOGIN)
        kube.configmaps[('argo-ci', 'ci-first-seen')] = {}
        repo = 'acme/platform'
        h1 = sha(repo, 'h1')
        gh.repos[repo].statuses[h1] = []
        gh.status(repo, h1, 'argo-ci/all', 'success', 'pull-host-1: all checks passed', PULLHOST1_LOGIN)
        self.settle()
        head = sha(repo, 'pulled')
        self.pullhost(repo, head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 10:00:00Z', 30)
        self.pullhost(repo, head, 'argo-ci/all', 'success', 'pull-host-1: all checks passed', 25)
        gh.repos[repo].pulls[0].update(sha=head, updated_at='2026-12-23T11:00:00Z')
        gh.repos[repo].pulls.append({'number': 9, 'sha': head, 'labels': [], 'updated_at': '2026-12-23T10:00:00Z'})
        self.full()
        paths = []
        for _ in range(4):
            rc, started, log = poll_workflow()
            self.assertEqual((rc, started), (0, []), log)
            paths.append(self.path())
        self.assertEqual(paths, ['idle'] * 4)
        gh.repos[repo].pulls[1].update(updated_at='2026-12-23T12:00:00Z')  # the older PR is updated
        gh.replies.clear()
        poll()
        self.assertTrue([p for _, p, _ in gh.replies if head in p and '/status' in p], gh.replies)

    def test_a_pull_host_error_is_never_cached(self):
        # The pull host retries an errored head itself, maybe with no PR
        # update: it is read every poll.
        PULLHOST1.update(login=PULLHOST1_LOGIN)
        kube.configmaps[('argo-ci', 'ci-first-seen')] = {}
        self.settle()
        repo, head = 'acme/platform', sha('acme/platform', 'errored')
        self.pullhost(repo, head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 10:00:00Z', 30)
        self.pullhost(repo, head, 'argo-ci/all', 'error', 'pull-host-1: could not run', 25)
        gh.repos[repo].pulls[0].update(sha=head, updated_at='2026-12-23T10:00:00Z')
        self.full()
        entry = json.loads(kube.configmaps['argo-ci', 'ci-poller-cache'][repo.replace('/', '.')])
        self.assertNotIn(head, entry.get('final', []) + [f['sha'] for f in entry.get('phfinal', [])])
        gh.replies.clear()
        poll()
        self.assertTrue([p for _, p, _ in gh.replies if head in p and '/status' in p], gh.replies)

    def pullhost_finals(self, repo):
        entry = json.loads(kube.configmaps['argo-ci', 'ci-poller-cache'][repo.replace('/', '.')])
        return sorted((f['sha'], f['updated'], f['read']) for f in entry['phfinal'])

    def test_pull_host_finals_of_two_repos_fall_due_together(self):
        # #56: a full pass reads only the moved repo's again, and gives them
        # the read time the other repo's still have, so one full poll does
        # for both.
        PULLHOST1.update(login=PULLHOST1_LOGIN)
        kube.configmaps[('argo-ci', 'ci-first-seen')] = {}
        two = ('acme/platform', 'owner/app')
        for repo in two:
            head = gh.repos[repo].pulls[0]['sha']
            gh.repos[repo].statuses[head] = []
            self.pullhost(repo, head, 'argo-ci/all', 'success', 'pull-host-1: all checks passed', 25)
            gh.repos[repo].pulls[0].update(updated_at='2026-12-23T10:00:00Z')
        self.settle()
        lists_read()
        self.age_cache(2)
        held = self.pullhost_finals('owner/app')
        gh.repos['acme/platform'].pulls[0].update(updated_at='2026-12-23T12:00:00Z')
        lists_read(minutes_ago=5, repos=['acme/platform'])
        gh.replies.clear()
        self.full()
        self.assertEqual([p.split('/')[3] for _, p, _ in gh.replies if p.endswith('/statuses')], ['platform'])
        self.assertEqual(self.pullhost_finals('owner/app'), held)
        self.assertEqual({f[2] for r_ in two for f in self.pullhost_finals(r_)}, {held[0][2]})
        poll()
        self.assertEqual(self.path(), 'idle')

    def age_cache(self, minutes):
        """Every time the poller cache holds (the pull host's finals' read
        times and the last full pass) moved back by MINUTES: the next poll
        runs MINUTES later, as far as the poller can tell."""
        cm = kube.configmaps['argo-ci', 'ci-poller-cache']
        for k, v in list(cm.items()):
            if k == '_full':
                cm[k] = str(int(v) - minutes * 60)
            elif not k.startswith('_'):
                entry = json.loads(v)
                for f in entry.get('phfinal', []):
                    f['read'] -= minutes * 60
                cm[k] = json.dumps(entry)

    def test_pull_host_finals_from_different_minutes_fall_due_together(self):
        # #34 spec review of f69c14d: each pull-host final kept its own read
        # time, so heads finished at minutes 0, 2 and 4 fell due at 5, 7 and
        # 9, each forcing a full poll. A full pass reads them all again with
        # one read time: at most one full poll in any 5 minutes after the
        # last change.
        PULLHOST1.update(login=PULLHOST1_LOGIN)
        kube.configmaps[('argo-ci', 'ci-first-seen')] = {}
        repo = 'acme/platform'
        h1 = sha(repo, 'h1')
        gh.repos[repo].statuses[h1] = []
        gh.status(repo, h1, 'argo-ci/all', 'success', 'pull-host-1: all checks passed', PULLHOST1_LOGIN)
        self.settle()
        heads = [sha(repo, f'pulled-{i}') for i in range(3)]
        gh.repos[repo].pulls[:] = [{'number': 7 + 2 * i, 'sha': h, 'labels': [], 'updated_at': '2026-12-23T10:00:00Z'}
                                   for i, h in enumerate(heads)]
        for h in heads:
            self.pullhost(repo, h, 'argo-ci/all', 'pending', 'pull-host-1: claimed 10:00:00Z', 1)
        paths = []
        for minute in range(20):
            if minute in (0, 2, 4):
                self.pullhost(repo, heads[minute // 2], 'argo-ci/all', 'success', 'pull-host-1: all checks passed', 0)
            if minute:
                self.age_cache(1)
            rc, started, log = poll_workflow()
            self.assertEqual((rc, started), (0, []), log)
            paths.append(self.path())
        entry = json.loads(kube.configmaps['argo-ci', 'ci-poller-cache'][repo.replace('/', '.')])
        self.assertEqual(sorted(f['sha'] for f in entry['phfinal']), sorted(heads))
        self.assertEqual(len({f['read'] for f in entry['phfinal']}), 1, entry['phfinal'])
        after = paths[5:]
        for i in range(len(after) - 4):
            self.assertLessEqual(after[i:i + 5].count('full'), 1, paths)
        self.assertIn('full', after, paths)  # they are still read again

    def test_a_full_pass_reads_the_pull_host_finals_side_by_side(self):
        # #34 backup review of d89940a: a full pass read every cached
        # pull-host final one at a time in the loop, so with 30 of them a
        # push elsewhere waited 22.7 s against 11.2 s on main. They now go
        # through the read pool, as on main (the reference poll below, where
        # they are due a read in the prefetch, as main read them).
        PULLHOST1.update(login=PULLHOST1_LOGIN)
        kube.configmaps[('argo-ci', 'ci-first-seen')] = {}
        repo = 'acme/platform'
        heads = [sha(repo, f'pulled-{i}') for i in range(30)]
        gh.repos[repo].pulls[:] = [{'number': 7 + i, 'sha': h, 'labels': [], 'updated_at': '2026-12-23T10:00:00Z'}
                                   for i, h in enumerate(heads)]
        for h in heads:
            gh.repos[repo].statuses[h] = []
            self.pullhost(repo, h, 'argo-ci/all', 'pending', 'pull-host-1: claimed 10:00:00Z', 30)
            self.pullhost(repo, h, 'argo-ci/all', 'success', 'pull-host-1: all checks passed', 25)
        self.settle()
        rc, started, log = poll_workflow()
        self.assertEqual((rc, started, self.path()), (0, [], 'idle'), log)

        def timed_push(name):
            pushed = sha('owner/app', name)
            gh.repos['owner/app'].pulls[0].update(sha=pushed, updated_at=fakes.now())
            gh.replies.clear()
            gh.delay = 0.3
            t = time.monotonic()
            try:
                got, log = self.full()
            finally:
                gh.delay = 0
            took = time.monotonic() - t
            # With the direct route on, the push waits for the pull host to
            # claim it: noticed, not started.
            self.assertIn(f'ci-owner-app-{pushed[:12]} waits for the pull host', log)
            reads = [p for _, p, _ in gh.replies if '/status' in p and any(h in p for h in heads)]
            return took, reads, log

        # The reference: the finals are past ph_final_ttl, so the prefetch
        # reads them in the pool, as main did.
        self.age_pullhost_finals(repo, 6)
        ref, reads, _ = timed_push('ref')
        self.assertEqual(sorted(h for h in heads for p in reads if h in p), sorted(heads))
        # Now they are cached finals: with nothing new in their repo, a full
        # pass leaves them unread, and keeps when they were read (#56).
        held = self.pullhost_finals(repo)
        self.assertEqual(timed_push('elsewhere')[1], [])
        self.assertEqual(self.pullhost_finals(repo), held)
        # Read again because something moved in their repo.
        gh.repos[repo].pulls[0]['labels'] = ['x']
        gh.repos[repo].pulls.append({'number': 99, 'sha': sha(repo, 'other'), 'labels': [],
                                     'updated_at': '2026-12-23T10:00:00Z'})
        gh.status(repo, sha(repo, 'other'), 'argo-ci/all', 'success', 'Passed', fakes.APP_SLUG + '[bot]')
        took, reads, log = timed_push('new')
        self.assertEqual(sorted(h for h in heads for p in reads if h in p), sorted(heads), log)
        # 30 reads one at a time take 9 s at 0.3 s each; side by side about 1.
        self.assertLess(took, ref * 1.25 + 3, (took, ref, log))
        entry = json.loads(kube.configmaps['argo-ci', 'ci-poller-cache'][repo.replace('/', '.')])
        self.assertEqual(sorted(f['sha'] for f in entry['phfinal']), sorted(heads))
        self.assertEqual(len({f['read'] for f in entry['phfinal']}), 1, entry['phfinal'])

    def test_a_pull_host_final_read_with_no_prefetched_pr_list_is_cached_with_its_pr(self):
        # #34 spec review of f69c14d: with the prefetch's PR list read
        # failing, the head was cached with updated "" and never matched
        # the next poll's list. The loop's own list gives its updated_at.
        PULLHOST1.update(login=PULLHOST1_LOGIN)
        kube.configmaps[('argo-ci', 'ci-first-seen')] = {}
        repo = 'acme/platform'
        h1 = sha(repo, 'h1')
        gh.repos[repo].statuses[h1] = []
        gh.status(repo, h1, 'argo-ci/all', 'success', 'pull-host-1: all checks passed', PULLHOST1_LOGIN)
        self.settle()
        head = sha(repo, 'pulled')
        self.pullhost(repo, head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 10:00:00Z', 30)
        self.pullhost(repo, head, 'argo-ci/all', 'success', 'pull-host-1: all checks passed', 25)
        gh.repos[repo].pulls[0].update(sha=head, updated_at='2026-12-23T10:00:00Z')
        pulls = f'/repos/{repo}/pulls'
        asked = []

        def first_pulls_read_fails(method, path):
            if path == pulls:
                asked.append(path)
                # The first read is another step's; the second the prefetch's.
                if len(asked) <= 2:
                    gh.fail_code[pulls] = (502, 'Bad Gateway')
                else:
                    gh.fail_code.pop(pulls, None)
        gh.on_request = first_pulls_read_fails
        try:
            self.full()
        finally:
            gh.on_request = None
            gh.fail_code.pop(pulls, None)
        self.assertEqual([c for _, p, c in gh.replies if p == pulls][-1], 200, 'the loop read the PR list itself')
        entry = json.loads(kube.configmaps['argo-ci', 'ci-poller-cache'][repo.replace('/', '.')])
        self.assertEqual([(f['sha'], f['updated']) for f in entry.get('phfinal', [])],
                         [(head, '2026-12-23T10:00:00Z')])
        self.full()  # the PR list's first read since: new to the cache
        rc, started, log = poll_workflow()
        self.assertEqual((rc, started, self.path()), (0, [], 'idle'), log)

    def test_a_new_pr_in_a_repo_with_no_checks_is_not_offered_within_10_minutes(self):
        # #34 review of 176adf6d: a repo CI sees but has no Checks for is not
        # among the reads that make a poll full, so its new PR's Not Offered
        # event waited for something unrelated. A poll is full once the last
        # full pass is 10 minutes old.
        recording()
        self.settle()
        record.events.clear()
        new = sha(UNCHECKED, 'new')
        gh.repos[UNCHECKED].pulls.append({'number': 9, 'sha': new, 'labels': [], 'updated_at': fakes.now()})

        def events():
            return [(e['repo'], e['pr'], e['reason_code']) for e in by_type('not_offered') if e['head'] == new]
        poll()
        if self.path() == 'idle':
            self.assertEqual(events(), [])
            cm = kube.configmaps['argo-ci', 'ci-poller-cache']
            cm['_full'] = str(int(cm.get('_full', time.time())) - 11 * 60)
            self.full()
        self.assertEqual(events(), [(UNCHECKED, 9, 'repo_not_watched')])
        poll()
        self.assertEqual(self.path(), 'idle')

    def test_not_offered_events_lost_on_a_full_pass_go_out_on_the_next_poll(self):
        # The Run Record catches up from the next poll after it is back: a
        # full pass that could not send keeps no runs fingerprint, so the
        # next poll is full and sends the fork PR's Not Offered again.
        recording()
        self.settle()
        fork = sha('owner/app', 'fork')
        gh.repos['owner/app'].pulls.append({'number': 9, 'sha': fork, 'labels': [], 'updated_at': fakes.now(),
                                            'fork': 'someone/app'})

        def fork_events():
            return [(e['repo'], e['pr'], e['head'], e['reason_code']) for e in by_type('not_offered')
                    if e['head'] == fork]
        record.events.clear()
        record.answer = 0
        try:
            self.full()
        finally:
            record.answer = None
        self.assertEqual(fork_events(), [])
        self.full()
        self.assertEqual(fork_events(), [('owner/app', 9, fork, 'fork_pr')])
        # Sent: the poll after is idle again.
        poll()
        self.assertEqual(self.path(), 'idle')


def scrape_pr_status():
    """One read of ci-pr-status, with what it keeps in /tmp between reads."""
    text = (ENGINE / 'watch/ci-pr-status.sh').read_text()
    text = text[:text.index('mkdir -p "$WWW"')] + 'mkdir -p "$WWW"\nscrape\n'
    box.account('argo-ci')
    r = box.run(text, GITHUB_API=f'http://127.0.0.1:{GITHUB_PORT}', STALE_PR_DAYS='30', DIRECT_ROUTE_LOGIN='')
    assert r.returncode == 0, r.stderr
    return r


class CallsAnHour:
    """#54, #56: what the control loops use of an installation's hourly calls
    for 52 repos with 50 finished PR heads. GitHub counts every answer but a
    304. An hour is 40 polls and 20 passes of each other loop, as measured on
    the Install."""

    # The same world on v0.3.7, where every poll was a full pass.
    BEFORE = {'github-poller': 4240, 'ci-rerun': 5200, 'ci-pr-status': 3080}

    def used(self, pass_):
        gh.used.clear()
        r = pass_()
        if hasattr(r, 'returncode'):
            self.assertEqual(r.returncode, 0, r.stderr)
        return sum(gh.used.values())

    def world_of_52(self, login=fakes.APP_SLUG + '[bot]'):
        """52 repos, 25 of them with two PRs, every head passed by LOGIN."""
        many = [f'owner/quiet-{i}' for i in range(45)]
        world('app', checks=[r.replace('/', '.') + '.lint.sh' for r in many])
        kube.configmaps['argo-ci', 'ci-poller-cache'] = {}
        if login == PULLHOST1_LOGIN:
            PULLHOST1.update(login=login)
            kube.configmaps['argo-ci', 'ci-first-seen'] = {}
        shutil.rmtree(box.path('/tmp/pr-seen'), ignore_errors=True)
        for name in many:
            gh.add_repo(fakes.Repo(name, sha(name, 'pr'), sha(name, 'main')))
            gh.installations[12]['repos'].append(name)
        # Half the repos have two PRs each, the rest have nothing open.
        for i, name in enumerate(SEVEN + many):
            head = {'number': 7, 'labels': [], 'updated_at': days_ago(1)}
            gh.repos[name].pulls = [dict(head, number=n, sha=sha(name, f'pr{n}')) for n in (7, 8)] if i < 25 else []
            for x in [p['sha'] for p in gh.repos[name].pulls] + [gh.repos[name].main_sha]:
                gh.status(name, x, 'argo-ci/all', 'success', 'Passed', login)
        poll()
        poll()
        lists_read()
        return SEVEN + many

    def later(self, seconds):
        """SECONDS go by, as far as the loops can tell from what they keep."""
        cm = kube.configmaps['argo-ci', 'ci-poller-cache']
        for k, v in list(cm.items()):
            if k == '_full':
                cm[k] = str(int(v) - seconds)
            elif not k.startswith('_'):
                entry = json.loads(v)
                for kept, times in ((entry['pulls'], ('moved', 'read')), (entry.get('commit', {}), ('moved',)),
                                    *((f, ('read',)) for f in entry.get('phfinal', []))):
                    for t in times:
                        if t in kept:
                            kept[t] -= seconds
                cm[k] = json.dumps(entry, separators=(',', ':'))
        seen = box.path('/tmp/pr-seen')
        for f in seen.glob('*.at'):
            read, moved, row = f.read_text().split(' ', 2)
            f.write_text(f'{int(read) - seconds} {int(moved) - seconds} {row}')
        if (seen / 'rows').exists():
            rows = [json.loads(x) for x in (seen / 'rows').read_text().splitlines()]
            (seen / 'rows').write_text(''.join(json.dumps(dict(x, read=x['read'] - seconds)) + '\n' for x in rows))

    def busy_hour(self, login):
        """Each loop's calls in an hour with a push to another repo's PR
        before every poll: a quarter of one is run, and counted four times.
        Every push is noticed by the poll after it."""
        self.world_of_52(login)
        scrape_pr_status()
        hour = dict.fromkeys(self.BEFORE, 0)
        for i in range(10):
            self.later(90)
            repo = f'owner/quiet-{i}'
            head = sha(repo, f'pushed-{i}')
            gh.repos[repo].pulls[0].update(sha=head, updated_at=fakes.now())
            ours = login == fakes.APP_SLUG + '[bot]'
            if not ours:
                gh.status(repo, head, 'argo-ci/all', 'success', 'Passed', login)
            gh.used.clear()
            started, log = poll()
            hour['github-poller'] += 4 * sum(gh.used.values())
            self.assertEqual([x['sha'] for x in started], [head] if ours else [], log)
            self.assertIn(f'poll: {repo}, 2 open PRs', log)
            if ours:
                # Its run ends before the next poll, and is gone.
                gh.status(repo, head, 'argo-ci/all', 'success', 'Passed', login)
                kube.workflows.clear()
            if i % 2:
                hour['ci-rerun'] += 4 * self.used(lambda: run('rerun.yaml'))
                hour['ci-pr-status'] += 4 * self.used(scrape_pr_status)
        return hour


class BusyCallsTests(CallsAnHour, unittest.TestCase):
    def test_a_busy_hour_costs_what_changed(self):
        hour = self.busy_hour(fakes.APP_SLUG + '[bot]')
        print('calls an hour, the same with a push before each poll:', hour, file=sys.stderr)
        self.assertLess(hour['github-poller'], 1000, hour)


class BusyDirectRouteCallsTests(CallsAnHour, unittest.TestCase):
    def test_a_busy_hour_with_the_direct_route_costs_what_changed(self):
        # Every head was passed by the pull host, so each of the 102 is read
        # again every ph_final_ttl, and no more often for a push elsewhere.
        quiet = 12 * 102
        hour = self.busy_hour(PULLHOST1_LOGIN)
        print('calls an hour, the same with the direct route:', hour, file=sys.stderr)
        self.assertLess(hour['github-poller'] - quiet, 1000, hour)


class QuietCallsTests(CallsAnHour, unittest.TestCase):
    def test_quiet_loops_use_under_a_quarter_of_the_calls_they_did(self):
        self.world_of_52()
        cm = kube.configmaps['argo-ci', 'ci-poller-cache']
        idle = self.used(poll)
        self.assertEqual(box.path('/tmp/path').read_text().strip(), 'idle')
        rerun, verbs = self.used(lambda: run('rerun.yaml')), self.used(lambda: run('components/verbs/verbs.yaml'))
        lists_read(minutes_ago=5)
        listed = self.used(poll)
        cm['_full'] = str(int(time.time()) - 601)
        full = self.used(poll)
        # ci-pr-status: a first read, a quiet one, one with its lists 10
        # minutes old and one with its heads' Statuses 15 minutes old.
        scrape_pr_status()
        seen = box.path('/tmp/pr-seen')

        def aged(lists, heads):
            for f in seen.glob('*.at'):
                _, _, row = f.read_text().split(' ', 2)
                f.write_text(f'{int(time.time()) - lists} 0 {row}')
            rows = [json.loads(x) for x in (seen / 'rows').read_text().splitlines()]
            (seen / 'rows').write_text(''.join(json.dumps(dict(r, read=int(time.time()) - heads)) + '\n' for r in rows))
            return self.used(scrape_pr_status)
        status, status_lists, status_heads = aged(0, 0), aged(600, 0), aged(0, 900)
        hour = {'github-poller': 40 * idle + 12 * (listed - idle) + 6 * (full - idle),
                'ci-rerun': 20 * rerun,
                'ci-pr-status': 20 * status + 5 * (status_lists - status) + 4 * (status_heads - status)}
        print('calls an hour, 52 quiet repos, 50 finished heads:', hour, 'ci-verbs:', 20 * verbs, file=sys.stderr)
        for loop, n in hour.items():
            self.assertLess(n, self.BEFORE[loop] / 4, (loop, hour))


class RerunReadsTests(unittest.TestCase):
    """#34: ci-rerun reads a repo's comments once a sweep, not once per PR."""

    def setUp(self):
        world('app')
        bot = fakes.APP_SLUG + '[bot]'
        r = gh.repos['owner/app']
        r.pulls += [{'number': n, 'sha': sha('owner/app', f'pr{n}'), 'labels': [], 'updated_at': fakes.now()}
                    for n in (8, 9, 10)]
        for p in r.pulls:
            gh.status('owner/app', p['sha'], 'argo-ci/all', 'failure', 'Not passed: lint', bot)

    def comment_reads(self):
        return [p for m, p, _ in gh.replies if m == 'GET' and '/comments' in p]

    def test_one_comments_read_a_repo_finds_a_rerun_on_any_open_pr(self):
        r = gh.repos['owner/app']
        for p in r.pulls:
            p['updated_at'] = '2099-01-01T00:00:00Z'
        r.comments[9] = [{'id': 4242, 'created_at': '2099-01-01T00:00:00Z', 'body': 'flaky\n/argo-ci rerun',
                          'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        result = run('rerun.yaml')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([w['spec']['arguments']['parameters'][2]['value'] for _, w in kube.created], ['pull/9'],
                         result.stderr)
        self.assertEqual(self.comment_reads(), ['/repos/owner/app/issues/comments'], result.stderr)
        self.assertEqual([(r_, n) for r_, n, _ in gh.pr_comments], [('owner/app', 9)])

    def test_a_sweep_with_no_new_comment_reads_no_comments_and_starts_nothing(self):
        result = run('rerun.yaml')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kube.created, [])
        self.assertEqual(self.comment_reads(), [])

    def test_a_settled_commit_is_left_unread_until_its_pr_is_updated(self):
        # #54: github-poller's cache says which commits passed or failed and
        # when. A comment is seen on the next sweep all the same.
        kube.configmaps['argo-ci', 'ci-poller-cache'] = {}
        all_passed()
        r = gh.repos['owner/app']
        for p in r.pulls:
            p['updated_at'] = days_ago(1)
        poll()
        poll()
        gh.replies.clear()
        self.assertEqual(run('rerun.yaml').returncode, 0)
        self.assertEqual([p for _, p, _ in gh.replies if '/commits/' in p or re.fullmatch(r'/repos/[^/]+/[^/]+', p)], [])
        r.pulls[2]['updated_at'] = '2099-01-01T00:00:00Z'
        r.comments[9] = [{'id': 4242, 'created_at': '2099-01-01T00:00:00Z', 'body': '/argo-ci rerun',
                          'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        result = run('rerun.yaml')
        self.assertEqual([w['spec']['arguments']['parameters'][2]['value'] for _, w in kube.created], ['pull/9'],
                         result.stderr)

    def test_a_comment_written_while_the_run_was_going_is_not_settled_away(self):
        def ago(minutes):
            return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).strftime('%Y-%m-%dT%H:%M:%SZ')
        kube.configmaps['argo-ci', 'ci-poller-cache'] = {}
        all_passed()
        r = gh.repos['owner/app']
        del r.pulls[1:]
        head = r.pulls[0]['sha']
        r.statuses[head] = []
        for minutes, state in ((30, 'pending'), (12, 'failure')):
            gh.status('owner/app', head, 'argo-ci/all', state, 'Not passed: lint', fakes.APP_SLUG + '[bot]')
            r.statuses[head][-1]['created_at'] = ago(minutes)
        r.pulls[0]['updated_at'] = ago(20)
        r.comments[7] = [{'id': 4244, 'created_at': ago(20), 'body': '/argo-ci rerun',
                          'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        poll()
        self.assertIn(head, json.loads(kube.configmaps['argo-ci', 'ci-poller-cache']['owner.app'])['settled'])
        result = run('rerun.yaml')
        self.assertEqual(len(kube.created), 1, result.stderr)

    def test_an_empty_installation_is_skipped_and_the_others_are_swept(self):
        used_up(11)
        r = gh.repos['owner/app']
        r.pulls[0]['updated_at'] = '2099-01-01T00:00:00Z'
        r.comments[7] = [{'id': 4243, 'created_at': '2099-01-01T00:00:00Z', 'body': '/argo-ci rerun',
                          'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        t = time.time()
        result = run('rerun.yaml')
        self.assertLess(time.time() - t, 60, result.stderr)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(kube.created), 1, result.stderr)
        self.assertIn("skip acme's repos: its GitHub installation has no calls left", result.stderr)

    def test_a_comment_on_another_pr_or_an_issue_reruns_nothing_else(self):
        r = gh.repos['owner/app']
        for p in r.pulls:
            p['updated_at'] = '2099-01-01T00:00:00Z'
        # Comment 1 is on issue 3 (not an open PR), comment 2 asks nothing.
        r.comments[3] = [{'id': 1, 'created_at': '2099-01-01T00:00:00Z', 'body': '/argo-ci rerun',
                          'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        r.comments[8] = [{'id': 2, 'created_at': '2099-01-01T00:00:00Z', 'body': 'looks good',
                          'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        result = run('rerun.yaml')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kube.created, [], result.stderr)
        self.assertEqual(self.comment_reads(), ['/repos/owner/app/issues/comments'])

    def test_two_prs_on_one_commit_are_each_judged_by_their_own_update(self):
        # PR 7 (commented on) and PR 8 (not updated since its run) share a
        # head with a failed argo-ci/all: PR 7's comment still gets its run.
        r = gh.repos['owner/app']
        head = r.pulls[0]['sha']
        r.pulls[0]['updated_at'] = '2099-01-01T00:00:00Z'
        r.pulls[1].update(sha=head, updated_at=days_ago(1))
        r.comments[7] = [{'id': 4243, 'created_at': '2099-01-01T00:00:00Z', 'body': '/argo-ci rerun',
                          'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        result = run('rerun.yaml')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([w['spec']['arguments']['parameters'][2]['value'] for _, w in kube.created], ['pull/7'],
                         result.stderr)

    def test_past_1000_comments_what_was_read_is_kept_and_only_older_prs_read_their_own(self):
        # Newest first, ten pages: PR 7's last run is newer than the oldest
        # comment read, so the repo's read covers it; PR 9's is older, so
        # PR 9 alone reads its own comments.
        r = gh.repos['owner/app']
        when = {7: '2099-01-01T12:00:00Z', 9: '2098-01-01T00:00:00Z'}
        for p in r.pulls:
            if p['number'] in when:
                r.statuses[p['sha']][-1]['created_at'] = when[p['number']]
                p['updated_at'] = '2099-12-01T00:00:00Z'
            else:
                p['updated_at'] = days_ago(1)
        start = datetime(2099, 1, 1, tzinfo=timezone.utc)
        r.comments[3] = [{'id': 10_000 + i, 'body': 'noise', 'user': {'login': 'someone'}, 'author_association': 'NONE',
                          'created_at': (start + timedelta(minutes=i)).strftime('%Y-%m-%dT%H:%M:%SZ')}
                         for i in range(1050)]
        r.comments[7] = [{'id': 4244, 'created_at': '2099-01-02T12:00:00Z', 'body': '/argo-ci rerun',
                          'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        r.comments[9] = [{'id': 4245, 'created_at': '2098-03-01T00:00:00Z', 'body': '/argo-ci rerun',
                          'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        result = run('rerun.yaml')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(w['spec']['arguments']['parameters'][2]['value'] for _, w in kube.created),
                         ['pull/7', 'pull/9'], result.stderr)
        self.assertEqual(self.comment_reads(),
                         ['/repos/owner/app/issues/comments'] * 10 + ['/repos/owner/app/issues/9/comments'],
                         result.stderr)

    def test_one_old_pr_does_not_widen_the_read_for_all(self):
        # #56: a PR whose last run was weeks ago made every sweep page 1000
        # comments of its repo. It reads its own, all pages of them: the one
        # that asks is the last.
        r = gh.repos['owner/app']
        old, new = r.pulls[0], r.pulls[1]
        for p, ran, updated in ((old, days_ago(60), fakes.now()), (new, days_ago(0.02), fakes.now())):
            r.statuses[p['sha']][-1]['created_at'] = ran
            p['updated_at'] = updated
        for p in r.pulls[2:]:
            p['updated_at'] = days_ago(1)
        noise = {'body': 'noise', 'user': {'login': 'someone'}, 'author_association': 'NONE'}
        r.comments[3] = [dict(noise, id=10_000 + i, created_at=days_ago(50 - i / 24)) for i in range(1050)]
        ask = {'body': '/argo-ci rerun', 'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}
        r.comments[7] = [dict(noise, id=5_000 + i, created_at=days_ago(40)) for i in range(120)] \
            + [dict(ask, id=20_000, created_at=fakes.now())]
        r.comments[8] = [dict(ask, id=20_001, created_at=fakes.now())]
        result = run('rerun.yaml')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(sorted(w['spec']['arguments']['parameters'][2]['value'] for _, w in kube.created),
                         ['pull/7', 'pull/8'], result.stderr)
        self.assertEqual(self.comment_reads(),
                         ['/repos/owner/app/issues/comments'] + ['/repos/owner/app/issues/7/comments'] * 2, result.stderr)

    def test_a_failed_repo_wide_read_falls_back_to_each_prs_own(self):
        r = gh.repos['owner/app']
        for p in r.pulls:
            p['updated_at'] = '2099-01-01T00:00:00Z'
        r.comments[9] = [{'id': 4246, 'created_at': '2099-01-01T00:00:00Z', 'body': '/argo-ci rerun',
                          'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        gh.fail_code['/repos/owner/app/issues/comments'] = (502, 'Bad Gateway')
        result = run('rerun.yaml')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([w['spec']['arguments']['parameters'][2]['value'] for _, w in kube.created], ['pull/9'],
                         result.stderr)
        self.assertIn('/repos/owner/app/issues/9/comments', self.comment_reads())


class VerbsTests(unittest.TestCase):
    """#34: ci-verbs ends a repo after its one comments read when no comment
    asks for a verb, and still runs a verb when one does."""

    def setUp(self):
        world('app')
        vc = box.path('/verbs-config')
        vc.mkdir(exist_ok=True)
        (vc / 'restart-apps').write_text('')
        (vc / 'read-namespaces').write_text('argo-ci\n')
        (vc / 'helm-releases').write_text('')

    def verbs(self):
        result = run('components/verbs/verbs.yaml')
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stderr

    def test_no_verb_asked_ends_each_repo_after_its_read(self):
        gh.repos['owner/app'].comments[7] = [{'id': 5, 'created_at': fakes.now(), 'body': 'nice work',
                                              'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        log = self.verbs()
        self.assertIn('no verb asked', log)
        self.assertEqual(kube.created, [])
        # No look-up of who CI posts as (the App's /app), no permission read.
        self.assertNotIn('/app', [p for _, p, _ in gh.calls])
        self.assertEqual([p for _, p, _ in gh.calls if 'permission' in p], [])
        self.assertEqual(sorted(p for m, p, _ in gh.calls if p.endswith('/issues/comments')),
                         sorted(f'/repos/{r}/issues/comments' for r in SEVEN))

    def test_a_verb_asked_still_runs(self):
        gh.permissions['maintainer'] = 'write'
        at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 60))
        gh.repos['owner/docs'].comments[7] = [{'id': 31337, 'created_at': at, 'body': '/argo-ci get pods argo-ci',
                                               'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        log = self.verbs()
        self.assertEqual([w['metadata']['name'] for _, w in kube.created], ['verb-c31337'], log)
        self.assertEqual(kube.created[0][1]['spec']['workflowTemplateRef'], {'name': 'verb-get'})

    def answered(self, cid, minutes, by_app=True):
        """Comment CID on owner/docs#7, MINUTES old, asks a verb, and the CI
        App (or, with BY_APP false, someone else) has replied to it."""
        at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - minutes * 60))
        gh.repos['owner/docs'].comments[7] = [
            {'id': cid, 'created_at': at, 'body': '/argo-ci get pods argo-ci',
             'user': {'login': 'maintainer'}, 'author_association': 'OWNER'},
            {'id': cid + 1, 'created_at': at, 'body': f'Done.\n\n<!-- argo-ci-verb:{cid} -->',
             **({'user': {'login': fakes.APP_SLUG + '[bot]'}, 'author_association': 'NONE',
                 'performed_via_github_app': {'id': 4242, 'slug': fakes.APP_SLUG}} if by_app
                else {'user': {'login': 'mallory'}, 'author_association': 'NONE'})}]

    def test_an_answered_verb_ends_the_next_pass_after_the_read(self):
        # #34 spec review of f69c14d: a verb answered within the window kept
        # every pass on the full path for 2 hours.
        gh.permissions['maintainer'] = 'write'
        self.answered(31338, 30)
        log = self.verbs()
        self.assertEqual(kube.created, [], log)
        self.assertIn('no verb asked', log)
        self.assertNotIn('/app', [p for _, p, _ in gh.calls])
        self.assertEqual([p for _, p, _ in gh.calls if 'permission' in p], [])
        self.assertEqual(gh.pr_comments, [])

    def test_a_reply_marker_not_from_the_ci_app_does_not_stop_the_pass(self):
        # Anyone can write the marker; only the App's own reply counts. The
        # full path then finds the comment's run already there and leaves it.
        gh.permissions['maintainer'] = 'write'
        self.answered(31340, 30, by_app=False)
        log = self.verbs()
        self.assertNotIn('no verb asked', log)
        self.assertIn('/app', [p for _, p, _ in gh.calls])
        self.assertEqual([w['metadata']['name'] for _, w in kube.created], ['verb-c31340'], log)

    def test_the_window_follows_a_slow_schedule(self):
        # A verbs-schedule slower than an hour reads twice its period, so
        # no verb asked between two passes is dropped.
        gh.permissions['maintainer'] = 'write'
        at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 5 * 3600))
        gh.repos['owner/docs'].comments[7] = [{'id': 31339, 'created_at': at, 'body': '/argo-ci get pods argo-ci',
                                               'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
        log = self.verbs()
        self.assertEqual(kube.created, [], log)  # every 3 minutes: 2 hours
        for schedule in ('0 */3 * * *', '15 4 * * *', '0 0 * * 1'):
            with self.subTest(schedule=schedule):
                VERBS_SCHEDULE[0] = schedule
                try:
                    log = self.verbs()
                finally:
                    VERBS_SCHEDULE[0] = '*/3 * * * *'
                self.assertEqual([w['metadata']['name'] for _, w in kube.created], ['verb-c31339'], log)
                kube.created.clear()
                kube.workflows.clear()

    def ask(self, cid, hours):
        """Comment CID on owner/docs#7 asked a verb HOURS ago."""
        at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - hours * 3600))
        gh.repos['owner/docs'].comments[7] = [{'id': cid, 'created_at': at, 'body': '/argo-ci get pods argo-ci',
                                               'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]

    def verbs_on(self, schedule):
        VERBS_SCHEDULE[0] = schedule
        try:
            return self.verbs()
        finally:
            VERBS_SCHEDULE[0] = '*/3 * * * *'

    def test_a_six_hour_schedule_does_not_start_a_verb_twice(self):
        # #34 backup review of d89940a: the window stays under the 24-hour
        # life of the verb's Workflow, its record that it was started. Every
        # pass that can still see the ask finds that Workflow and leaves it.
        gh.permissions['maintainer'] = 'write'
        self.ask(31341, 1)
        log = self.verbs_on('0 */6 * * *')
        self.assertEqual([w['metadata']['name'] for _, w in kube.created], ['verb-c31341'], log)
        for hours in (7, 11.5):
            with self.subTest(hours=hours):
                self.ask(31341, hours)
                log = self.verbs_on('0 */6 * * *')
                self.assertEqual([w['metadata']['name'] for _, w in kube.created], ['verb-c31341'], log)
        # Past the 12-hour window the ask is never run, even with its
        # Workflow gone (as it is 24 hours after it ends).
        kube.created.clear()
        kube.workflows.clear()
        self.ask(31341, 12.5)
        log = self.verbs_on('0 */6 * * *')
        self.assertEqual(kube.created, [], log)

    def test_an_unknown_schedule_gets_the_twelve_hour_cap(self):
        gh.permissions['maintainer'] = 'write'
        for schedule in ('0 0 * * 1', '0 9 * * 1-5', '0,30 * * * *', '15 4 * * *'):
            with self.subTest(schedule=schedule):
                self.ask(31342, 11.5)
                log = self.verbs_on(schedule)
                self.assertEqual([w['metadata']['name'] for _, w in kube.created], ['verb-c31342'], log)
                kube.created.clear()
                kube.workflows.clear()
                self.ask(31342, 12.5)
                log = self.verbs_on(schedule)
                self.assertEqual(kube.created, [], log)



def emitted(template, name, values):
    """The (labels, value) of each metric NAME the template would have Argo
    emit, given what its {{...}} references hold. Reads `when` only in the
    form "'A' != ''" or "'A' == 'B'"."""
    got = []
    for m in (template.get('metrics') or {}).get('prometheus') or []:
        if m['name'] != name:
            continue
        sub = lambda t: argo_fill(t, values).replace('$(INSTALL_NAME)', 'test')
        when = re.fullmatch(r"'(.*)' (==|!=) '(.*)'", sub(m.get('when', "'' == ''")))
        assert when, f'the test reads only "\'A\' == \'B\'" or "!=" in when: {m}'
        if (when[1] == when[3]) != (when[2] == '=='):
            continue
        kind = next(k for k in ('histogram', 'counter', 'gauge') if k in m)
        got.append(({x['key']: sub(x['value']) for x in m.get('labels') or []}, float(sub(m[kind]['value']))))
    return got


def poller_start(name='start'):
    """github-poller's start template (or the one named) and the poll step
    that calls it."""
    spec = yaml.safe_load((ENGINE / 'github-poller.yaml').read_text())['spec']['workflowSpec']
    step = next(x for g in spec['templates'][0]['steps'] for x in g if x['name'] == name)
    return next(t for t in spec['templates'] if t['name'] == step['template']), step


def step_inputs(step, item):
    return {'inputs.parameters.' + p['name']: re.sub(r'\{\{item\.([\w-]+)\}\}', lambda m: str(item[m[1]]), p['value'])
            for p in step['arguments']['parameters']}


def start(item):
    """What Argo's start step would do with one of find's items: the Workflow
    it creates, and the Time to Notice the poll emits for it (noticed's)."""
    template, step = poller_start()
    inputs = step_inputs(step, item)
    # Argo's own expression, the Priority Tier's pod class (run_tier_spec).
    manifest = re.sub(r"\{\{=asInt\(inputs\.parameters\.priority\) >= \$\(TIER_URGENT\) \? 'argo-ci-urgent' : ''\}\}",
                      lambda m: 'argo-ci-urgent' if int(inputs['inputs.parameters.priority']) >= int(fill('$(TIER_URGENT)', 'argo-ci'))
                      else '', template['resource']['manifest'])
    # Argo's own expression, the subset label of a run of only some Checks (#1249).
    manifest = manifest.replace("{{=inputs.parameters.only != '' ? '1' : ''}}",
                                '1' if inputs.get('inputs.parameters.only') else '')
    manifest = argo_fill(manifest, inputs)
    assert '{{' not in manifest, manifest
    noticed, nstep = poller_start('noticed')
    return yaml.safe_load(fill(manifest, 'argo-ci')), emitted(noticed, 'ci_time_to_notice_seconds', step_inputs(nstep, item))


class PushTimeTests(unittest.TestCase):
    """Time to Notice (#823): find gives each commit it records for the first
    time the push time and the seconds since; the run's start step labels
    the run with the push time and emits Time to Notice."""

    def poll_at(self):
        before = int(datetime.now(timezone.utc).timestamp())
        started, log = poll()
        return before, int(datetime.now(timezone.utc).timestamp()), started, log

    def item(self, started, repo, ref):
        return next(s for s in started if s['repo'] == repo and s['ref'] == ref)

    def test_the_oldest_push_event_of_the_head_is_its_push_time(self):
        world('app')
        app = gh.repos['owner/app']
        t = int(datetime.now(timezone.utc).timestamp())
        # The feed is newest first: a later push of the same head (a
        # force-push back to it) and another commit's push don't count.
        app.events = [push_event(sha('owner/app', 'pr'), t - 100),
                       push_event(sha('owner/app', 'other'), t - 900),
                       {'type': 'CreateEvent', 'created_at': iso(t - 950), 'payload': {}},
                       push_event(sha('owner/app', 'pr'), t - 300)]
        _, after, started, log = self.poll_at()
        s = self.item(started, 'owner/app', 'pull/7')
        self.assertEqual(s['pushed'], str(t - 300), log)
        self.assertTrue(300 <= int(s['notice']) <= after - (t - 300), s)
        run, notice = start(s)
        self.assertEqual(run['metadata']['labels']['argo-ci/pushed-at'], str(t - 300))
        self.assertEqual(notice, [({'repo': 'owner/app', 'install': 'test', 'path': 'poller'}, float(s['notice']))])

    def test_with_no_push_event_the_head_commits_time_is_its_push_time(self):
        world('app')
        app = gh.repos['owner/app']
        app.commit_age = {sha('owner/app', 'pr'): 1200, sha('owner/app', 'main'): 600}
        # The commits are dated before the poll, not when it asks: a second
        # that ticks over in between is not part of the notice.
        before = int(datetime.now(timezone.utc).timestamp())
        for commit in app.commit_age:
            app.committed(commit)
        _, after, started, log = self.poll_at()
        for ref, age in [('pull/7', 1200), ('main', 600)]:
            with self.subTest(ref=ref):
                s = self.item(started, 'owner/app', ref)
                self.assertTrue(before - age <= int(s['pushed']) <= after - age, (s, log))
                self.assertTrue(0 <= int(s['notice']) - age <= after - before, s)
                run, notice = start(s)
                self.assertEqual(run['metadata']['labels']['argo-ci/pushed-at'], s['pushed'])
                self.assertEqual(len(notice), 1)

    def test_a_push_more_than_a_day_old_has_no_notice_and_no_push_time(self):
        # #894: an old head recorded for the first time (a newly watched
        # repo) is not a slow notice: neither histogram counts it.
        world('app')
        app = gh.repos['owner/app']
        t = int(datetime.now(timezone.utc).timestamp())
        app.events = [push_event(sha('owner/app', 'pr'), t - 2 * 86400)]
        _, _, started, log = self.poll_at()
        s = self.item(started, 'owner/app', 'pull/7')
        self.assertEqual((s['notice'], s['pushed']), ('', ''), log)
        self.assertIn('too old to count for Time to Notice', log)
        run, notice = start(s)
        self.assertEqual(run['metadata']['labels']['argo-ci/pushed-at'], '')
        self.assertEqual(notice, [])

    def test_a_commit_recorded_before_has_no_notice_and_no_push_time(self):
        # Its start failed after it was marked Queued: it is started again,
        # but it was noticed then, not now, and is counted once.
        world('app')
        app = gh.repos['owner/app']
        app.events = [push_event(sha('owner/app', 'pr'), int(datetime.now(timezone.utc).timestamp()) - 60)]
        # Its "Queued" carries the run's link: one with none is the start
        # bound's, a commit held and not started yet (#1116).
        head = sha('owner/app', 'pr')
        gh.status('owner/app', head, 'argo-ci/all', 'pending', 'Queued', fakes.APP_SLUG + '[bot]',
                  f'{ARGO_UI}/workflows/argo-ci/{run_name("owner/app", head)}')
        _, _, started, log = self.poll_at()
        s = self.item(started, 'owner/app', 'pull/7')
        self.assertEqual((s['notice'], s['pushed']), ('', ''), log)
        run, notice = start(s)
        self.assertEqual(run['metadata']['labels']['argo-ci/pushed-at'], '')
        self.assertEqual(notice, [])
        # Every other commit is new: each carries both, as strings.
        for other in started:
            if other is not s:
                self.assertRegex(other['notice'], r'^\d+$', other)
                self.assertRegex(other['pushed'], r'^\d+$', other)


sys.path.insert(0, str(REPO / 'tests'))
from test_ci_record_events import GITHUB as REPORT_GITHUB, run_github  # noqa: E402


class ReportTests(unittest.TestCase):
    """ci-report's own /tmp, new for each test."""

    def setUp(self):
        self.box = podbox.Box('report-test', [])
        self.addCleanup(self.box.close)


class FeedbackFromPushTests(ReportTests):
    """Time to Feedback from the push (#823): the run's exit handler (ci-report
    github, finish) measures it as it sets argo-ci/all, from the push time
    the poller labelled the run with."""

    def finish(self, labels, **inputs):
        """Runs finish for a run whose one Check passed; returns the
        argo-ci/all posts and the Time to Feedback from push emitted."""
        outputs = {o['name']: o['valueFrom'] for o in REPORT_GITHUB['outputs']['parameters']}
        self.assertIn('feedback-from-push', outputs)
        out = self.box.path(outputs['feedback-from-push']['path'])
        out.unlink(missing_ok=True)
        passed = [{'context': 'argo-ci/lint', 'state': 'success', 'description': 'Passed', 'id': 1,
                   'target_url': 'https://argo.example/workflows/argo-ci/ci-run-1?uid=uid-1', 'creator': {'login': 'ci[bot]'}}]
        r, lines, _ = run_github('', 'finish', send='0', point=self.box.point, statuses=passed, run='Succeeded', labels=labels,
                                 checks='[{"name": "lint"}]', **inputs)
        self.assertEqual(r.returncode, 0, r.stderr)
        value = out.read_text().strip() if out.exists() else outputs['feedback-from-push']['default']
        out.unlink(missing_ok=True)
        flags = {}
        for name in ('feedback-vm', 'feedback-superseded'):
            f = self.box.path(outputs[name]['path'])
            flags['outputs.parameters.' + name] = f.read_text().strip() if f.exists() else outputs[name]['default']
            f.unlink(missing_ok=True)
        got = emitted(REPORT_GITHUB, 'ci_time_to_feedback_from_push_seconds',
                      {'outputs.parameters.feedback-from-push': value, 'workflow.parameters.repo': 'octo-org/octo-repo',
                       'inputs.parameters.action': 'finish', **flags})
        return [x for x in lines if '|argo-ci/all|' in x], got

    def test_setting_argo_ci_all_measures_it_from_the_push(self):
        pushed = int(datetime.now(timezone.utc).timestamp()) - 500
        alls, got = self.finish(json.dumps({'argo-ci/head': 'k', 'argo-ci/pushed-at': str(pushed)}))
        self.assertEqual(len(alls), 1)
        [(labels, value)] = got
        # The labels pull-host-1's Agent uses too (engine/docs/logs.md); the VM Run,
        # route and Superseded cases are in tests/test_ci_report_measures.py.
        self.assertEqual(labels, {'repo': 'octo-org/octo-repo', 'install': 'test', 'vm': 'false',
                                  'route': 'cluster', 'superseded': 'false'})
        self.assertTrue(500 <= value <= 560, value)

    def test_a_run_with_no_push_time_measures_nothing(self):
        # The poller labels only the run of a commit's first record; a
        # re-run, a takeover or a hand run has none, so each commit counts once.
        for labels in ['{"argo-ci/pushed-at": ""}', '{"argo-ci/head": "k"}', '{}']:
            with self.subTest(labels=labels):
                alls, got = self.finish(labels)
                self.assertEqual((len(alls), got), (1, []))

    def test_a_run_that_leaves_argo_ci_all_to_its_vm_run_measures_nothing(self):
        alls, got = self.finish('{"argo-ci/pushed-at": "%d"}' % (int(datetime.now(timezone.utc).timestamp()) - 500),
                                handoff='ci-run-1-vm')
        self.assertEqual((alls, got), ([], []))


class SummaryStatusLagTests(ReportTests):
    """Summary Status lag (CI speed 3, #836): ci-report's finish measures how
    long after the newest Check Status it sets argo-ci/all, once per commit
    (only in the run that carries the push time)."""

    def finish(self, labels, statuses, **inputs):
        outputs = {o['name']: o['valueFrom'] for o in REPORT_GITHUB['outputs']['parameters']}
        self.assertIn('summary-lag', outputs)
        out = self.box.path(outputs['summary-lag']['path'])
        out.unlink(missing_ok=True)
        r, lines, _ = run_github('', 'finish', send='0', point=self.box.point, statuses=statuses, run='Succeeded', labels=labels,
                                 checks='[{"name": "lint"}, {"name": "test"}]', **inputs)
        self.assertEqual(r.returncode, 0, r.stderr)
        value = out.read_text().strip() if out.exists() else outputs['summary-lag']['default']
        out.unlink(missing_ok=True)
        got = emitted(REPORT_GITHUB, 'ci_summary_status_lag_seconds',
                      {'outputs.parameters.summary-lag': value, 'workflow.parameters.repo': 'octo-org/octo-repo',
                       'inputs.parameters.action': 'finish'})
        return [x for x in lines if '|argo-ci/all|' in x], got

    @staticmethod
    def status(context, ago, sid, state='success'):
        at = datetime.fromtimestamp(int(datetime.now(timezone.utc).timestamp()) - ago, timezone.utc)
        return {'context': context, 'state': state, 'description': 'Passed', 'id': sid,
                'target_url': 'https://argo.example/workflows/argo-ci/ci-run-1?uid=uid-1',
                'creator': {'login': 'ci[bot]'}, 'created_at': at.strftime('%Y-%m-%dT%H:%M:%SZ'),
                'updated_at': at.strftime('%Y-%m-%dT%H:%M:%SZ')}

    def pushed(self):
        return json.dumps({'argo-ci/pushed-at': str(int(datetime.now(timezone.utc).timestamp()) - 900)})

    def test_it_counts_from_the_newest_check_status(self):
        # lint posted 300 s ago, test 40 s ago: the lag is from test's.
        alls, got = self.finish(self.pushed(), [self.status('argo-ci/lint', 300, 1), self.status('argo-ci/test', 40, 2)])
        self.assertEqual(len(alls), 1)
        [(labels, value)] = got
        self.assertEqual(labels, {'repo': 'octo-org/octo-repo', 'install': 'test'})
        self.assertTrue(40 <= value <= 100, value)

    def test_a_run_with_no_push_time_measures_nothing(self):
        alls, got = self.finish('{}', [self.status('argo-ci/lint', 30, 1)])
        self.assertEqual((len(alls), got), (1, []))

    def test_statuses_with_no_time_measure_nothing(self):
        bare = self.status('argo-ci/lint', 30, 1)
        del bare['created_at'], bare['updated_at']
        alls, got = self.finish(self.pushed(), [bare])
        self.assertEqual((len(alls), got), (1, []))

    def test_a_run_that_leaves_argo_ci_all_to_its_vm_run_measures_nothing(self):
        alls, got = self.finish(self.pushed(), [self.status('argo-ci/lint', 30, 1)], handoff='ci-run-1-vm')
        self.assertEqual((alls, got), ([], []))


class RerunTests(unittest.TestCase):
    def test_rerun_fails_after_its_loop_when_a_repo_with_checks_is_not_seen(self):
        world('app', checks=['someone.else.lint.sh'])
        self.broke('acme/platform')
        result = run('rerun.yaml')
        self.assertNotEqual(result.returncode, 0, result.stderr)
        self.assertIn("not watched: someone/else has Checks but CI can't see it", result.stderr)
        self.assertEqual([w['metadata']['name'] for _, w in kube.created],
                         [run_name('acme/platform', sha('acme/platform', 'pr'))], result.stderr)

    def broke(self, repo):
        gh.status(repo, sha(repo, 'pr'), 'argo-ci/all', 'error', 'CI broke at clone', fakes.APP_SLUG + '[bot]')

    def rerun(self, namespace):
        result = run('rerun.yaml', namespace)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stderr

    def ask(self, repo, comment_id=555):
        r = gh.repos[repo]
        r.pulls[0]['updated_at'] = '2099-01-01T00:00:00Z'
        gh.status(repo, sha(repo, 'pr'), 'argo-ci/all', 'failure', 'Not passed: lint', fakes.APP_SLUG + '[bot]')
        r.comments[7] = [{'id': comment_id, 'created_at': '2099-01-01T00:00:00Z', 'body': '/argo-ci rerun',
                          'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]

    def test_a_rerun_someone_asked_for_is_answered_with_a_pr_comment(self):
        world('app')
        self.ask('acme/platform')
        log = self.rerun('argo-ci')
        self.assertEqual(len(kube.created), 1, log)
        self.assertEqual(len(gh.pr_comments), 1, log)
        repo, pr, body = gh.pr_comments[0]
        self.assertEqual((repo, pr), ('acme/platform', 7))
        self.assertTrue(body.startswith('<!-- argo-ci-rerun:555 -->'), body)
        self.assertIn('re-run started', body)

    def test_a_comment_that_cannot_be_posted_does_not_fail_the_poll(self):
        world('app')
        self.ask('acme/platform')
        gh.refuse_comments = True
        log = self.rerun('argo-ci')
        self.assertEqual(len(kube.created), 1, log)
        self.assertIn('Pull requests: write', log)

    def test_an_automatic_rerun_waits_while_its_repo_is_at_the_start_bound(self):
        # #1069: CI broke on a commit, but its repo made run-starts-per-hour
        # runs in the last hour: nothing is posted or started this sweep, so
        # a later one re-runs it. A re-run someone asked for is not held.
        world('app')
        repo = 'acme/platform'
        start_bound(2, repo, made=['old-1', 'old-2'])
        self.broke(repo)
        log = self.rerun('argo-ci')
        self.assertEqual(kube.created, [], log)
        self.assertIn('run-starts-per-hour', log)
        self.assertEqual([x for r, x, b in gh.posted if b['description'].startswith('Re-run')], [], log)
        # The hour passes (the runs are older): the next sweep re-runs it.
        start_bound(2, repo, made=['old-1', 'old-2'], minutes_ago=90)
        log = self.rerun('argo-ci')
        self.assertEqual([w['metadata']['name'] for _, w in kube.created], [run_name(repo, sha(repo, 'pr'))], log)

    def test_a_rerun_carries_its_old_runs_start_and_counts_it(self):
        world('app')
        repo = 'acme/platform'
        name = run_name(repo, sha(repo, 'pr'))
        start_bound(3)
        at = int(time.time()) - 600
        kube.workflows['argo-ci', name] = {'metadata': {
            'name': name, 'resourceVersion': '1', 'uid': 'uid-old',
            'creationTimestamp': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(at)),
            'annotations': {'argo-ci/earlier-starts': f'{at - 300} {at - 7200}'},
            'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'workflows.argoproj.io/phase': 'Error',
                       'workflows.argoproj.io/completed': 'true'}}}
        self.broke(repo)
        log = self.rerun('argo-ci')
        self.assertEqual([w['metadata']['name'] for _, w in kube.created], [name], log)
        # The old run's start and the one it carried, not the one 2 hours old.
        got = kube.created[0][1]['metadata']['annotations']['argo-ci/earlier-starts']
        self.assertEqual(sorted(int(x) for x in got.split()), [at - 300, at], log)

    def test_an_automatic_rerun_counts_the_starts_its_run_carries(self):
        world('app')
        repo = 'acme/platform'
        start_bound(2, repo, made=['other'])
        w = kube.workflows['argo-ci', run_name(repo, sha(repo, 'other'))]
        w['metadata']['annotations'] = {'argo-ci/earlier-starts': str(int(time.time()) - 900)}
        self.broke(repo)
        log = self.rerun('argo-ci')
        self.assertEqual(kube.created, [], log)

    def test_a_rerun_asked_in_a_comment_is_not_held_by_the_start_bound(self):
        world('app')
        repo = 'acme/platform'
        start_bound(2, repo, made=['old-1', 'old-2'])
        self.ask(repo)
        log = self.rerun('argo-ci')
        self.assertEqual(len(kube.created), 1, log)

    def test_an_automatic_rerun_posts_no_comment(self):
        world('app')
        self.broke('acme/platform')
        self.rerun('argo-ci')
        self.assertEqual(gh.pr_comments, [])

    def test_rerun_starts_in_the_installs_own_namespace(self):
        for namespace in ['argo-ci', 'ci-elsewhere']:
            with self.subTest(namespace=namespace):
                world('app')
                self.broke('acme/platform')
                log = self.rerun(namespace)
                self.assertEqual(kube.refused, [], log)
                self.assertEqual([(ns, w['metadata']['name']) for ns, w in kube.created],
                                 [(namespace, run_name('acme/platform', sha('acme/platform', 'pr')))], log)
                self.assertIn(('acme/platform', sha('acme/platform', 'pr'), 'pending',
                               'Re-run (automatic) once. CI broke at clone'),
                              [(r, x, b['state'], b['description']) for r, x, b in gh.posted])

    def test_rerun_skips_an_empty_repo_and_still_reaches_the_rest(self):
        # 6 Nov 2026: GitHub answers 409 "Git Repository is empty" for the
        # head of a repo with no commit. It has nothing to re-run: skip it
        # (one look, no retry) and carry on with the other repos.
        world('app')
        gh.repos['owner/app'].empty = True
        self.broke('acme/platform')
        log = self.rerun('argo-ci')
        self.assertIn('skip owner/app: no commits yet', log)
        self.assertEqual([w['spec']['arguments']['parameters'][0]['value'] for _, w in kube.created],
                         ['acme/platform'], log)
        heads = [c for c in gh.calls if c[1].lower() == '/repos/owner/app/commits/main']
        self.assertEqual(len(heads), 1)

    def test_rerun_watches_the_same_repos_as_the_poller(self):
        world('app')
        for r in ['owner/app', UNCHECKED]:
            self.broke(r)
        log = self.rerun('argo-ci')
        self.assertEqual([w['spec']['arguments']['parameters'][0]['value'] for _, w in kube.created],
                         ['owner/app'], log)
        self.assertEqual(touched(UNCHECKED), [])

        world('token', checks=['owner.no-checks.lint.sh'])
        gh.status(UNCHECKED, sha(UNCHECKED, 'pr'), 'argo-ci/all', 'error', 'CI broke at clone', fakes.STOPGAP_LOGIN)
        log = self.rerun('argo-ci')
        self.assertEqual([w['spec']['arguments']['parameters'][0]['value'] for _, w in kube.created],
                         [UNCHECKED], log)


    # 29 Nov 2026: /argo-ci rerun on owner/agent-config PR 27 (a repo on
    # the direct route) at 11:11 and 11:16 was never picked up: the pull host
    # did not answer it and the cluster never looked, as its statuses were
    # not CI's own. Now the cluster takes a comment over once the host has
    # left it alone for 5 minutes and the commit's run has ended.
    def direct(self, repo, minutes_ago=10, final=True, claim_age=30):
        PULLHOST1.update(login=PULLHOST1_LOGIN, repos=repo)
        r = gh.repos[repo]
        head = sha(repo, 'pr')
        ago = lambda m: time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - m * 60))
        gh.status(repo, head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 10:00:00Z', PULLHOST1_LOGIN)
        r.statuses[head][-1]['created_at'] = ago(claim_age)
        if final:
            gh.status(repo, head, 'argo-ci/all', 'failure', 'pull-host-1: 1 of 1 checks failed', PULLHOST1_LOGIN)
            r.statuses[head][-1]['created_at'] = ago(claim_age - 5)
        r.pulls[0]['updated_at'] = ago(0)
        r.comments[7] = [{'id': 777, 'created_at': ago(minutes_ago), 'body': '/argo-ci rerun',
                          'user': {'login': 'member'}, 'author_association': 'MEMBER'}]
        return head

    def test_a_rerun_the_direct_route_left_unanswered_is_taken_over_after_5_minutes(self):
        world('app')
        repo = 'owner/app'
        head = self.direct(repo)
        log = self.rerun('argo-ci')
        self.assertEqual([w['metadata']['name'] for _, w in kube.created], [run_name(repo, head)], log)
        self.assertEqual(kube.created[0][1]['metadata']['labels'].get('argo-ci/takeover'), '1', log)
        claims = [b['description'] for r, x, b in gh.posted if b['context'] == 'argo-ci/all']
        self.assertEqual(len(claims), 1, log)
        self.assertTrue(claims[0].startswith(f'cluster: took over from {PULLHOST1_LOGIN} '), claims)
        self.assertTrue(claims[0].endswith(', rerun comment 777'), claims)
        self.assertEqual([(r, n) for r, n, b in gh.pr_comments], [(repo, 7)], log)
        self.assertTrue(gh.pr_comments[0][2].startswith('<!-- argo-ci-rerun:777 -->'), gh.pr_comments)

    def test_the_direct_route_gets_5_minutes_to_answer_a_rerun_itself(self):
        world('app')
        self.direct('owner/app', minutes_ago=2)
        log = self.rerun('argo-ci')
        self.assertEqual(kube.created, [], log)
        self.assertEqual(gh.posted, [], log)

    def test_a_rerun_the_direct_route_answered_is_left_to_it(self):
        world('app')
        repo = 'owner/app'
        head = self.direct(repo)
        gh.status(repo, head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 11:16:30Z, rerun 777', PULLHOST1_LOGIN)
        log = self.rerun('argo-ci')
        self.assertEqual(kube.created, [], log)

    def test_a_direct_route_run_still_going_is_not_taken_over_by_a_comment(self):
        world('app')
        self.direct('owner/app', final=False, claim_age=20)
        log = self.rerun('argo-ci')
        self.assertEqual(kube.created, [], log)

    def test_a_comment_on_a_cluster_repo_is_not_held_back_5_minutes(self):
        world('app')
        PULLHOST1.update(login=PULLHOST1_LOGIN, repos='owner/app')
        self.ask('acme/platform')
        log = self.rerun('argo-ci')
        self.assertEqual(len(kube.created), 1, log)

    # 29 Nov 2026: ci-janitor cleared a hung run and nothing ran the commit
    # again. A run it cleared as hung is re-run once, on its own.
    def hung(self, repo, annotations):
        name = run_name(repo, sha(repo, 'pr'))
        kube.workflows['argo-ci', name] = {'metadata': {
            'name': name, 'resourceVersion': '1', 'uid': 'uid-hung', 'annotations': annotations,
            'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'workflows.argoproj.io/phase': 'Failed',
                       'workflows.argoproj.io/completed': 'true'}}}
        gh.status(repo, sha(repo, 'pr'), 'argo-ci/all', 'error',
                  'Did not finish. Stopped: hung: its VM check made no progress for 20 minutes', fakes.APP_SLUG + '[bot]')
        return name

    def test_a_run_cleared_as_hung_is_rerun_once_on_its_own(self):
        world('app')
        repo = 'acme/platform'
        name = self.hung(repo, {'argo-ci/vm-stalled': '1', 'argo-ci/janitor-stopped': '1',
                                'argo-ci/cause': 'hung: its VM check made no progress for 20 minutes'})
        log = self.rerun('argo-ci')
        self.assertEqual([w['metadata']['name'] for _, w in kube.created], [name], log)
        self.assertIn('Re-run (automatic) once: CI cleared a hung run',
                      [b['description'] for r, x, b in gh.posted], log)
        # Hung again: the commit has had its one automatic re-run.
        kube.created.clear()
        self.hung(repo, {'argo-ci/vm-stalled': '1'})
        log = self.rerun('argo-ci')
        self.assertEqual(kube.created, [], log)

    def test_a_rerun_whose_old_run_goes_slowly_still_gets_its_status_and_run(self):
        # The old run's delete ends after the sweep's last GitHub call: its
        # mark is gone, so a Status not posted now is a re-run lost.
        world('app')
        name = self.hung('acme/platform', {'argo-ci/vm-stalled': '1'})
        at, real = time.time(), cron

        class Slow(list):
            def append(self, x):
                time.sleep(max(0, at + 14 - time.time()))
                super().append(x)

        def short(*args):
            text, env, mounts = real(*args)
            self.assertIn('GH_DEADLINE=$((poll_start + 240))', text)
            return text.replace('GH_DEADLINE=$((poll_start + 240))', 'GH_DEADLINE=$((poll_start + 11))'), env, mounts
        kube.deleted = Slow()
        with mock.patch(f'{__name__}.cron', short):
            log = self.rerun('argo-ci')
        self.assertEqual([w['metadata']['name'] for _, w in kube.created], [name], log)

    def test_a_run_stopped_for_a_pod_that_cannot_start_is_not_rerun(self):
        world('app')
        self.hung('acme/platform', {'argo-ci/janitor-stopped': '1',
                                         'argo-ci/cause': 'pod could not start: ErrImagePull'})
        log = self.rerun('argo-ci')
        self.assertEqual(kube.created, [], log)

    def test_a_rerun_on_a_pull_only_repo_is_never_taken_over_and_the_pr_is_told_once(self):
        world('app')
        repo = 'owner/app'
        head = self.direct(repo)
        PULLHOST1.update(pull_only='Owner/App')
        log = self.rerun('argo-ci')
        self.assertEqual(kube.created, [], log)
        self.assertEqual(gh.posted, [], log)
        self.assertIn(f'not taking over comment 777 on {repo} pull/7: {repo} is pull-only', log)
        self.assertEqual([(r, n) for r, n, b in gh.pr_comments], [(repo, 7)], log)
        body = gh.pr_comments[0][2]
        self.assertTrue(body.startswith('<!-- argo-ci-rerun:777 -->'), body)
        self.assertIn(f'did not re-run {head[:7]} on the cluster', body)
        self.assertIn(f'waits for {PULLHOST1_LOGIN}', body)
        # The next sweep finds its answer: no second comment, still no run.
        gh.repos[repo].comments[7].append({'id': 778, 'created_at': gh.repos[repo].comments[7][0]['created_at'],
                                           'body': body, 'user': {'login': 'argo-ci[bot]'},
                                           'author_association': 'NONE'})
        log = self.rerun('argo-ci')
        self.assertEqual(kube.created, [], log)
        self.assertEqual(len(gh.pr_comments), 1, log)

    def test_a_rerun_on_a_routed_repo_not_pull_only_is_still_taken_over(self):
        world('app')
        repo = 'owner/app'
        head = self.direct(repo)
        PULLHOST1.update(pull_only='acme/platform')
        log = self.rerun('argo-ci')
        self.assertEqual([w['metadata']['name'] for _, w in kube.created], [run_name(repo, head)], log)

    # #46, 24 Dec 2026: the cluster took a PR's head over at 14:17,
    # ci-janitor stopped its vm run for an Urgent run at 14:50, and nothing
    # ran it again: every re-run on its own was left to the pull host, which
    # the takeover fences off the commit.
    MADE_WAY = ('Stopped before it finished (newer commit, or cleared as hung)', {'argo-ci/preempted': '1'})
    BROKE = ('CI broke at clone: pod deleted', {})
    HUNG = ('Did not finish. Stopped: hung: its VM check made no progress for 20 minutes',
            {'argo-ci/vm-stalled': '1', 'argo-ci/janitor-stopped': '1'})
    TOOK = 'cluster: took over from pull-host-1 14:17:10Z'

    def ended(self, repo, head, why, login=fakes.APP_SLUG + '[bot]', minutes_ago=5):
        """The commit's run and its vm run have finished, the vm run with
        WHY's annotations, and LOGIN closed argo-ci/all as WHY's error."""
        desc, annotations = why
        name = run_name(repo, head)
        for n, a in [(name, {}), (name + '-vm', annotations)]:
            kube.workflows['argo-ci', n] = {'metadata': {
                'name': n, 'resourceVersion': '1', 'uid': 'uid-' + n, 'annotations': a,
                'creationTimestamp': days_ago(1),
                'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'workflows.argoproj.io/completed': 'true'}}}
        self.post(repo, head, 'error', desc, login, minutes_ago)

    def post(self, repo, head, state, desc, login, minutes_ago):
        gh.status(repo, head, 'argo-ci/all', state, desc, login)
        gh.repos[repo].statuses[head][-1]['created_at'] = time.strftime(
            '%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - minutes_ago * 60))

    def taken(self, why, repo='owner/app', ref='pr'):
        """A direct-route commit the cluster took over 76 minutes ago, whose
        run then ended as WHY says. No comment on its PR."""
        PULLHOST1.update(login=PULLHOST1_LOGIN, repos=repo)
        head = sha(repo, ref)
        gh.repos[repo].pulls[0]['updated_at'] = days_ago(1)
        self.post(repo, head, 'pending', 'pull-host-1: claimed 13:40:00Z', PULLHOST1_LOGIN, 110)
        self.post(repo, head, 'pending', self.TOOK, fakes.APP_SLUG + '[bot]', 76)
        self.ended(repo, head, why)
        return head

    def reran(self):
        """(run names made, argo-ci/all descriptions posted) by one sweep."""
        kube.created.clear()
        gh.posted.clear()
        self.log = self.rerun('argo-ci')
        return ([w['metadata']['name'] for _, w in kube.created],
                [b['description'] for r, x, b in gh.posted if b['context'] == 'argo-ci/all'])

    def test_a_taken_over_run_that_made_way_is_rerun_once_per_stop(self):
        world('app')
        repo = 'owner/app'
        head = self.taken(self.MADE_WAY)
        name = run_name(repo, head)
        self.assertEqual(self.reran(), ([name], ['Re-run: it made way for a priority run']), self.log)
        self.assertIn(('argo-ci', name + '-vm'), kube.deleted)
        self.assertEqual(gh.pr_comments, [], 'nobody asked')
        # The re-run is going: the next sweep leaves it.
        self.assertEqual(self.reran(), ([], []), self.log)
        # Stopped for an Urgent run again: once more.
        self.ended(repo, head, self.MADE_WAY, minutes_ago=0)
        self.assertEqual(self.reran()[0], [name], self.log)

    def test_a_taken_over_run_that_broke_or_hung_is_rerun_once_per_commit(self):
        for why, said in [(self.BROKE, 'Re-run (automatic) once. CI broke at clone: pod deleted'),
                          (self.HUNG, 'Re-run (automatic) once: CI cleared a hung run')]:
            with self.subTest(said=said):
                world('app')
                repo = 'owner/app'
                head = self.taken(why)
                self.assertEqual(self.reran(), ([run_name(repo, head)], [said]), self.log)
                for again in (self.BROKE, self.HUNG):
                    self.ended(repo, head, again, minutes_ago=0)
                    self.assertEqual(self.reran(), ([], []), self.log)

    def test_a_taken_over_commit_stays_the_clusters_through_its_rerun(self):
        # The re-run's own Status is no claim: the takeover before it still
        # fences the pull host off, a claim it posts now included, and the
        # run's label keeps github-poller reading the head for late posts.
        for why in (self.MADE_WAY, self.BROKE, self.HUNG):
            with self.subTest(why=why[0]):
                world('app')
                repo = 'owner/app'
                head = self.taken(why)
                self.assertEqual(self.reran()[0], [run_name(repo, head)], self.log)
                self.assertEqual(kube.created[0][1]['metadata']['labels'].get('argo-ci/takeover'), '1')
                self.post(repo, head, 'pending', 'pull-host-1: claimed 15:33:00Z', PULLHOST1_LOGIN, 0)
                box.path('/tmp/st.json').write_text(json.dumps(gh.repos[repo].statuses[head]))
                owner = box.run('. /ci-scripts/github.sh; route_owner </tmp/st.json')
                self.assertEqual(owner.stdout.strip(), 'cluster', owner.stderr)

    def test_a_taken_over_rerun_whose_sweep_died_before_making_its_run_is_resumed(self):
        # Review of #47: the runs are deleted and "Re-run ..." is posted, and
        # the sweep dies before it makes the run. github-poller does not read
        # a head it cached as final, so the next sweep starts it.
        repo = 'owner/app'
        for pull_only in ('', repo):
            for said in ('Re-run: it made way for a priority run', 'Re-run (automatic) once: CI cleared a hung run'):
                with self.subTest(said=said, pull_only=pull_only):
                    world('app')
                    head = self.taken(self.MADE_WAY)
                    PULLHOST1.update(pull_only=pull_only)
                    kube.workflows.clear()
                    self.post(repo, head, 'pending', said, fakes.APP_SLUG + '[bot]', 2)
                    want = ([], []) if pull_only else ([run_name(repo, head)], [said])
                    self.assertEqual(self.reran(), want, self.log)
                    if not pull_only:
                        self.assertEqual(kube.created[0][1]['metadata']['labels'].get('argo-ci/takeover'), '1')
                        self.assertEqual(self.reran(), ([], []), self.log)   # it is going now

    def test_a_taken_over_branch_head_is_rerun_too(self):
        world('app')
        repo = 'owner/app'
        head = self.taken(self.MADE_WAY, ref='main')
        self.assertEqual(self.reran()[0], [run_name(repo, head)], self.log)

    def test_a_commit_the_cluster_took_over_on_a_pull_only_repo_is_not_rerun(self):
        for why in (self.MADE_WAY, self.BROKE, self.HUNG):
            with self.subTest(why=why[0]):
                world('app')
                self.taken(why)
                PULLHOST1.update(pull_only='Owner/App')
                self.assertEqual(self.reran(), ([], []), self.log)

    def test_a_commit_the_pull_host_ran_is_the_pull_hosts_to_retry(self):
        repo = 'owner/app'
        for case in ('its own error', "the cluster's run of only some Checks", 'a late error over a takeover'):
            for why in (self.MADE_WAY, self.BROKE, self.HUNG):
                with self.subTest(case=case, why=why[0]):
                    world('app')
                    if case.startswith('a late'):
                        head = self.taken(why)
                        self.post(repo, head, 'error', why[0], PULLHOST1_LOGIN, 1)
                    else:
                        PULLHOST1.update(login=PULLHOST1_LOGIN, repos=repo)
                        head = sha(repo, 'pr')
                        gh.repos[repo].pulls[0]['updated_at'] = days_ago(1)
                        self.post(repo, head, 'pending', 'pull-host-1: claimed 13:40:00Z', PULLHOST1_LOGIN, 110)
                        self.ended(repo, head, why, PULLHOST1_LOGIN if case == 'its own error' else fakes.APP_SLUG + '[bot]')
                    self.assertEqual(self.reran(), ([], []), self.log)

    def test_a_taken_over_commits_rerun_keeps_to_the_start_bound(self):
        repo = 'owner/app'
        for why in (self.MADE_WAY, self.BROKE, self.HUNG):
            with self.subTest(why=why[0]):
                world('app')
                head = self.taken(why)
                start_bound(2, repo, made=['old-1', 'old-2'])
                self.assertEqual(self.reran(), ([], []), self.log)
                self.assertIn('run-starts-per-hour', self.log)
                # A PR with ci-priority is not held.
                gh.repos[repo].pulls[0]['labels'] = ['ci-priority']
                self.assertEqual(self.reran()[0], [run_name(repo, head)], self.log)

    def test_a_comment_on_a_taken_over_commit_gets_the_rerun_and_its_answer(self):
        # In its 5 minutes' wait it holds the re-run on its own, which would
        # otherwise swallow it unanswered; then it is answered as before.
        world('app')
        repo = 'owner/app'
        head = self.taken(self.MADE_WAY)
        r = gh.repos[repo]
        r.pulls[0]['updated_at'] = fakes.now()
        r.comments[7] = [{'id': 777, 'body': '/argo-ci rerun', 'user': {'login': 'member'},
                          'author_association': 'MEMBER', 'created_at': fakes.now()}]
        self.assertEqual(self.reran(), ([], []), self.log)
        for s in r.statuses[head]:
            s['created_at'] = days_ago(1)
        r.comments[7][0]['created_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 600))
        made, said = self.reran()
        self.assertEqual(made, [run_name(repo, head)], self.log)
        self.assertTrue(said[0].endswith(', rerun comment 777'), said)
        self.assertEqual(len(gh.pr_comments), 1, self.log)


def vm_start(run, uid='uid-new', namespace='argo-ci'):
    """repo-ci's create-vm-run step, the one pod that clears a finished vm
    run an earlier run of the commit left, reads the run's priority and
    creates its vm run (#969, #1060), as Argo runs it for the run named: its
    real script, its env with the workflow tags filled in. Returns the
    finished process."""
    doc = yaml.safe_load((ENGINE / 'repo-ci.yaml').read_text())
    template = next(t for t in doc['spec']['templates'] if t['name'] == 'create-vm-run')
    tags = {'{{workflow.name}}': run, '{{workflow.uid}}': uid}
    env = {e['name']: tags.get(e['value']) or fill(e['value'], namespace) for e in template['script']['env']}
    source = template['script']['source'].replace('$(VM_REOFFER_CAP)', '3').replace('$(VM_BUSY_WAIT)', '3600')
    for tag, value in tags.items():
        source = source.replace(tag, value)
    box.account(namespace)
    return box.run(fill(source, namespace), timeout=120, **env)


class VmStartTests(unittest.TestCase):
    """#1060: a re-run of a commit whose earlier vm run is still there.
    create-vm-run names the vm run after the run, so a leftover one made
    every later run of the commit fail with AlreadyExists. The step now
    clears a finished one before its create (one pod since #969) and never
    touches a live one."""
    RUN = run_name('owner/app', sha('owner/app', 'pr'))

    def setUp(self):
        kube.reset()

    def run_wf(self, priority=1, namespace='argo-ci'):
        kube.workflows[(namespace, self.RUN)] = {
            'metadata': {'name': self.RUN, 'namespace': namespace, 'uid': 'uid-new', 'resourceVersion': '7'},
            'spec': {'priority': priority}}

    def vm_run(self, completed=True, parent=None, parent_uid='uid-old', preempted=True, namespace='argo-ci'):
        """The vm run an earlier run of the commit left: stopped by
        ci-janitor for an Urgent run unless told otherwise."""
        labels = {'argo-ci/parent': self.RUN if parent is None else parent}
        if completed:
            labels['workflows.argoproj.io/completed'] = 'true'
        meta = {'name': self.RUN + '-vm', 'namespace': namespace, 'uid': 'uid-old-vm', 'resourceVersion': '41',
                'labels': labels}
        if preempted:
            meta['annotations'] = {'argo-ci/preempted': '1', 'argo-ci/janitor-stopped': '1'}
        kube.workflows[(namespace, self.RUN + '-vm')] = {
            'metadata': meta, 'spec': {'shutdown': 'Stop', 'arguments': {'parameters': [
                {'name': 'parent', 'value': f'{ARGO_UI}/workflows/{namespace}/{self.RUN}?uid={parent_uid}'}]}}}

    def made(self):
        """The vm runs the step created: (namespace, name, priority)."""
        return [(ns, w['metadata']['name'], w['spec']['priority']) for ns, w in kube.created]

    def test_a_rerun_after_preemption_gets_its_vm_run(self):
        # app#878, 29 Nov 2026: the vm run of 147e605 was stopped at 05:10Z
        # for an Urgent run and kept; the re-run at 06:25Z failed in
        # create-vm-run with AlreadyExists.
        self.run_wf(priority=2)
        self.vm_run()
        result = vm_start(self.RUN)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kube.deleted, [('argo-ci', self.RUN + '-vm')], result.stderr)
        self.assertIn('deleted the earlier', result.stdout)
        self.assertEqual(self.made(), [('argo-ci', self.RUN + '-vm', 2)], result.stderr)
        self.assertEqual(kube.refused, [])
        self.assertIn(('argo-ci', self.RUN), kube.workflows, 'the run itself is never deleted')
        made = kube.workflows[('argo-ci', self.RUN + '-vm')]
        self.assertIn({'name': 'pending-posted', 'value': '1'}, made['spec']['arguments']['parameters'])

    def test_an_urgent_run_takes_no_share_of_the_sandbox_lane(self):
        # Backup review on #53: an Urgent check behind its repo's own Normal
        # ones in the share's queue never reached the lane's queue, where its
        # priority puts it first.
        shares = {}
        for priority in (1, 10):
            kube.reset()
            self.run_wf(priority=priority)
            result = vm_start(self.RUN)
            self.assertEqual(result.returncode, 0, result.stderr)
            made = kube.workflows[('argo-ci', self.RUN + '-vm')]
            params = {p['name']: p['value'] for p in made['spec']['arguments']['parameters']}
            shares[priority] = params['sandbox-share']
            self.assertNotEqual(params['share'], '', 'the route share is left alone')
        self.assertEqual(shares[10], '')
        self.assertNotEqual(shares[1], '')

    def test_a_vm_run_that_finished_on_its_own_is_cleared_too(self):
        self.run_wf()
        self.vm_run(preempted=False)
        result = vm_start(self.RUN)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kube.deleted, [('argo-ci', self.RUN + '-vm')], result.stderr)
        self.assertEqual(self.made(), [('argo-ci', self.RUN + '-vm', 1)], result.stderr)

    def test_a_vm_run_still_going_is_never_deleted(self):
        # And the step then fails, as the create did before #1060.
        self.run_wf(priority=10)
        self.vm_run(completed=False)
        result = vm_start(self.RUN)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(kube.deleted, [], result.stderr)
        self.assertIn('left alone', result.stdout)
        self.assertIn("isn't this run's", result.stderr)
        self.assertEqual(self.made(), [])

    def test_this_runs_own_vm_run_is_never_deleted(self):
        # The step run twice for one run (a retried pod): the vm run the
        # first try made belongs to this run, finished or not, and the
        # retry goes on with it.
        self.run_wf()
        self.vm_run(parent_uid='uid-new')
        result = vm_start(self.RUN, uid='uid-new')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kube.deleted, [], result.stderr)
        self.assertIn('an earlier try made it', result.stdout)

    def test_a_workflow_of_that_name_made_for_another_run_is_left(self):
        self.run_wf()
        self.vm_run(parent='ci-someone-else-000000000000')
        result = vm_start(self.RUN)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(kube.deleted, [], result.stderr)

    def test_a_vm_run_that_changed_since_it_was_read_is_left(self):
        # The delete carries the uid and resourceVersion the step read. The
        # fake moves the resourceVersion on between the read and the delete.
        self.run_wf()
        self.vm_run()
        vm = kube.workflows[('argo-ci', self.RUN + '-vm')]

        class Moving(dict):
            def get(self, key, default=None):
                return 'moved' if key == 'resourceVersion' else dict.get(self, key, default)
        vm['metadata'] = Moving(vm['metadata'])
        result = vm_start(self.RUN)
        self.assertEqual(kube.deleted, [], result.stderr)
        self.assertIn("couldn't delete", result.stdout)
        self.assertNotEqual(result.returncode, 0, 'the create then fails, as before #1060')

    def test_with_no_earlier_vm_run_it_is_made(self):
        self.run_wf(priority=9)
        result = vm_start(self.RUN)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, '')
        self.assertEqual(kube.deleted, [])
        self.assertEqual(self.made(), [('argo-ci', self.RUN + '-vm', 9)])

    def test_the_step_works_in_the_installs_own_namespace(self):
        self.run_wf(namespace='ci-elsewhere')
        self.vm_run(namespace='ci-elsewhere')
        self.vm_run(completed=False)
        result = vm_start(self.RUN, namespace='ci-elsewhere')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(kube.deleted, [('ci-elsewhere', self.RUN + '-vm')], result.stderr)
        self.assertEqual(self.made(), [('ci-elsewhere', self.RUN + '-vm', 1)], result.stderr)

    def test_the_api_server_holds_the_delete_to_finished_vm_runs(self):
        # RBAC lets ci-vm-start delete any Workflow in the namespace; the
        # admission rule beside its Role is what keeps that to finished vm
        # runs, so both must ship together, and the rule must fail closed.
        docs = [d for d in yaml.safe_load_all((ENGINE / 'rbac.yaml').read_text().replace('$(CI_NAMESPACE)', 'argo-ci')) if d]
        role = next(d for d in docs if d['kind'] == 'Role' and d['metadata']['name'] == 'ci-vm-start')
        self.assertEqual(role['rules'], [{'apiGroups': ['argoproj.io'], 'resources': ['workflows'],
                                          'verbs': ['create', 'get', 'delete']}])
        policy = next(d for d in docs if d['kind'] == 'ValidatingAdmissionPolicy')
        self.assertEqual(policy['spec']['failurePolicy'], 'Fail')
        self.assertEqual(policy['spec']['matchConstraints']['resourceRules'],
                         [{'apiGroups': ['argoproj.io'], 'apiVersions': ['*'], 'operations': ['DELETE'],
                           'resources': ['workflows']}])
        self.assertEqual([c['expression'] for c in policy['spec']['matchConditions']],
                         ["request.userInfo.username == 'system:serviceaccount:argo-ci:ci-vm-start'"])
        rules = ' '.join(v['expression'] for v in policy['spec']['validations'])
        self.assertIn("oldObject.metadata.name.endsWith('-vm')", rules)
        self.assertIn("oldObject.metadata.labels['workflows.argoproj.io/completed'] == 'true'", rules)
        binding = next(d for d in docs if d['kind'] == 'ValidatingAdmissionPolicyBinding')
        self.assertEqual((binding['spec']['policyName'], binding['spec']['validationActions']),
                         (policy['metadata']['name'], ['Deny']))


if __name__ == '__main__':
    unittest.main(verbosity=2)
