"""A fake GitHub API and a fake Kubernetes API, for the poller test.

GitHub (plain HTTP, GITHUB_API points at it) knows two ways in, as the
Engine's github.sh does: the CI App (a JWT, then installation tokens, each
seeing only its installation's repos) and the stopgap token (one user who
sees every repo on /user/repos). A repo is only answered for a token that
can see it, so a step using the wrong token fails as it would on GitHub.

Kubernetes (HTTPS on kubernetes.default.svc, with the test's own CA) keeps
Workflows per namespace and refuses a create whose metadata.namespace is
not the namespace in the URL, as the real API server does.
"""
import hashlib
import json
import re
import ssl
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

APP_SLUG = 'ci-app'
STOPGAP_LOGIN = 'stopgap-user'
STOPGAP_TOKEN = 'stopgap-token'
SA_TOKEN = 'sa-token'


def now():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class Repo:
    def __init__(self, full_name, pr_sha, main_sha, archived=False):
        self.full_name, self.archived = full_name, archived
        self.pulls = [{'number': 7, 'sha': pr_sha, 'labels': [], 'updated_at': now()}]
        self.main_sha = main_sha
        self.main_history = []   # older default-branch commits, newest first
        self.lagging = None      # what the commits list (/commits) says instead, as GitHub's can lag the head
        self.commit_age = {}     # sha -> seconds since it was committed (default an hour)
        self.dates = {}
        self.statuses = {}   # sha -> [status], newest last
        self.comments = {}   # PR number -> [comment]
        self.check_runs = []   # check runs posted by the App (POST /check-runs), in order
        self.events = []     # the repo's events feed (/events), newest first
        self.issues = 0      # open issues, which open_issues_count counts with the open PRs
        self.pushes, self._heads = 0, None

    def listed(self):
        """What GitHub's repo lists say of it. pushed_at moves with any head
        and open_issues_count with a PR; a comment or a label moves neither
        (checked on GitHub, 25 Dec 2026: updated_at stays too)."""
        heads = (self.main_sha, sorted(p['sha'] for p in self.pulls))
        if heads != self._heads:
            self.pushes, self._heads = self.pushes + 1, heads
        pushed = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=self.pushes)
        return {'full_name': self.full_name, 'archived': self.archived, 'default_branch': 'main',
                'pushed_at': pushed.strftime('%Y-%m-%dT%H:%M:%SZ'), 'updated_at': '2026-01-01T00:00:00Z',
                'open_issues_count': len(self.pulls) + self.issues}

    def committed(self, sha):
        """The commit's committer date, as GitHub writes it: fixed once asked for."""
        if sha not in self.dates:
            t = datetime.now(timezone.utc) - timedelta(seconds=self.commit_age.get(sha, 3600))
            self.dates[sha] = t.strftime('%Y-%m-%dT%H:%M:%SZ')
        return self.dates[sha]


