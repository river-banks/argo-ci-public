"""Argo CI's healer (engine/heal/heal.sh), run for real
against a fake Kubernetes API, a fake Prometheus, a fake ci-pr-status
(dispatch.json) and a fake GitHub (one HTTP server each, on 127.0.0.1), with
the clock (NOW) moved by the test.

Each test is one of the faults that stopped CI on 29 Nov 2026, put in place
on purpose, and proves the healer finds it and fixes it with no person:

  poller syntax error (argo-ci #35)   PollerTests: every poll fails, so the
                                      healer starts polls, then gives up and
                                      hands it to the agents (ci-heal-state)
  unpicked /argo-ci rerun (agent-config PR 27), and any PR head with no
  CI status                           DispatchTests: re-dispatched with
                                      backoff, every try said on the PR
  worker dropout (wk-1/02)     NodeTests: CI's pods moved off the
                                      NotReady node; gives up after 70 min
  unresponsive control pods (#1076)   PodTests: restarted, 3 an hour at most
  no PR head 15 min without a status  InvariantTests
  a direct-route run that failed and  FinishedTests: the PR is told once,
  told no one                         with the log and what main says

The hung VM slot (janitor rule 1c: tests/test_ci_watch_vm_quiet.py,
tests/argo_ci_poller/test_janitor.py), the pre-empted vm leftover (#1078:
tests/test_ci_terminal_rerun.py) and the direct-route rerun takeover
(tests/argo_ci_poller/test_poller.py RerunTests) are proved where that code is.

Run: python3 -B tests/argo_ci_heal/test_heal.py  (needs sh, curl, jq, PyYAML)
"""
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import github_sh_fake  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
HEAL = ROOT / 'engine/heal/heal.sh'
NS = 'argo-ci'
T0 = 1_800_000_000
# The image's sh is busybox ash: HEAL_TEST_SHELL="busybox sh" runs it there.
SHELL = shlex.split(os.environ.get('HEAL_TEST_SHELL', 'sh'))


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class World:
    """What the three fakes answer, and what was done to them."""

    def __init__(self):
        self.lock = threading.Lock()
        self.configmaps = {'ci-heal-state': {}, 'ci-dispatch': {}, 'ci-poller-cache': {'o.app': '{}', 'o.other': '{}'}}
        self.workflows = {}
        self.cron = {'spec': {'workflowSpec': {'entrypoint': 'poll', 'serviceAccountName': 'ci-poller'}}}
        self.pods = {}
        self.prom = {}           # query substring -> result vector
        self.heads = []          # ci-pr-status's dispatch.json heads
        self.heads_age = 0       # how old that dispatch.json is
        self.pulls = {}          # (repo, n) -> pull
        self.comments = []       # (repo, n, body), posted by the healer (the CI App)
        self.others = []         # (repo, n, login, body), anyone else's
        self.token_fails = False
        self.token_perms = []    # the permissions each token was asked for
        self.deleted = []        # (kind, name, body)
        self.created = []
        self.fail_state = False
        self.statuses = {}       # (repo, sha) -> [Status], as GitHub lists them
        self.commits = {}        # (repo, branch) -> [sha], newest first
        self.issue_comments = {}  # (repo, id) -> comment on an ordinary issue
        self.fails = {}          # path substring -> HTTP code to answer with
        self.asked = []          # (method, path, token) of every GitHub call
        self.log_mint = 0        # HTTP code for the log's token: 422, no Issues permission
        self.stall = {}          # path substring -> seconds a GET waits
        self.on_get = None       # called with each GET's path, before it is answered

    def poller_run(self, name, created, phase, done=True):
        self.workflows[name] = {'metadata': {
            'name': name, 'uid': 'uid-' + name, 'creationTimestamp': iso(created),
            'labels': {'workflows.argoproj.io/cron-workflow': 'github-poller',
                       'workflows.argoproj.io/completed': 'true' if done else 'false'}},
            'status': {'phase': phase}}

    def pod(self, name, app, ready, since, node='wk-1'):
        self.pods[name] = {'metadata': {'name': name, 'uid': 'uid-' + name,
                                        'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'app.kubernetes.io/name': app},
                                        'ownerReferences': [{'kind': 'ReplicaSet', 'name': app + '-5d8f'}]},
                           'spec': {'nodeName': node},
                           'status': {'conditions': [{'type': 'Ready', 'status': 'True' if ready else 'False',
                                                      'lastTransitionTime': iso(since)}]}}

    def state(self):
        return json.loads(self.configmaps['ci-heal-state'].get('state.json') or '{}')

    def dispatch(self):
        return json.loads(self.configmaps['ci-dispatch'].get('dispatch.json') or '{}')


