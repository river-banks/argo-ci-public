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
            m = re.fullmatch(r'/repos/(.+)/pulls/(\d+)', path)
            if m and (m[1], int(m[2])) in world.pulls:
                return 200, world.pulls[(m[1], int(m[2]))]
            m = re.fullmatch(r'/repos/(.+)/issues/(\d+)/comments', path)
            if m and method == 'POST':
                world.comments.append((m[1], int(m[2]), body['body']))
                return 201, {}
            if m and method == 'GET':
                key = (m[1], int(m[2]))
                return 200, ([{'user': {'login': 'ci-bot'}, 'body': b} for r, n, b in world.comments if (r, n) == key]
                             + [{'user': {'login': who}, 'body': b} for r, n, who, b in world.others if (r, n) == key])
            m = re.fullmatch(r'/token/(.+)', path)
            if m:
                if world.token_fails:
                    return 500, {}
                world.token_perms.append(json.loads(body) if isinstance(body, str) else body)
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
        lib = 'API=${GITHUB_API:-https://api.github.com}\n' + github_sh_fake.library(
            'if [ -n "${3:-}" ]; then curl -fsS -X "$1" -d "$3" "%s$2"; else curl -fsS -X "$1" "%s$2"; fi' % (gh, gh))
        # token_for REPO PERMS: a token narrowed to PERMS (the fake GitHub
        # records what was asked, or refuses while token_fails is set).
        lib += ('token_for() { curl -fsS -X POST -d "${2:-null}" "%s/token/$1" >/dev/null && printf fixture; }\n' % gh)
        (self.dir / 'github.sh').write_text(lib)
        # A healthy poller unless the test says otherwise.
        self.w.poller_run('github-poller-1', T0 - 60, 'Succeeded')

    def tearDown(self):
        for s in self.servers.values():
            s.shutdown()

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
        r = subprocess.run(['sh', str(HEAL)], env=e, capture_output=True, text=True, timeout=60)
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
        self.assertEqual(self.w.token_perms, [{'metadata': 'read', 'pull_requests': 'read', 'issues': 'write'}])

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