class GitHub:
    """The world GitHub shows. Tests change it, then read calls and posts."""

    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.repos = {}
        self.installations = {}   # id -> {'account': login, 'repos': [full_name]}
        self.user_repos = []      # what the stopgap token's /user/repos lists, in order
        self.fail = set()         # paths (no query) answered with 401
        self.fail_code = {}       # path (no query) -> (HTTP status, message) it is answered with
        self.calls = []           # (method, path, token)
        self.replies = []         # (method, path, HTTP status) of each answer, in order
        self.limit = 15000        # each installation's calls an hour
        self.used = {}            # installation id -> how many it has used (a 304 is free)
        self.resets = {}          # installation id -> when its hour ends (epoch; default an hour on)
        self.posted = []          # (repo, sha, status)
        self.pr_comments = []     # (repo, PR number, body)
        self.refuse_comments = False
        self.permissions = {}     # login -> its permission on every repo ("read" if not named)
        self.before_post = None   # called with (repo, sha, status body) before each status post lands
        self.after_post = None    # called with (repo, sha, status body) after each status post
        self.on_request = None    # called with (method, path) as each call arrives, before it is answered
        self.lag_from = {}        # sha -> status id: its statuses list leaves out that one and every newer one, as GitHub's list lags a post
        self.tokens = {}          # installation token -> (installation id, repos or None)
        self.next_id = 1000
        self.delay = 0            # seconds each call takes, as GitHub's round trip does
        self.stall_once = {}      # path (no query) -> seconds its first call alone takes, as a stalled answer does

    def add_repo(self, repo):
        self.repos[repo.full_name] = repo
        return repo

    def status(self, repo, sha, context, state, description, creator, target_url=''):
        with self.lock:
            self.next_id += 1
            self.repos[repo].statuses.setdefault(sha, []).append({
                'id': self.next_id, 'context': context, 'state': state, 'description': description,
                'target_url': target_url, 'created_at': now(), 'creator': {'login': creator}})

    # GitHub's repo names are case-insensitive: Owner/X is owner/x.
    def find(self, name):
        return next((r for n, r in self.repos.items() if n.lower() == name.lower()), None)

    # What a token may see: None for "not a token", else a set of repo
    # names, lower-cased.
    def seen_by(self, token):
        if token == STOPGAP_TOKEN:
            return {n.lower() for n in self.repos}, STOPGAP_LOGIN
        if token in self.tokens:
            inst, only = self.tokens[token]
            repos = {n.lower() for n in self.installations[inst]['repos']}
            if only is not None:
                repos &= {n.lower() for n in only}
            return repos, APP_SLUG + '[bot]'
        return None, None


def page(items, query):
    per = int(query.get('per_page', ['30'])[0])
    n = int(query.get('page', ['1'])[0])
    return items[(n - 1) * per:n * per]


def is_jwt(token):
    parts = token.split('.')
    if len(parts) != 3:
        return False
    import base64
    try:
        header = json.loads(base64.urlsafe_b64decode(parts[0] + '=' * (-len(parts[0]) % 4)))
    except ValueError:
        return False
    return header.get('alg') == 'RS256'