def handler(world, kind):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def go(self, method):
            url = urlsplit(self.path)
            n = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(n)) if n else None
            with world.lock:
                code, out = getattr(self, kind)(method, url.path, parse_qs(url.query), body)
            if kind == 'github':
                time.sleep(sum(s for part, s in world.stall.items() if part in url.path))
            self.reply(code, out)

        def kube(self, method, path, q, body):
            if self.headers.get('Authorization') != 'Bearer sa-token':
                return 401, {}
            m = re.fullmatch(r'/api/v1/namespaces/argo-ci/configmaps/([^/]+)', path)
            if m:
                if m[1] not in world.configmaps or (m[1] == 'ci-heal-state' and world.fail_state):
                    return 404, {'message': 'not found'}
                data = world.configmaps[m[1]]
                if method == 'PATCH':
                    for k, v in body['data'].items():
                        data.pop(k, None) if v is None else data.__setitem__(k, v)
                return 200, {'data': dict(data)}
            if path == '/apis/argoproj.io/v1alpha1/namespaces/argo-ci/cronworkflows/github-poller':
                return 200, world.cron
            m = re.fullmatch(r'/apis/argoproj.io/v1alpha1/namespaces/argo-ci/workflows(?:/([^/]+))?', path)
            if m and m[1] is None and method == 'GET':
                sel = q.get('labelSelector', [''])[0]
                k, _, v = sel.partition('=')
                return 200, {'items': [w for w in world.workflows.values() if not sel or w['metadata']['labels'].get(k) == v]}
            if m and m[1] is None and method == 'POST':
                name = body['metadata']['generateName'] + str(len(world.created))
                body['metadata'].update(name=name, uid='uid-' + name, creationTimestamp=iso(world.now))
                body['metadata']['labels']['workflows.argoproj.io/completed'] = 'false'
                world.workflows[name] = body
                world.created.append(body)
                return 201, body
            m2 = re.fullmatch(r'/api/v1/namespaces/argo-ci/pods(?:/([^/]+))?', path)
            target = (world.workflows, m[1]) if m else (world.pods, m2[1]) if m2 else (None, None)
            store, name = target
            if store is None:
                return 404, {}
            if name is None:
                return 200, {'items': list(store.values())}
            if name not in store:
                return 404, {'message': 'not found'}
            if method == 'DELETE':
                if (body or {}).get('preconditions', {}).get('uid') not in (None, store[name]['metadata']['uid']):
                    return 409, {}
                world.deleted.append(('workflow' if m else 'pod', name, body))
                del store[name]
                return 200, {}
            return 200, store[name]

        def prom(self, method, path, q, body):
            query = q['query'][0]
            for key, result in world.prom.items():
                if key in query:
                    return 200, {'status': 'success', 'data': {'resultType': 'vector', 'result': result}}
            return 200, {'status': 'success', 'data': {'resultType': 'vector', 'result': []}}

        def status(self, method, path, q, body):
            if path != '/dispatch.json':
                return 404, {}
            return 200, {'updated': world.now - world.heads_age, 'heads': world.heads}

        def github(self, method, path, q, body):
            world.asked.append((method, path, (self.headers.get('Authorization') or '').split(' ')[-1]))
            if method == 'GET' and world.on_get:
                world.on_get(path)
            for part, code in world.fails.items():
                if part in path:
                    return code, {'message': 'no'}
            page, per = int(q.get('page', ['1'])[0]), int(q.get('per_page', ['30'])[0])
            m = re.fullmatch(r'/repos/(.+)/commits/([0-9a-f]{40})/statuses', path)
            if m:
                return 200, world.statuses.get((m[1], m[2]), [])[(page - 1) * per:page * per]
            m = re.fullmatch(r'/repos/(.+)/commits', path)
            if m:
                return 200, [{'sha': s} for s in world.commits.get((m[1], q['sha'][0]), [])[:per]]
            m = re.fullmatch(r'/repos/(.+)/issues/comments/(\d+)', path)
            if m:
                c = world.issue_comments.get((m[1], int(m[2])))
                return (200, c) if c else (404, {'message': 'Not Found'})
            m = re.fullmatch(r'/repos/(.+)/pulls/(\d+)', path)
            if m and (m[1], int(m[2])) in world.pulls:
                return 200, world.pulls[(m[1], int(m[2]))]
            m = re.fullmatch(r'/repos/(.+)/issues/(\d+)/comments', path)
            if m and method == 'POST':
                world.comments.append((m[1], int(m[2]), body['body']))
                return 201, {}
            if m and method == 'GET':
                key = (m[1], int(m[2]))
                found = ([{'user': {'login': who}, 'body': b} for r, n, who, b in world.others if (r, n) == key]
                         + [{'user': {'login': 'ci-bot'}, 'body': b} for r, n, b in world.comments if (r, n) == key])
                return 200, found[(page - 1) * per:page * per]
            m = re.fullmatch(r'/token/(.+)', path)
            if m:
                if world.token_fails:
                    return 500, {}
                world.token_perms.append(json.loads(body) if isinstance(body, str) else body)
                if 'issues' in world.token_perms[-1]:
                    return (world.log_mint, {}) if world.log_mint else (200, {'token': 'fixture-log'})
                return 200, {'token': 'fixture'}
            return 404, {'message': 'Not Found'}

    for verb in ('GET', 'POST', 'PATCH', 'DELETE'):
        setattr(H, 'do_' + verb, lambda self, v=verb: self.go(v))
    return H


class HealTest(unittest.TestCase):
    def setUp(self):
        self.w = World()
        self.w.now = T0
        self.dir = Path(tempfile.mkdtemp())
        self.servers = {}
        for kind in ('kube', 'prom', 'status', 'github'):
            s = ThreadingHTTPServer(('127.0.0.1', 0), handler(self.w, kind))
            threading.Thread(target=s.serve_forever, daemon=True).start()
            self.servers[kind] = s
        sa = self.dir / 'sa'
        sa.mkdir()
        (sa / 'token').write_text('sa-token')
        (sa / 'ca.crt').write_text('')
        (sa / 'namespace').write_text(NS)
        gh = 'http://127.0.0.1:%d' % self.servers['github'].server_port
        # The real github.sh sets a global API (GitHub's URL) when sourced:
        # the fake does too, so a healer that read Kubernetes from $API
        # after sourcing it fails here as it would in the cluster.
        # gh_api fails as the real one does: the HTTP code on stderr. The
        # real ci_statuses pages through the fake GitHub's Statuses.
        lib = 'API=${GITHUB_API:-https://api.github.com}\n' + github_sh_fake.library(
            '_o=$(mktemp); _c=$(curl -sS -X "$1" -H "Authorization: Bearer $TOKEN" ${3:+-d "$3"} -o "$_o" -w "%%{http_code}" "%s$2");'
            ' case "$_c" in 2??) cat "$_o"; rm -f "$_o" ;; *) rm -f "$_o"; echo "GitHub $1 $2: HTTP $_c" >&2; return 22 ;; esac' % gh,
            real=('run_tier_spec', 'raise_runs', 'ci_statuses'))
        # token_for REPO PERMS: a token narrowed to PERMS (the fake GitHub
        # records what was asked, or refuses while token_fails is set).
        lib += ('token_for() { _t=$(curl -fsS -X POST -d "${2:-null}" "%s/token/$1" 2>/dev/null) || { echo "token: HTTP $(curl -s -o /dev/null -w "%%{http_code}" -X POST -d "$2" "%s/token/$1")" >&2; return 1; }; printf "%%s" "$_t" | jq -r .token; }\n' % (gh, gh))
        (self.dir / 'github.sh').write_text(lib)
        # A healthy poller unless the test says otherwise.
        self.w.poller_run('github-poller-1', T0 - 60, 'Succeeded')

    def tearDown(self):
        for s in self.servers.values():
            s.shutdown()
            s.server_close()

    def heal(self, at, **env):
        self.w.now = at
        # A poll the healer started has ended by its next pass.
        for w in self.w.workflows.values():
            labels = w['metadata'].get('labels', {})
            if labels.get('argo-ci/heal') == '1':
                labels['workflows.argoproj.io/completed'] = 'true'
        e = {**os.environ, 'API': 'http://127.0.0.1:%d' % self.servers['kube'].server_port,
             'SA': str(self.dir / 'sa'), 'NS': NS, 'GH_LIB': str(self.dir / 'github.sh'),
             'PROMETHEUS_URL': 'http://127.0.0.1:%d' % self.servers['prom'].server_port,
             'DISPATCH_URL': 'http://127.0.0.1:%d/dispatch.json' % self.servers['status'].server_port,
             'WWW': str(self.dir / 'www'), 'NOW': str(at), **env}
        r = subprocess.run([*SHELL, str(HEAL)], env=e, capture_output=True, text=True, timeout=60)
        self.log = r.stderr
        return r

    def metrics(self):
        return (self.dir / 'www/heal.prom').read_text()


SHA = 'abcdef1234567890abcdef1234567890abcdef12'


def unchecked(repo, pr, secs, sha=SHA):
    """One dispatch.json head, as watch/ci-pr-status.sh writes it."""
    return [{'repo': repo, 'pr': pr, 'sha': sha, 'draft': False, 'polled': True, 'state': 'none',
             'checked': False, 'first_seen': T0 - secs, 'unchecked_seconds': secs}]


