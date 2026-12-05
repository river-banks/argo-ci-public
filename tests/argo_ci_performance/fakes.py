"""A fake Prometheus, for the Performance Review test.

Answers /api/v1/query with the vectors a test scripted for a metric name,
this week or last (a query with `offset 7d`). A query for a metric the test
never scripted gets an empty vector, as Prometheus gives for a signal nothing
serves yet. A test can also script one query's exact text (exact()), which
wins over any metric name it contains. A metric scripted with `by` answers
only the queries that group by exactly those labels, so a section can script
a per-repo reading and a pooled one of the same metric apart. Every query is
recorded, so a test can check the Review only reads.
"""
import base64
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

# The series the Review's sections read (queries.json entries with a
# "section"), as Prometheus names them. Both routes serve Time to Feedback
# from the push and the attempts with the same labels (engine/docs/logs.md,
# "One ruler for both routes").
TTF_PUSH = 'argo_workflows_ci_time_to_feedback_from_push_seconds_bucket'
TTF_PUSH_COUNT = 'argo_workflows_ci_time_to_feedback_from_push_seconds_count'
ATTEMPTS = 'argo_workflows_ci_check_attempts_total'
FLAKY_RUNS = 'argo_workflows_ci_flaky_runs_total'


class Prometheus:
    def __init__(self):
        self.answers = {}   # (metric name, last week?[, by]) -> [(labels, value)]
        self.exacts = {}    # a query's whole text -> [(labels, value)]
        self.queries = []   # (method, query)
        self.times = []     # the `time` of each query
        self.down = False
        self.failing = set()  # text: any query containing it gets a 503

    def week(self, metric, now=None, prev=None, by=None):
        """Script a metric's series: lists of (labels, value). With by (such as
        'le, repo'), only for queries that sum by exactly those labels."""
        group = () if by is None else (by,)
        if now is not None:
            self.answers[(metric, False, *group)] = now
        if prev is not None:
            self.answers[(metric, True, *group)] = prev

    def exact(self, query, series):
        """Script the answer to one query, by its whole text: a list of (labels, value)."""
        self.exacts[query] = series

    def vector(self, query):
        if query in self.exacts:
            return [{'metric': labels, 'value': [0, str(v)]} for labels, v in self.exacts[query]]
        last_week = bool(re.search(r'offset 7d', query))
        # A metric scripted for this grouping wins over one scripted for any.
        for grouped in (True, False):
            for (metric, prev, *by), series in self.answers.items():
                if bool(by) == grouped and metric in query and prev == last_week \
                        and (not by or f'by ({by[0]})' in query):
                    return [{'metric': labels, 'value': [0, str(v)]} for labels, v in series]
        return []

    def serve(self):
        prom = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                parts = urlsplit(self.path)
                query = parse_qs(parts.query).get('query', [''])[0]
                prom.queries.append(('GET', query))
                prom.times.append(parse_qs(parts.query).get('time', [''])[0])
                if prom.down or parts.path != '/api/v1/query' \
                        or any(text in query for text in prom.failing):
                    self.send_response(503)
                    self.end_headers()
                    return
                body = json.dumps({'status': 'success', 'data': {
                    'resultType': 'vector', 'result': prom.vector(query)}}).encode()
                self.send_response(200)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f'http://127.0.0.1:{self.server.server_address[1]}'

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class GitHub:
    """A fake GitHub API, over plain HTTP (GITHUB_API points at it).

    Knows the App's way in (a JWT, an installation, then an installation
    token) and records the permissions each token was asked for. Serves the
    Config Repo's issues, files (contents API) and pull requests, and records
    every write, so a test can check the job writes nothing else.
    """

    def __init__(self, repo='octo-org/config'):
        self.repo = repo
        self.installed = {repo}
        self.issues = []        # newest last
        self.files = {}         # path -> {'content': text, 'sha': str}
        self.pulls = []         # pull requests as GitHub lists them
        self.writes = []        # (method, path, body)
        self.token_requests = []
        self.fail = set()       # paths answered with 500
        self._sha = 0

    def new_sha(self):
        self._sha += 1
        return f'sha{self._sha}'

    def serve(self):
        gh = self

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
                url = urlsplit(self.path)
                path, query = url.path, parse_qs(url.query)
                auth = self.headers.get('Authorization', '')
                token = auth[len('Bearer '):] if auth.startswith('Bearer ') else ''
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length)) if length else None
                if path in gh.fail:
                    return self.reply(500, {'message': 'Server Error'})
                repo = gh.repo
                if path == f'/repos/{repo}/installation':
                    return self.reply(200, {'id': 7}) if token.count('.') == 2 \
                        else self.reply(401, {'message': 'Bad credentials'})
                if path == '/app/installations/7/access_tokens' and method == 'POST':
                    gh.token_requests.append(body)
                    return self.reply(201, {'token': 'ghs_installation'})
                if token != 'ghs_installation':
                    return self.reply(401, {'message': 'Bad credentials'})
                if method != 'GET':
                    gh.writes.append((method, path, body))
                if path == f'/repos/{repo}/issues' and method == 'GET':
                    items = [i for i in reversed(gh.issues)]
                    return self.reply(200, items[:int(query.get('per_page', ['30'])[0])])
                if path == f'/repos/{repo}/issues' and method == 'POST':
                    issue = {'number': len(gh.issues) + 1, 'title': body['title'], 'body': body['body'],
                             'labels': [{'name': n} for n in body.get('labels', [])], 'state': 'open'}
                    gh.issues.append(issue)
                    return self.reply(201, issue)
                if path == f'/repos/{repo}/pulls' and method == 'GET':
                    return self.reply(200, gh.pulls)
                prefix = f'/repos/{repo}/contents/'
                if path.startswith(prefix):
                    name = path[len(prefix):]
                    if method == 'GET':
                        if name in gh.files:
                            f = gh.files[name]
                            return self.reply(200, {'type': 'file', 'path': name, 'sha': f['sha'],
                                                    'content': base64.b64encode(f['content'].encode()).decode()})
                        listing = [{'type': 'file', 'name': p[len(name) + 1:], 'path': p, 'sha': f['sha']}
                                   for p, f in sorted(gh.files.items())
                                   if p.startswith(name + '/') and '/' not in p[len(name) + 1:]]
                        return self.reply(200, listing) if listing else self.reply(404, {'message': 'Not Found'})
                    if method == 'PUT':
                        old = gh.files.get(name)
                        if old and body.get('sha') != old['sha']:
                            return self.reply(409, {'message': f'{name} does not match {body.get("sha")}'})
                        gh.files[name] = {'content': base64.b64decode(body['content']).decode(),
                                          'sha': gh.new_sha()}
                        return self.reply(200 if old else 201, {'content': {'path': name}})
                return self.reply(404, {'message': 'Not Found'})

            def do_GET(self):
                self.handle_any('GET')

            def do_POST(self):
                self.handle_any('POST')

            def do_PUT(self):
                self.handle_any('PUT')

            def do_PATCH(self):
                self.handle_any('PATCH')

            def do_DELETE(self):
                self.handle_any('DELETE')

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f'http://127.0.0.1:{self.server.server_address[1]}'

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class Grafana:
    """A fake Grafana annotations API: records the annotations posted and
    answers a search for them by tag, as the real one does."""

    def __init__(self):
        self.annotations = []
        self.posts = []

    def serve(self):
        g = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def reply(self, code, body):
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def authed(self):
                return self.headers.get('Authorization') == 'Bearer grafana-token'

            def do_GET(self):
                url = urlsplit(self.path)
                if not self.authed():
                    return self.reply(401, {'message': 'Unauthorized'})
                tags = parse_qs(url.query).get('tags', [])
                found = [a for a in g.annotations if set(tags) <= set(a['tags'])]
                self.reply(200, found)

            def do_POST(self):
                if not self.authed():
                    return self.reply(401, {'message': 'Unauthorized'})
                length = int(self.headers.get('Content-Length') or 0)
                body = json.loads(self.rfile.read(length))
                g.posts.append(body)
                g.annotations.append(body)
                self.reply(200, {'id': len(g.annotations)})

        self.server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f'http://127.0.0.1:{self.server.server_address[1]}'

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