def github_handler(gh):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, body=None):
            data = json.dumps(body if body is not None else {}).encode()
            # As GitHub does: a GET's answer carries an ETag, and a GET that
            # sends it back as If-None-Match while the answer is the same
            # gets 304 with no body.
            # Every ETag changes with the token too (Vary: Authorization), as
            # measured on an Install (#56), so a poll with new tokens never
            # gets 304.
            vary = self.headers.get('Authorization', '')
            etag = 'W/"' + hashlib.sha1(data + vary.encode()).hexdigest() + '"' if self.command == 'GET' and code == 200 else None
            if etag and self.headers.get('If-None-Match') == etag:
                code, data = 304, b''
            with gh.lock:
                gh.replies.append((self.command, urlsplit(self.path).path, code))
            self.send_response(code)
            inst = gh.tokens.get(self.headers.get('Authorization', '')[len('Bearer '):], (None,))[0]
            if inst is not None:
                with gh.lock:
                    if code != 304 and gh.used.get(inst, 0) < gh.limit:
                        gh.used[inst] = gh.used.get(inst, 0) + 1
                    left = gh.limit - gh.used.get(inst, 0)
                self.send_header('X-RateLimit-Limit', str(gh.limit))
                self.send_header('X-RateLimit-Remaining', str(left))
                self.send_header('X-RateLimit-Reset', str(int(gh.resets.get(inst, time.time() + 3600))))
                self.send_header('X-RateLimit-Resource', 'core')
            if code != 304:
                self.send_header('Content-Type', 'application/json')
            if etag:
                self.send_header('ETag', etag)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def handle_any(self, method):
            url = urlsplit(self.path)
            path, query = url.path, parse_qs(url.query)
            auth = self.headers.get('Authorization', '')
            token = auth[len('Bearer '):] if auth.startswith('Bearer ') else ''
            length = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(length)) if length else None
            with gh.lock:
                gh.calls.append((method, path, token))
            if gh.on_request:
                gh.on_request(method, path)
            if gh.delay:
                time.sleep(gh.delay)
            with gh.lock:
                stall = gh.stall_once.pop(path, 0)
            if stall:
                time.sleep(stall)
            inst = gh.tokens.get(token, (None,))[0]
            if inst is not None and gh.used.get(inst, 0) >= gh.limit:
                return self.reply(403, {'message': f'API rate limit exceeded for installation ID {inst}.'})
            if path in gh.fail:
                return self.reply(401, {'message': 'Bad credentials'})
            if path in gh.fail_code:
                return self.reply(gh.fail_code[path][0], {'message': gh.fail_code[path][1]})

            # The App, with its JWT.
            if path.startswith('/app'):
                if not is_jwt(token):
                    return self.reply(401, {'message': 'A JSON web token could not be decoded'})
                if path == '/app':
                    return self.reply(200, {'slug': APP_SLUG})
                if path == '/app/installations':
                    items = [{'id': i, 'account': {'login': v['account']}}
                             for i, v in sorted(gh.installations.items())]
                    return self.reply(200, page(items, query))
                m = re.fullmatch(r'/app/installations/(\d+)/access_tokens', path)
                if m and method == 'POST' and int(m[1]) in gh.installations:
                    inst = int(m[1])
                    only = None
                    if body and body.get('repositories'):
                        owner = gh.installations[inst]['account']
                        only = [f'{owner}/{r}' for r in body['repositories']]
                    with gh.lock:
                        t = f'inst-{inst}-{len(gh.tokens)}'
                        gh.tokens[t] = (inst, only)
                    return self.reply(201, {'token': t})
                return self.reply(404, {'message': 'Not Found'})
            m = re.fullmatch(r'/repos/([^/]+/[^/]+)/installation', path)
            if m:
                if not is_jwt(token):
                    return self.reply(401, {'message': 'A JSON web token could not be decoded'})
                for i, v in gh.installations.items():
                    if m[1].lower() in [n.lower() for n in v['repos']]:
                        return self.reply(200, {'id': i})
                return self.reply(404, {'message': 'Not Found'})

            seen, login = gh.seen_by(token)
            if seen is None:
                return self.reply(401, {'message': 'Bad credentials'})
            if path == '/installation/repositories':
                if token == STOPGAP_TOKEN:
                    return self.reply(403, {'message': 'not an installation token'})
                inst = gh.tokens[token][0]
                names = gh.installations[inst]['repos']
                items = [gh.repos[n].listed() for n in names]
                return self.reply(200, {'total_count': len(items), 'repositories': page(items, query)})
            if path == '/user':
                if token != STOPGAP_TOKEN:
                    return self.reply(403, {'message': 'Resource not accessible by integration'})
                return self.reply(200, {'login': STOPGAP_LOGIN})
            if path == '/user/repos':
                if token != STOPGAP_TOKEN:
                    return self.reply(403, {'message': 'Resource not accessible by integration'})
                items = [gh.repos[n].listed() if n in gh.repos else {'full_name': n, 'archived': False}
                         for n in gh.user_repos]
                return self.reply(200, page(items, query))

            m = re.fullmatch(r'/repos/([^/]+/[^/]+)(/.*)?', path)
            if not m or gh.find(m[1]) is None or m[1].lower() not in seen:
                return self.reply(404, {'message': 'Not Found'})
            # asked: the name as the caller spelled it.
            asked, repo, rest = m[1], gh.find(m[1]), m[2] or ''
            if rest == '':
                return self.reply(200, {'full_name': repo.full_name, 'default_branch': 'main'})
            if rest == '/pulls':
                # A fork's PR names the fork as its head repo (p['fork']).
                return self.reply(200, page([{'number': p['number'], 'updated_at': p['updated_at'],
                    'title': p.get('title', ''), 'body': p.get('body'),
                    'labels': [{'name': x} for x in p['labels']],
                    'head': {'sha': p['sha'], 'repo': {'full_name': p.get('fork', repo.full_name)}}} for p in repo.pulls], query))
            m = re.fullmatch(r'/pulls/(\d+)', rest)
            pr = m and next((p for p in repo.pulls if p['number'] == int(m[1])), None)
            if pr:
                return self.reply(200, {'number': pr['number'], 'updated_at': pr['updated_at'],
                    'title': pr.get('title', ''), 'body': pr.get('body'),
                    'head': {'sha': pr['sha'], 'repo': {'full_name': pr.get('fork', repo.full_name)}}})
            m = re.fullmatch(r'/pulls/(\d+)/files', rest)
            if m:
                return self.reply(200, [])
            m = re.fullmatch(r'/issues/(\d+)/comments', rest)
            if m:
                if method == 'POST':
                    if getattr(gh, 'refuse_comments', False):
                        return self.reply(403, {'message': 'Resource not accessible by integration'})
                    with gh.lock:
                        gh.pr_comments.append((asked, int(m[1]), body['body']))
                    return self.reply(201, {})
                # Oldest first, from `since` on, as GitHub lists an issue's.
                since = query.get('since', [''])[0]
                return self.reply(200, page([c for c in sorted(repo.comments.get(int(m[1]), []), key=lambda c: c['id'])
                                             if c.get('updated_at', c['created_at']) >= since], query))
            m = re.fullmatch(r'/collaborators/([^/]+)/permission', rest)
            if m:
                return self.reply(200, {'permission': gh.permissions.get(m[1], 'read')})
            if rest == '/issues/comments' and method == 'GET':
                # Every comment of the repo's issues and PRs, as GitHub lists
                # them: updated at or after `since`, oldest first (newest
                # first with direction=desc), each naming its issue.
                since = query.get('since', [''])[0]
                items = sorted(([dict(c, issue_url=f'https://api.github.com/repos/{repo.full_name}/issues/{n}',
                                      updated_at=c.get('updated_at', c['created_at']))
                                 for n, cs in repo.comments.items() for c in cs]),
                               key=lambda c: (c['updated_at'], c['id']),
                               reverse=query.get('direction', ['asc'])[0] == 'desc')
                return self.reply(200, page([c for c in items if c['updated_at'] >= since], query))
            m = re.fullmatch(r'/commits/([^/]+)/check-runs', rest)
            if m:
                return self.reply(200, {'check_runs': [c for c in repo.check_runs if c['head_sha'] == m[1]]})
            m = re.fullmatch(r'/commits/([^/]+)/statuses', rest)
            if m:
                newest_first = [s for s in reversed(repo.statuses.get(m[1], []))
                                if s['id'] < gh.lag_from.get(m[1], s['id'] + 1)]
                return self.reply(200, page(newest_first, query))
            m = re.fullmatch(r'/commits/([^/]+)/status', rest)
            if m:
                latest = {}
                for s in repo.statuses.get(m[1], []):
                    latest[s['context']] = s
                states = {s['state'] for s in latest.values()}
                return self.reply(200, {'statuses': list(latest.values()), 'total_count': len(latest),
                                        'state': 'failure' if states & {'failure', 'error'}
                                        else 'pending' if 'pending' in states or not states else 'success'})
            if rest == '/commits' and getattr(repo, 'empty', False):
                return self.reply(409, {'message': 'Git Repository is empty.'})
            if rest == '/events':
                return self.reply(200, page(repo.events, query))
            if rest == '/commits':
                return self.reply(200, page([{'sha': x, 'commit': {'committer': {'date': repo.committed(x)}}}
                                             for x in repo.lagging or [repo.main_sha] + repo.main_history], query))
            m = re.fullmatch(r'/commits/([^/]+)', rest)
            if m and getattr(repo, 'empty', False):
                return self.reply(409, {'message': 'Git Repository is empty.'})
            if m:
                sha = repo.main_sha if m[1] == 'main' else m[1]
                return self.reply(200, {'sha': sha, 'commit': {'committer': {'date': repo.committed(sha)}}, 'files': []})
            if rest == '/check-runs' and method == 'POST':
                with gh.lock:
                    repo.check_runs.append(dict(body, id=len(repo.check_runs) + 1))
                return self.reply(201, {'id': len(repo.check_runs)})
            m = re.fullmatch(r'/statuses/([0-9a-f]+)', rest)
            if m and method == 'POST':
                if gh.before_post:
                    gh.before_post(repo.full_name, m[1], body)
                gh.status(repo.full_name, m[1], body['context'], body['state'], body['description'], login,
                          body.get('target_url') or '')
                with gh.lock:
                    gh.posted.append((asked, m[1], body))
                if gh.after_post:
                    gh.after_post(repo.full_name, m[1], body)
                return self.reply(201, {})
            return self.reply(404, {'message': 'Not Found'})

        def do_GET(self):
            self.handle_any('GET')

        def do_POST(self):
            self.handle_any('POST')

    return Handler