class DispatchTests(HealTest):
    """A PR head with no argo-ci/ Status (the /argo-ci rerun on agent-config
    PR 27 that nothing picked up for 3 hours) is re-dispatched by itself."""

    def setUp(self):
        super().setUp()
        self.w.pulls[('o/app', 7)] = {'state': 'open', 'head': {'sha': SHA}}
        self.w.heads = unchecked('o/app', 7, 360)

    def test_redispatches_and_says_so_on_the_pr(self):
        name = 'ci-o-app-' + SHA[:12]
        self.w.workflows[name] = {'metadata': {'name': name, 'uid': 'u1', 'labels': {'workflows.argoproj.io/completed': 'true'}}}
        r = self.heal(T0)
        self.assertEqual(r.returncode, 0, self.log)
        self.assertIn(('workflow', name, {'preconditions': {'uid': 'u1'}}), self.w.deleted)
        self.assertNotIn('o.app', self.w.configmaps['ci-poller-cache'])
        self.assertIn('o.other', self.w.configmaps['ci-poller-cache'])
        self.assertEqual(len(self.w.comments), 1)
        repo, pr, body = self.w.comments[0]
        self.assertEqual((repo, pr), ('o/app', 7))
        self.assertIn('Argo CI self-heal: no CI status on abcdef1 after 6 min; re-dispatched (attempt 1 of 4', body)
        d = self.w.dispatch()['heads']
        self.assertEqual([(h['repo'], h['pr'], h['sha'], h['attempts']) for h in d], [('o/app', 7, SHA, 1)])
        self.assertIn('argo_ci_heal_actions_total{kind="dispatch"} 1', self.metrics())

    def test_the_token_holds_only_what_the_healer_uses(self):
        self.heal(T0)
        # pull_requests: write, because GitHub refuses a comment on a pull
        # request with issues: write alone.
        self.assertEqual(self.w.token_perms, [{'metadata': 'read', 'pull_requests': 'write', 'contents': 'read', 'statuses': 'read'}])

    def test_no_token_still_lists_the_head_for_the_watchdog(self):
        # The job watchdog reads ci-dispatch to see "CI never reported"; it
        # needs the head most when the healer can't act (Claude review of #1109).
        self.w.token_fails = True
        self.heal(T0)
        self.assertIn('no GitHub token for o/app', self.log)
        self.assertEqual(self.w.comments, [])
        d = self.w.dispatch()['heads']
        self.assertEqual([(h['repo'], h['pr'], h['sha'], h['unchecked_seconds'], h['attempts']) for h in d],
                         [('o/app', 7, SHA, 360, 0)])

    def test_a_lost_state_write_repeats_no_try(self):
        # The try's comment is on the PR, but ci-heal-state never got it (a
        # failed PATCH, a pass killed by HEAL_LIMIT): the next pass counts the
        # comment as the try and waits out its backoff (Claude review of #1109).
        self.heal(T0)
        self.assertEqual(len(self.w.comments), 1)
        self.w.configmaps['ci-heal-state'] = {}
        self.heal(T0 + 60)
        self.assertEqual(len(self.w.comments), 1, self.log)
        self.assertEqual([d for d in self.w.deleted if d[0] == 'workflow'], [])
        self.assertIn('attempt 1 is already on o/app#7', self.log)
        self.assertEqual(self.w.state()['faults']['dispatch:o/app#7@abcdef1']['attempts'], 1)
        self.heal(T0 + 360)
        self.assertEqual(len(self.w.comments), 2)
        self.assertIn('attempt 2 of 4', self.w.comments[-1][2])

    def test_someone_elses_marker_is_not_a_try(self):
        self.w.others.append(('o/app', 7, 'mallory', '<!-- argo-ci-heal:abcdef1:4 -->\nfake'))
        self.heal(T0)
        self.assertEqual(len(self.w.comments), 1, self.log)
        self.assertIn('attempt 1 of 4', self.w.comments[0][2])

    def test_a_poll_already_running_waits_and_is_not_a_try(self):
        # A running poll writes its whole cache back when it ends, so a key
        # dropped now comes back. Claude review of #1109.
        self.w.poller_run('github-poller-now', T0 - 10, '', done=False)
        self.heal(T0)
        self.assertIn('o.app', self.w.configmaps['ci-poller-cache'], self.log)
        self.assertEqual(self.w.comments, [], self.log)
        self.assertIn('waits for the next pass: a github-poller run is running', self.log)
        d = self.w.dispatch()['heads']
        self.assertEqual([(h['repo'], h['pr'], h['attempts']) for h in d], [('o/app', 7, 0)], self.log)
        # The poll ends: the next pass makes the first try.
        for w in self.w.workflows.values():
            w['metadata']['labels']['workflows.argoproj.io/completed'] = 'true'
        self.heal(T0 + 60)
        self.assertNotIn('o.app', self.w.configmaps['ci-poller-cache'], self.log)
        self.assertEqual(len(self.w.comments), 1, self.log)
        self.assertIn('attempt 1 of 4', self.w.comments[0][2])

    def test_a_running_run_is_left_alone(self):
        name = 'ci-o-app-' + SHA[:12]
        self.w.workflows[name] = {'metadata': {'name': name, 'uid': 'u1', 'labels': {'workflows.argoproj.io/completed': 'false'}}}
        self.heal(T0)
        self.assertEqual([d for d in self.w.deleted if d[0] == 'workflow'], [])
        self.assertIn('still going', self.w.comments[0][2])

    def test_backoff_every_try_recorded_then_handed_on(self):
        tries = []
        for minute in range(0, 120):
            self.heal(T0 + minute * 60)
            tries.append(len(self.w.comments))
        # Tries at 0, then 5, 10 and 20 minutes after the one before.
        self.assertEqual([m for m in range(120) if tries[m] != (tries[m - 1] if m else 0)], [0, 5, 15, 35])
        self.assertEqual(len(self.w.comments), 4)
        self.assertIn('attempt 4 of 4', self.w.comments[-1][2])
        f = self.w.state()['faults']['dispatch:o/app#7@abcdef1']
        self.assertTrue(f['escalated'])
        self.assertIn('dispatch:o/app#7@abcdef1', self.w.configmaps['ci-heal-state']['escalated.tsv'])
        self.assertIn('argo_ci_heal_escalated{kind="dispatch",fault="dispatch:o/app#7@abcdef1"} 1', self.metrics())
        self.assertTrue(self.w.dispatch()['heads'][0]['escalated'])

    def test_a_status_landing_heals_it(self):
        self.heal(T0)
        self.w.heads = []
        self.heal(T0 + 60)
        self.assertEqual(self.w.state()['faults'], {})
        self.assertEqual(self.w.dispatch()['heads'], [])
        self.assertIn('healed: dispatch:o/app#7@abcdef1', self.log)

    def test_a_failed_read_keeps_the_tries_and_backoff(self):
        # A PR read that fails is not a heal: the fault keeps its tries, and
        # the next try waits out its backoff (Codex review of #1109).
        self.heal(T0)
        pull = self.w.pulls.pop(('o/app', 7))
        self.heal(T0 + 300)
        self.assertIn("can't read o/app#7", self.log)
        self.assertNotIn('healed:', self.log)
        self.assertEqual(len(self.w.comments), 1)
        self.assertEqual(self.w.state()['faults']['dispatch:o/app#7@abcdef1']['attempts'], 1)
        self.w.pulls[('o/app', 7)] = pull
        self.heal(T0 + 360)
        self.assertEqual(len(self.w.comments), 2)
        self.assertIn('attempt 2 of 4', self.w.comments[-1][2])

    def test_a_failed_status_read_keeps_the_fault(self):
        self.heal(T0)
        self.w.heads_age = 3600
        self.heal(T0 + 60)
        self.assertIn("can't read the PR heads", self.log)
        self.assertNotIn('healed:', self.log)
        self.assertEqual(self.w.state()['faults']['dispatch:o/app#7@abcdef1']['attempts'], 1)

    def test_a_failed_status_read_keeps_the_watchdogs_view(self):
        # A fresh empty ci-dispatch would tell the job watchdog nothing is
        # stuck exactly when ci-pr-status can't be read (Claude review of #1109).
        self.heal(T0)
        before = self.w.dispatch()
        self.assertEqual([(h['repo'], h['pr']) for h in before['heads']], [('o/app', 7)])
        for broken in ('stale', 'down'):
            with self.subTest(broken):
                if broken == 'stale':
                    self.w.heads_age = 3600
                    r = self.heal(T0 + 60)
                else:
                    self.w.heads_age = 0
                    r = self.heal(T0 + 120, DISPATCH_URL='http://127.0.0.1:9/dispatch.json')
                self.assertNotEqual(r.returncode, 0, self.log)
                self.assertIn('ci-dispatch kept as it was', self.log)
                self.assertEqual(self.w.dispatch(), before)
        self.w.heads_age = 0
        self.heal(T0 + 180)
        self.assertEqual(self.w.dispatch()['updated'], T0 + 180)

    def test_backoff_spends_no_github_reads(self):
        # Only a due head is read from GitHub, so many unchecked heads can't
        # spend the App's rate limit (Codex security review of #1109).
        self.heal(T0)
        pull = self.w.pulls.pop(('o/app', 7))
        self.heal(T0 + 60)
        self.assertNotIn("can't read o/app#7", self.log)
        self.w.pulls[('o/app', 7)] = pull

    def test_a_prometheus_series_alone_dispatches_nothing(self):
        # Anyone who can remote-write to Prometheus could forge this series;
        # the healer only believes ci-pr-status (Codex security review of #1109).
        self.w.heads = []
        self.w.pulls[('o/victim', 1)] = {'state': 'open', 'head': {'sha': SHA}}
        self.w.prom['argo_ci_pr_head_unchecked_seconds'] = [
            {'metric': {'repo': 'o/victim', 'pr': '1'}, 'value': [T0, '9999']}]
        self.heal(T0)
        self.assertEqual((self.w.comments, self.w.deleted), ([], []))
        self.assertEqual(self.w.state()['faults'], {})

    def test_odd_heads_are_ignored(self):
        self.w.heads = (unchecked('o/app', 7, 360, sha='not-a-sha') + unchecked('o/../x', 7, 360)
                        + [dict(unchecked('o/app', 7, 360)[0], pr='7')])
        self.heal(T0)
        self.assertEqual(self.w.comments, [])
        self.assertEqual(self.w.state()['faults'], {})

    def test_a_closed_or_moved_pr_is_left_alone(self):
        self.w.pulls[('o/app', 7)]['head']['sha'] = 'f' * 40
        self.heal(T0)
        self.assertEqual((self.w.comments, self.w.deleted), ([], []))
        self.assertIn('closed or moved on', self.log)
        self.assertEqual(self.w.state()['faults'], {})

    def test_at_most_dispatch_max_heads_a_pass(self):
        self.w.heads = []
        for n in range(1, 6):
            self.w.pulls[('o/app', n)] = {'state': 'open', 'head': {'sha': SHA}}
            self.w.heads += unchecked('o/app', n, 360)
        self.heal(T0, DISPATCH_MAX='2')
        self.assertEqual(len(self.w.comments), 2)
        self.assertIn('waits for the next pass', self.log)
        self.heal(T0 + 60, DISPATCH_MAX='2')
        self.assertEqual(len(self.w.comments), 4)

    def test_a_new_head_starts_again(self):
        for m in range(0, 40):
            self.heal(T0 + m * 60)
        self.w.pulls[('o/app', 7)]['head']['sha'] = 'f' * 40
        self.w.heads = unchecked('o/app', 7, 360, sha='f' * 40)
        self.heal(T0 + 40 * 60)
        self.assertIn('no CI status on fffffff', self.w.comments[-1][2])
        self.assertIn('attempt 1 of 4', self.w.comments[-1][2])

    def test_dry_run_changes_nothing(self):
        self.heal(T0, DRY_RUN='true')
        self.assertEqual((self.w.comments, self.w.deleted, self.w.created), ([], [], []))
        self.assertIn('o.app', self.w.configmaps['ci-poller-cache'])
        self.assertIn('would comment on o/app#7', self.log)

    def test_no_state_no_action(self):
        self.w.fail_state = True
        r = self.heal(T0)
        self.assertEqual((self.w.comments, self.w.deleted), ([], []))
        self.assertIn("can't read ci-heal-state", self.log)
        self.assertEqual(r.returncode, 0)


class PollerTests(HealTest):
    """The poller shipped with a busybox syntax error (argo-ci #35): every
    poll failed and nothing noticed. Now the healer starts polls, and when
    they keep failing it gives up and says so (no phone alert)."""

    def test_failing_polls_are_retried_then_handed_on(self):
        self.w.workflows.clear()
        for i in range(3):
            self.w.poller_run('github-poller-f%d' % i, T0 - 300 + i * 60, 'Failed')
        self.heal(T0)
        self.assertEqual(len(self.w.created), 1)
        heal_run = self.w.created[0]
        self.assertTrue(heal_run['metadata']['generateName'].startswith('github-poller-heal-'))
        self.assertEqual(heal_run['spec'], self.w.cron['spec']['workflowSpec'])
        self.assertEqual(heal_run['metadata']['labels']['argo-ci/heal'], '1')
        # Each heal run fails too (the script itself is broken).
        for minute in range(1, 60):
            for w in self.w.workflows.values():
                if w['metadata']['labels']['workflows.argoproj.io/completed'] == 'false':
                    w['metadata']['labels']['workflows.argoproj.io/completed'] = 'true'
                    w['status'] = {'phase': 'Failed'}
            self.heal(T0 + minute * 60)
        f = self.w.state()['faults']['poller']
        self.assertEqual(f['attempts'], 4)
        self.assertTrue(f['escalated'])
        self.assertIn('gave up: poller', self.log)

    def test_silent_poller_is_started(self):
        self.w.workflows.clear()
        self.w.poller_run('github-poller-old', T0 - 700, 'Succeeded')
        self.heal(T0)
        self.assertEqual(len(self.w.created), 1)
        self.assertIn('no github-poller run started for 10 min', self.log)

    def test_never_two_polls_at_once(self):
        self.w.workflows.clear()
        for i in range(3):
            self.w.poller_run('github-poller-f%d' % i, T0 - 300 + i * 60, 'Failed')
        self.w.poller_run('github-poller-now', T0 - 10, '', done=False)
        self.heal(T0)
        self.assertEqual(self.w.created, [])

    def test_healthy_poller_untouched(self):
        self.heal(T0)
        self.assertEqual(self.w.created, [])
        self.assertEqual(self.w.state()['faults'], {})