class Kube:
    def __init__(self):
        self.lock = threading.Lock()
        self.reset()

    def reset(self):
        self.workflows = {}   # (namespace, name) -> Workflow
        self.created = []     # (namespace, Workflow) accepted
        self.refused = []     # (namespace, Workflow, reason)
        self.fail_create = False  # True: every Workflow create is answered 500
        self.patched = []     # (namespace, name, merge patch) of each Workflow PATCH
        self.deleted = []     # (namespace, name) of each Workflow deleted
        self.configmaps = {}  # (namespace, name) -> data; only these are answered


def kube_handler(kube):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, body=None):
            data = json.dumps(body if body is not None else {}).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def handle_any(self, method):
            if self.headers.get('Authorization') != 'Bearer ' + SA_TOKEN:
                return self.reply(401, {'message': 'Unauthorized'})
            url = urlsplit(self.path)
            length = int(self.headers.get('Content-Length') or 0)
            raw = self.rfile.read(length) if length else b''
            # repo-ci's create-vm-run POSTs its vm run as YAML (#969).
            if raw and 'yaml' in (self.headers.get('Content-Type') or ''):
                import yaml
                body = yaml.safe_load(raw)
            else:
                body = json.loads(raw) if raw else None
            # A ConfigMap the test put in place: read it, or merge-patch its data
            # (a null value drops the key), as the API server does.
            cm = re.fullmatch(r'/api/v1/namespaces/([^/]+)/configmaps/([^/]+)', url.path)
            if cm:
                with kube.lock:
                    key = (cm[1], cm[2])
                    if key not in kube.configmaps:
                        return self.reply(404, {'message': f'configmaps "{cm[2]}" not found'})
                    if method == 'PATCH':
                        for k, v in ((body or {}).get('data') or {}).items():
                            if v is None:
                                kube.configmaps[key].pop(k, None)
                            else:
                                kube.configmaps[key][k] = v
                    elif method != 'GET':
                        return self.reply(405, {'message': 'method not allowed'})
                    return self.reply(200, {'metadata': {'name': cm[2], 'namespace': cm[1]},
                                            'data': dict(kube.configmaps[key])})
            m = re.fullmatch(r'/apis/argoproj.io/v1alpha1/namespaces/([^/]+)/workflows(?:/([^/]+))?', url.path)
            if not m:
                return self.reply(404, {'message': 'not found'})
            ns, name = m[1], m[2]
            with kube.lock:
                if name is None and method == 'GET':
                    items = [{'metadata': w['metadata']} for (n, _), w in kube.workflows.items() if n == ns]
                    return self.reply(200, {'items': items})
                if name is None and method == 'POST':
                    if kube.fail_create:
                        return self.reply(500, {'message': 'etcdserver: request timed out'})
                    given = body.get('metadata', {}).get('namespace')
                    if given is not None and given != ns:
                        reason = 'the namespace of the provided object does not match the namespace sent on the request'
                        kube.refused.append((ns, body, reason))
                        return self.reply(400, {'message': reason})
                    if (ns, body['metadata']['name']) in kube.workflows:
                        reason = f'workflows.argoproj.io "{body["metadata"]["name"]}" already exists'
                        kube.refused.append((ns, body, reason))
                        return self.reply(409, {'reason': 'AlreadyExists', 'message': reason})
                    body['metadata']['namespace'] = ns
                    body['metadata'].setdefault('uid', 'uid-' + body['metadata']['name'])
                    body['metadata'].setdefault('resourceVersion', '1')
                    kube.workflows[(ns, body['metadata']['name'])] = body
                    kube.created.append((ns, body))
                    return self.reply(201, body)
                if (ns, name) not in kube.workflows:
                    return self.reply(404, {'message': f'workflows "{name}" not found'})
                if method == 'GET':
                    return self.reply(200, kube.workflows[(ns, name)])
                if method == 'DELETE':
                    # Preconditions as the API server reads them: a uid or
                    # resourceVersion that no longer matches is a 409.
                    meta = kube.workflows[(ns, name)].get('metadata', {})
                    for k, v in ((body or {}).get('preconditions') or {}).items():
                        if meta.get(k) != v:
                            return self.reply(409, {'reason': 'Conflict', 'message': f'precondition failed: {k}'})
                    del kube.workflows[(ns, name)]
                    kube.deleted.append((ns, name))
                    return self.reply(200, {})
                if method == 'PATCH':
                    # Kept, and the patch's spec merged in, so a test can read
                    # what was changed (raise_runs: the priority).
                    kube.patched.append((ns, name, body))
                    w = kube.workflows[(ns, name)]
                    w.setdefault('spec', {}).update((body or {}).get('spec') or {})
                    return self.reply(200, w)
            return self.reply(405, {'message': 'method not allowed'})

        def do_GET(self):
            self.handle_any('GET')

        def do_POST(self):
            self.handle_any('POST')

        def do_DELETE(self):
            self.handle_any('DELETE')

        def do_PATCH(self):
            self.handle_any('PATCH')

    return Handler