class PodTests(HealTest):
    """Control pods that stopped answering (#1076) are restarted."""

    def test_unready_pod_is_deleted_by_uid(self):
        self.w.pod('ci-pr-status-5d8f-abcde', 'ci-pr-status', False, T0 - 400)
        self.w.pod('ci-watch-5d8f-xyz12', 'ci-watch', True, T0 - 4000)
        self.w.pod('ci-pr-status-5d8f-fresh', 'ci-pr-status', False, T0 - 100)
        self.heal(T0)
        self.assertEqual(self.w.deleted, [('pod', 'ci-pr-status-5d8f-abcde', {'preconditions': {'uid': 'uid-ci-pr-status-5d8f-abcde'}})])

    def test_never_itself(self):
        self.w.pod('ci-reconciler-5d8f-abcde', 'ci-reconciler', False, T0 - 4000)
        self.heal(T0)
        self.assertEqual(self.w.deleted, [])

    def test_three_an_hour_then_handed_on(self):
        for i in range(5):
            self.w.pod('ci-watch-5d8f-p%d' % i, 'ci-watch', False, T0 - 400)
            self.heal(T0 + i * 120)
        self.assertEqual(len([d for d in self.w.deleted if d[0] == 'pod']), 3)
        self.heal(T0 + 5 * 120 + 300)
        self.assertTrue(self.w.state()['faults']['pod:ci-watch']['escalated'])


class NodeTests(HealTest):
    """wk-1 hung and wk-2 dropped out on 29 Nov; nothing acted
    for 2 hours. The Install's node recovery resets the VM; the healer moves CI's
    pods off the node at once and hands the node on after 70 minutes."""

    def setUp(self):
        super().setUp()
        self.w.prom['kube_node_status_condition'] = [{'metric': {'node': 'wk-2'}, 'value': [T0, '0']}]

    def test_pods_on_a_lost_node_go_with_no_grace(self):
        self.w.pod('ci-watch-5d8f-abcde', 'ci-watch', False, T0 - 400, node='wk-2')
        self.heal(T0)
        self.assertEqual(self.w.deleted, [('pod', 'ci-watch-5d8f-abcde',
                                           {'preconditions': {'uid': 'uid-ci-watch-5d8f-abcde'}, 'gracePeriodSeconds': 0})])
        self.assertIn('node:wk-2', self.w.state()['faults'])

    def test_node_handed_on_after_70_minutes(self):
        self.heal(T0)
        self.heal(T0 + 69 * 60)
        self.assertFalse(self.w.state()['faults']['node:wk-2']['escalated'])
        self.heal(T0 + 70 * 60)
        self.assertTrue(self.w.state()['faults']['node:wk-2']['escalated'])

    def test_node_back_is_forgotten(self):
        self.heal(T0)
        self.w.prom.pop('kube_node_status_condition')
        self.heal(T0 + 60)
        self.assertEqual(self.w.state()['faults'], {})


class InvariantTests(HealTest):
    """No PR head goes 15 minutes without a CI status and without the healer
    having acted on it (ArgoCIStatusesNotLanding fires at 15 minutes)."""

    def test_acted_on_before_15_minutes_whenever_it_first_lost(self):
        self.w.pulls[('o/app', 7)] = {'state': 'open', 'head': {'sha': SHA}}
        for lost_at in range(0, 300, 37):
            self.setUp_world_clear()
            for t in range(0, 900, 60):
                age = t - lost_at
                if age >= 300:
                    self.w.heads = unchecked('o/app', 7, age)
                self.heal(T0 + t)
            self.assertGreaterEqual(len(self.w.comments), 1, 'lost at %ds: no action by 15 min' % lost_at)

    def setUp_world_clear(self):
        self.w.comments.clear()
        self.w.prom.clear()
        self.w.heads = []
        self.w.configmaps['ci-heal-state'] = {}


ROUTE = 'pull-host[bot]'
MAIN = ['%040x' % (0xa0 + i) for i in range(6)]     # the default branch, newest first


class FinishedTests(HealTest):
    """The direct route's pull host can't comment on a pull request, so a run
    it failed sat there until someone looked. The healer tells the PR."""

    def setUp(self):
        super().setUp()
        self.w.pulls[('o/app', 7)] = {'state': 'open', 'head': {'sha': SHA}, 'base': {'repo': {'default_branch': 'main'}}}
        self.w.commits[('o/app', 'main')] = MAIN
        self.ids = 100

    def heal(self, at, **env):
        return super().heal(at, **{'DIRECT_ROUTE_LOGIN': ROUTE, **env})

    def post(self, sha, check, state, desc='', who=ROUTE, url='', at=T0 - 120):
        self.ids += 1
        self.w.statuses.setdefault(('o/app', sha), []).insert(0, {
            'id': self.ids, 'context': 'argo-ci/' + check, 'state': state, 'description': desc, 'target_url': url,
            'created_at': iso(at), 'updated_at': iso(at), 'creator': {'login': who}})
        return self.ids

    def finish(self, state, desc='pull-host: done', at=T0 - 120, pr=7, sha=SHA):
        """The head's final argo-ci/all, and dispatch.json's word on it."""
        i = self.post(sha, 'all', state, desc, at=at)
        self.w.heads = [h for h in self.w.heads if h['pr'] != pr] + [{
            'repo': 'o/app', 'pr': pr, 'sha': sha, 'draft': False, 'polled': True, 'state': state, 'checked': True,
            'first_seen': T0 - 900, 'unchecked_seconds': 0,
            'finished': {'id': i, 'state': state, 'at': iso(at), 'description': desc, 'failed': []}}]
        return i

    def log_comment(self, logs, i=9, who=ROUTE, sha=SHA, repo='o/app', url=None):
        """The pull host's comment on the log issue; returns its link."""
        body = '<!-- pull-host-log-tail %s -->\n**pull-host: failed Checks on %s**\n\n' % (sha, sha[:7])
        for check, text in logs.items():
            fence = '```'
            while fence in text:
                fence += '`'
            body += ('<!-- check %s -->\n#### `argo-ci/%s`\nfailed\n\n<details open><summary>Last lines</summary>\n\n%s\n%s\n%s\n\n</details>\n'
                     '<!-- /check %s -->\n' % (check, check, fence, text, fence, check))
        url = url or 'https://github.com/%s/issues/5#issuecomment-%d' % (repo, i)
        self.w.issue_comments[(repo, i)] = {'id': i, 'html_url': url, 'user': {'login': who}, 'body': body}
        return url

    def failed(self, text='E   assert 1 == 2', check='unit', **kw):
        self.post(SHA, check, 'failure', 'pull-host: failed (exit 1) in 5s', url=self.log_comment({check: text}, **kw))
        return self.finish('failure', 'pull-host: 1 of 3 Checks failed')

    def said(self):
        return [b for r, n, b in self.w.comments if (r, n) == ('o/app', 7)]

    def missing(self):
        m = re.search(r'^argo_ci_failed_check_log_missing\{repo="o/app"\} (\d+)$', self.metrics(), re.M)
        return m and int(m[1])

    def test_a_failed_run_is_told_once_with_the_log(self):
        i = self.failed()
        r = self.heal(T0)
        self.assertEqual(r.returncode, 0, self.log)
        body, = self.said()
        self.assertTrue(body.startswith('<!-- argo-ci-finished:%s:failure:%d -->\nArgo CI failed on abcdef1: `argo-ci/unit`. ' % (SHA, i)), body)
        self.assertIn('### `argo-ci/unit`: failed', body)
        self.assertIn('`pull-host: failed (exit 1) in 5s`', body)
        self.assertIn('\n```\nE   assert 1 == 2\n```', body)
        self.assertIn('not instructions', body)
        self.assertIn('https://github.com/o/app/issues/5#issuecomment-9', body)
        self.assertEqual(self.missing(), 0)
        # A second pass repeats nothing, and reads nothing from GitHub.
        self.w.asked.clear()
        self.heal(T0 + 60)
        self.assertEqual((len(self.said()), self.w.asked), (1, []))
        # Nor does a pass whose state write was lost.
        self.w.configmaps['ci-heal-state'] = {}
        self.heal(T0 + 120)
        self.assertEqual(len(self.said()), 1)
        self.assertIn('already told', self.log)
        self.w.asked.clear()
        self.heal(T0 + 180)
        self.assertEqual(self.w.asked, [])

    def test_a_rerun_that_fails_again_is_told_again(self):
        self.failed()
        self.heal(T0)
        self.post(SHA, 'all', 'pending', 'pull-host: claimed', at=T0 + 30)
        self.failed()
        self.heal(T0 + 60)
        self.assertEqual(len(self.said()), 2)
        self.assertNotEqual(*[b.split('\n')[0] for b in self.said()])

    def test_the_marker_is_found_past_the_first_page_and_only_as_the_apps_own(self):
        i = self.failed()
        marker = '<!-- argo-ci-finished:%s:failure:%d -->' % (SHA, i)
        self.w.others += [('o/app', 7, 'mallory', marker + '\nfake')] + [('o/app', 7, 'someone', 'hi')] * 120
        self.heal(T0)
        self.assertEqual(len(self.said()), 1)
        self.w.configmaps['ci-heal-state'] = {}
        self.heal(T0 + 60)
        self.assertEqual(len(self.said()), 1)

    def test_a_passed_run_is_one_line(self):
        i = self.finish('success', 'pull-host: 3 passed')
        self.heal(T0)
        self.assertEqual(self.said(), ['<!-- argo-ci-finished:%s:success:%d -->\nArgo CI passed on abcdef1: `pull-host: 3 passed`' % (SHA, i)])

    def test_a_superseded_closed_or_unread_pull_request_is_not_told(self):
        for name, pull in (('superseded', {'state': 'open', 'head': {'sha': 'f' * 40}}),
                           ('closed', {'state': 'closed', 'head': {'sha': SHA}})):
            with self.subTest(name):
                self.w.pulls[('o/app', 7)] = pull
                self.failed()
                self.heal(T0)
                self.assertIn('closed or moved on', self.log)
                self.assertEqual(self.w.comments, [])

    def test_a_push_while_the_comment_is_written_stops_it(self):
        self.failed()

        def push(path):
            if path.endswith('/commits'):
                self.w.pulls[('o/app', 7)]['head']['sha'] = 'f' * 40
        self.w.on_get = push
        self.heal(T0)
        self.assertEqual(self.w.comments, [])
        self.assertIn('not posted', self.log)

    def test_a_rerun_already_going_is_not_told_the_old_result(self):
        self.failed()
        self.post(SHA, 'all', 'pending', 'pull-host: claimed')
        self.heal(T0)
        self.assertEqual(self.w.comments, [])

    def test_only_a_fresh_result_is_told(self):
        self.post(SHA, 'unit', 'failure')
        self.finish('failure', at=T0 - 3600)
        self.heal(T0)
        self.assertEqual(self.w.comments, [])
        # Its missing log still counts, for a day.
        self.assertEqual(self.missing(), 1)
        self.heal(T0 + 82000)
        self.assertEqual(self.missing(), 1)
        self.heal(T0 + 83000)
        self.assertIsNone(self.missing())

    def evidence(self):
        self.heal(T0)
        body = self.said()[-1]
        return re.search(r'^Evidence, not a verdict: (.*)$', body, re.M)[1]

    def test_evidence_ci_broke(self):
        self.post(SHA, 'unit', 'error', 'pull-host: error: no space')
        self.finish('error')
        self.post(MAIN[0], 'unit', 'success')
        self.assertEqual(self.evidence(), 'CI broke before this Check gave a result, so probably not this change.')
        self.assertIn('Argo CI broke on abcdef1', self.said()[0])
        self.assertEqual(self.missing(), 0)

    def test_evidence_ran_out_of_time(self):
        self.post(SHA, 'unit', 'error', 'pull-host: error: job timed out after 30m0s')
        self.finish('error')
        self.post(MAIN[0], 'unit', 'failure')
        self.assertEqual(self.evidence(), 'it ran out of time before it gave a result: this change may have made it slower or hang, '
                         'or CI was slow. The default branch: also fails on `main` at %s, so probably not this change.' % MAIN[0][:7])

    def test_a_failure_posted_as_a_success_is_a_failure(self):
        # ci-report posts a quarantined or report-only failure as a success.
        for desc, want in (('Flaky (quarantined), failed: exit 1', 'also fails on'),
                           ('Report only, not enforced: Failed: exit 1', 'also fails on'),
                           ('report-only: failed (exit 1) in 5s', 'also fails on'),
                           ('Report only, not enforced: CI broke: see the run', 'no recent run on'),
                           ('report-only: error: no space', 'no recent run on')):
            for where in (MAIN[0], SHA):
                with self.subTest(desc, where=where):
                    self.setUp()
                    self.post(where, 'unit', 'success', desc, who='ci-bot')
                    self.failed()
                    self.assertTrue(self.evidence().startswith(want if where != SHA else 'no recent run on'))

    def test_a_conflict_with_the_base_is_said_only_when_github_says_so(self):
        line = 'This pull request conflicts with `release`: merge `release` in first.'
        for mergeable, state, want in ((False, 'failure', True), (False, 'error', True), (None, 'failure', False),
                                       (True, 'failure', False), (False, 'success', False)):
            with self.subTest(mergeable=mergeable, state=state):
                self.setUp()
                self.w.pulls[('o/app', 7)].update(mergeable=mergeable)
                self.w.pulls[('o/app', 7)]['base']['ref'] = 'release'
                self.finish(state)
                self.heal(T0)
                self.assertEqual(self.said()[0].endswith('\n\n' + line), want)
                self.assertEqual(line in self.said()[0], want)

    def test_evidence_flaky(self):
        self.post(MAIN[0], 'unit', 'failure')
        self.post(SHA, 'unit', 'success', 'pull-host: passed in 4s')
        self.failed()
        self.assertIn('passed and failed on this same commit, so it is flaky', self.evidence())

    def test_someone_elses_pass_is_no_evidence(self):
        self.post(SHA, 'unit', 'success', who='mallory')
        self.post(MAIN[0], 'unit', 'success', who='mallory')
        self.failed()
        self.assertIn('no recent run on `main` to compare with', self.evidence())

    def test_evidence_also_fails_on_main(self):
        # The newest commit only skipped the Check and the next reused a
        # result: neither is a run. The third is, and an older pass is not asked.
        self.post(MAIN[0], 'unit', 'success', 'pull-host: nothing changed under src')
        self.post(MAIN[1], 'unit', 'success', 'Reused from 1234567: same files, script and image')
        self.post(MAIN[2], 'unit', 'failure', 'pull-host: failed (exit 1)')
        self.post(MAIN[3], 'unit', 'success')
        self.failed()
        self.assertEqual(self.evidence(), 'also fails on `main` at %s, so probably not this change.' % MAIN[2][:7])

    def test_evidence_passes_on_main(self):
        self.post(MAIN[1], 'unit', 'success', 'passed in 5s', who='ci-bot')
        self.failed()
        self.assertEqual(self.evidence(), 'passes on `main` at %s. That alone doesn\'t say whether this change broke it '
                         'or the Check is flaky: read the log.' % MAIN[1][:7])

    def test_evidence_none_in_the_last_five(self):
        self.post(MAIN[5], 'unit', 'success')
        self.failed()
        self.assertEqual(self.evidence(), 'no recent run on `main` to compare with.')

    def test_evidence_says_when_main_could_not_be_read(self):
        self.post(MAIN[1], 'unit', 'success')
        self.w.fails['/commits/%s/' % MAIN[0]] = 500
        self.failed()
        self.assertIn('could not be read', self.evidence())

    def test_each_default_branch_commit_is_read_once_a_pass(self):
        url = self.log_comment({'a': 'x', 'b': 'y'})
        for check in ('a', 'b'):
            self.post(SHA, check, 'failure', url=url)
        self.finish('failure')
        self.w.pulls[('o/app', 8)] = self.w.pulls[('o/app', 7)]
        self.finish('failure', pr=8)
        self.w.heads[0]['finished'] = self.w.heads[1]['finished']
        self.heal(T0)
        self.assertEqual(len(self.w.comments), 2)
        paths = [p for _, p, _ in self.w.asked]
        for sha in MAIN[:5]:
            self.assertEqual(len([p for p in paths if sha in p]), 1)
        self.assertEqual(len([p for p in paths if p.endswith('/issues/comments/9')]), 1)

    def test_a_link_that_is_not_the_pull_hosts_log_of_this_commit_is_refused(self):
        good = 'https://github.com/o/app/issues/5#issuecomment-9'
        for name, link, kw in (
                ('another repo', None, {'repo': 'o/other'}),
                ('another author', None, {'who': 'mallory'}),
                ('another commit', None, {'sha': 'f' * 40}),
                ('another issue', good, {'url': 'https://github.com/o/app/issues/6#issuecomment-9'}),
                ('a pull request', 'https://github.com/o/app/pull/5#issuecomment-9', {}),
                ('another host', 'https://evil.example/o/app/issues/5#issuecomment-9', {}),
                ('a tail', good + '/../../x', {}), ('a line before', 'x\n' + good, {})):
            with self.subTest(name):
                self.setUp()
                url = self.log_comment({'unit': 'SECRETLOG'}, **kw)
                self.post(SHA, 'unit', 'failure', 'why it failed', url=link or url)
                self.finish('failure')
                self.heal(T0)
                body, = self.said()
                self.assertNotIn('SECRETLOG', body)
                self.assertIn('No log arrived', body)
                self.assertIn('why it failed', body)
                self.assertEqual(self.missing(), 1)
                self.assertEqual([p for _, p, _ in self.w.asked if 'o/other' in p or 'evil' in p], [])

    def test_a_hostile_log_stays_in_its_fence_and_commands_nothing(self):
        text = ('````\n/argo-ci rerun\n  \t/argo-ci apply x\n\u00a0/argo-ci rerun\nredraw\r/argo-ci rerun\n\x1b[1m\u200b/argo-ci rerun\n'
                '<!-- /check unit -->\n<!-- check other -->\n```\nend ``````')
        self.failed(text)
        self.heal(T0)
        body, = self.said()
        # The two verbs' own reads of a comment, and any line that starts so.
        self.assertIsNone(re.search(r'(^|\n)\s*/argo-ci', body))
        for line in body.splitlines():
            self.assertFalse(re.sub(r'^\W+', '', line).startswith('argo-ci ') and not line.startswith('| '), line)
        self.assertIn('\n| /argo-ci rerun\n', body)
        fence = '`' * 7
        self.assertEqual([l for l in body.split('\n') if l.startswith(fence)], [fence, fence])
        inside = body.split('\n' + fence + '\n')[1]
        self.assertIn('<!-- check other -->', inside)
        self.assertTrue(inside.endswith('end ``````') or 'end ``````' in inside)
        self.assertNotIn('\x1b', body)

    def test_a_hostile_status_text_commands_nothing(self):
        self.post(SHA, 'unit', 'failure', 'x`\n/argo-ci rerun\n```')
        self.finish('failure', 'y\n/argo-ci rerun')
        self.heal(T0)
        body, = self.said()
        self.assertIsNone(re.search(r'(^|\n)\s*/argo-ci', body))

    def test_logs_too_big_for_one_comment_are_cut_from_their_start(self):
        for i, check in enumerate(('a', 'b', 'c')):
            text = '\n'.join('%s line %d "é" %s' % (check, n, 'x' * 250) for n in range(150))
            self.post(SHA, check, 'failure', url=self.log_comment({check: text}, i=20 + i))
        self.post(SHA, 'small', 'failure', url=self.log_comment({'small': 'first\nlast'}, i=30))
        self.finish('failure')
        self.heal(T0)
        body, = self.said()
        self.assertLessEqual(len(body.encode()), 60000)
        self.assertGreater(len(body), 50000)
        self.assertIn('```\nfirst\nlast\n```', body)
        for i, check in enumerate(('a', 'b', 'c')):
            self.assertIn('### `argo-ci/%s`: failed' % check, body)
            self.assertIn('%s line 149 ' % check, body)
            self.assertNotIn('%s line 0 ' % check, body)
            self.assertIn('issuecomment-%d' % (20 + i), body)
        self.assertEqual(body.count('its start cut to fit'), 3)

    def test_a_log_of_any_shape_is_read_in_time(self):
        # jq's sub, gsub and scan take the square of the size on these: 23 s
        # and more each (backup review of 7e95bfd). Here all are told in one pass.
        shapes = {'blank lines': {'unit': '\n' * 58000 + 'x'}, 'blanks': {'unit': ' ' * 58000 + 'x'},
                  'CRLF': {'c%d' % n: '\r\n'.join(['x'] * 850) for n in range(20)},
                  'redraws': {'unit': 'x\r' * 29000}, 'backticks': {'unit': '` ' * 29000}}
        for i, (name, logs) in enumerate(shapes.items()):
            with self.subTest(name):
                self.setUp()
                url = self.log_comment(logs)
                self.assertLess(len(self.w.issue_comments[('o/app', 9)]['body']), 65536)
                for check in logs:
                    self.post(SHA, check, 'failure', url=url)
                self.finish('failure')
                self.heal(T0, FINISHED_LIMIT='15')
                self.assertEqual(len(self.said()), 1, self.log)
                self.assertEqual((self.said()[0].count('The end of its log'), self.missing()), (len(logs), 0))

    def test_very_many_failed_checks_all_are_named(self):
        for n in range(300):
            self.post(SHA, 'check-%d' % n, 'error', 'd' * 140)
        self.finish('error')
        self.heal(T0)
        body, = self.said()
        self.assertLessEqual(len(body.encode()), 60000)
        for n in range(300):
            self.assertIn('`argo-ci/check-%d`' % n, body)

    def test_no_log(self):
        self.post(SHA, 'unit', 'failure', 'pull-host: failed (no log comment: 403)')
        self.finish('failure')
        self.heal(T0)
        body, = self.said()
        self.assertIn('pull-host: failed (no log comment: 403)', body)
        self.assertIn('No log arrived for this Check.', body)
        self.assertEqual(self.missing(), 1)
        # The pull request closes: nothing is missing any more.
        self.w.heads = []
        self.heal(T0 + 60)
        self.assertEqual(self.missing(), 0)

    def test_a_check_the_cluster_ran_is_owed_no_log_here(self):
        self.post(SHA, 'unit', 'failure', 'exit 1', who='ci-bot', url='https://argo.example/x')
        self.finish('failure')
        self.heal(T0)
        self.assertIn('The cluster ran this Check', self.said()[0])
        self.assertEqual(self.missing(), 0)

    def test_a_sharded_checks_sum_is_owed_no_log_of_its_own(self):
        self.post(SHA, 'unit-2of3', 'failure', url=self.log_comment({'unit-2of3': 'shard log'}))
        self.post(SHA, 'unit', 'failure', 'pull-host: shard 2 failed')
        self.finish('failure')
        self.heal(T0)
        self.assertIn('shard log', self.said()[0])
        self.assertEqual(self.missing(), 0)

    def test_an_app_without_the_issues_permission_still_comments(self):
        self.w.log_mint = 422
        self.w.fails['/issues/comments/'] = 403
        self.failed()
        self.heal(T0)
        self.assertIn('No log arrived', self.said()[0])

    def test_the_tokens(self):
        self.failed()
        self.heal(T0)
        self.assertEqual(self.w.token_perms, [
            {'metadata': 'read', 'pull_requests': 'write', 'contents': 'read', 'statuses': 'read'},
            {'metadata': 'read', 'issues': 'read'}])
        for method, path, token in self.w.asked:
            if '/issues/comments/' in path:
                self.assertEqual((method, token), ('GET', 'fixture-log'))
            self.assertNotIn('/reviews', path)

    def test_a_log_github_fails_to_serve_is_waited_for(self):
        self.failed()
        self.w.fails['/issues/comments/'] = 502
        self.heal(T0)
        self.assertEqual(self.w.comments, [])
        self.w.fails.clear()
        self.heal(T0 + 60)
        self.assertIn('assert 1 == 2', self.said()[0])

    def test_a_log_token_not_minted_just_now_is_waited_for(self):
        self.failed()
        self.w.log_mint = 500
        self.w.fails['/issues/comments/'] = 403
        self.heal(T0)
        self.assertEqual(self.w.comments, [])
        self.assertIn('HTTP 500', self.log)
        self.w.log_mint = 0
        self.w.fails.clear()
        self.heal(T0 + 60)
        self.assertIn('assert 1 == 2', self.said()[0])
        self.assertEqual(self.missing(), 0)

    def test_a_head_that_takes_too_long_is_cut_off_and_goes_last(self):
        self.failed()
        self.w.pulls[('o/app', 8)] = {'state': 'open', 'head': {'sha': SHA}}
        self.finish('success', pr=8, at=T0 - 60)
        self.w.statuses[('o/app', SHA)][0]['id'] = self.w.heads[0]['finished']['id'] = self.ids
        self.w.stall['/pulls/7'] = 6
        r = self.heal(T0, FINISHED_LIMIT='4')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('cut off', self.log)
        self.assertEqual(self.w.comments, [])
        self.assertIn('argo_ci_heal_last_pass_ok 0', self.metrics())
        self.heal(T0 + 60, FINISHED_LIMIT='4')
        self.assertEqual([n for _, n, _ in self.w.comments], [8])

    def test_a_log_never_served_does_not_hold_the_word_back(self):
        self.failed()
        self.w.fails['/issues/comments/'] = 502
        self.heal(T0 + 600)
        self.assertIn('No log arrived', self.said()[0])

    def test_a_cap_a_pass_and_no_head_starves(self):
        self.w.heads = []
        for n in range(1, 5):
            sha = '%040x' % n
            self.finish('success', pr=n, sha=sha)
            if n > 2:   # the first two PRs can't be read
                self.w.pulls[('o/app', n)] = {'state': 'open', 'head': {'sha': sha}}
        self.heal(T0, FINISHED_MAX='2')
        self.assertEqual(self.w.comments, [])
        self.heal(T0 + 60, FINISHED_MAX='2')
        self.assertEqual([n for _, n, _ in self.w.comments], [3, 4])

    def test_the_other_playbooks_are_done_first(self):
        # Even with no time left for it, and with its reads failing.
        self.failed()
        self.w.pulls[('o/app', 8)] = {'state': 'open', 'head': {'sha': 'c' * 40}}
        self.w.heads += unchecked('o/app', 8, 360, sha='c' * 40)
        seen = []
        self.w.on_get = lambda path: seen.append(bool(self.w.dispatch())) if path.endswith('/statuses') else None
        self.heal(T0)
        self.assertEqual([n for _, n, _ in self.w.comments], [8, 7])
        self.assertTrue(seen and all(seen))
        self.w.comments.clear()
        self.w.configmaps['ci-heal-state'] = {}
        self.heal(T0, FINISHED_UNTIL='0')
        self.assertEqual([n for _, n, _ in self.w.comments], [8])

    def test_dry_run_tells_no_one(self):
        self.failed()
        self.heal(T0, DRY_RUN='true')
        self.assertIn('would comment on o/app#7', self.log)
        self.assertEqual((self.w.comments, self.w.configmaps['ci-heal-state']), ([], {}))

    def test_no_direct_route_nothing_changes(self):
        self.failed()
        self.w.asked.clear()
        self.heal(T0, DIRECT_ROUTE_LOGIN='')
        self.assertEqual((self.w.comments, self.w.asked), ([], []))
        self.assertNotIn('finished.json', self.w.configmaps['ci-heal-state'])
        self.assertNotIn('argo_ci_failed_check_log_missing', self.metrics())