def serve(handler, port, certfile=None, keyfile=None):
    server = ThreadingHTTPServer(('127.0.0.1', port), handler)
    if certfile:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(certfile, keyfile)
        server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class RunRecord:
    """A stub Run Record: keeps the events posted and answers the per-head read from `heads`."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.events = []
        self.heads = {}    # (repo, pr, head) -> the read API's Entries
        self.refuse = False
        self.delay = 0     # seconds each call takes
        self.answer = None # how many calls to answer before every call after is refused
        self.calls = 0



def record_handler(rec):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def gone(self):
            # Down part way through a poll: the first `answer` calls work.
            rec.calls += 1
            return rec.answer is not None and rec.calls > rec.answer

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            time.sleep(rec.delay)
            if rec.refuse or self.gone():
                return self.reply(503, {})
            rec.events.append(body)
            self.reply(201, {'status': 'recorded'})

        def do_GET(self):
            time.sleep(rec.delay)
            if self.gone():
                return self.reply(503, {})
            if urlsplit(self.path).path == '/healthz':
                # The poller asks once a poll whether the service answers.
                return self.reply(200, {'status': 'ok'})
            q = parse_qs(urlsplit(self.path).query)
            key = (q['repo'][0], int(q['pr'][0]), q['head'][0])
            self.reply(200, {'repo': key[0], 'pr': key[1], 'head': key[2], 'seen': None, 'entries': rec.heads.get(key, []),
                                   'merge_gate': {'passed': False, 'counting': []} if key in rec.heads else None})
    return Handler