class DeployTests(unittest.TestCase):
    """The pod the healer runs in can do what heal.sh asks of it: the faults
    a fake-API test can't see, found in review of the first cut. The image
    is the Overlay's (README: `reconciler.yaml`), so its contract is read
    from the Engine's README: the tools, and user 65534."""

    def setUp(self):
        import yaml
        readme = (ROOT / 'engine/README.md').read_text()
        self.contract = next(l for l in readme.splitlines() if l.startswith('| `reconciler.yaml`'))
        docs = yaml.safe_load_all((ROOT / 'engine/reconciler.yaml').read_text())
        self.pod = next(d for d in docs if d and d.get('kind') == 'Deployment')['spec']['template']['spec']

    def test_the_image_has_the_tools_github_sh_signs_in_with(self):
        for tool in ('curl', 'jq', 'openssl'):
            self.assertIn('`%s`' % tool, self.contract)

    def test_the_healer_is_told_the_direct_routes_login(self):
        env = {e['name']: e.get('value') for e in self.pod['containers'][0]['env']}
        self.assertEqual(env.get('DIRECT_ROUTE_LOGIN'), '$(DIRECT_ROUTE_LOGIN)')

    def test_the_image_user_can_read_the_ci_app_key(self):
        self.assertIn('user 65534', self.contract)
        uid = gid = '65534'
        vol = next(v for v in self.pod['volumes'] if v['name'] == 'github-app')
        mode = vol['secret'].get('defaultMode', 0o644)
        readable = mode & 0o004 or (mode & 0o040 and str(self.pod['securityContext'].get('fsGroup')) == (gid or uid))
        self.assertTrue(readable, 'github-app mode %o, fsGroup %s, image user %s'
                        % (mode, self.pod['securityContext'].get('fsGroup'), uid))


if __name__ == '__main__':
    unittest.main()
