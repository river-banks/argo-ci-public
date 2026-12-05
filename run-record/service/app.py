"""The Run Record service: an HTTP server over Postgres.

  POST /v1/events                                   one event (README.md, "Event contract")
  GET  /v1/entries?repo=<owner/name>&pr=<n>&head=<sha>   the head's Entries and Attempts
  GET  /v1/board?repo=<owner/name>[&days=<n>]       the repo's open pull requests by Band (the Repo Page)
  GET  /v1/repos  and  POST /v1/repos               the Repos and Rings table; the estate job's snapshot
  GET  /healthz                                     liveness; needs no database
  GET  /  and  GET /pane/<file>                     the Pane (README.md, "The Pane"): static files from
                                                    the pane/ folder beside this package, when it exists

Configuration comes from the environment (README.md): DATABASE_URL,
LOG_LINK_TEMPLATE, PORT, PANE_DIR.
"""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import signal
import sys
import threading
from urllib.parse import parse_qs, urlsplit

import psycopg

from api import repos
from api.board import DEFAULT_DAYS, MAX_DAYS, board
from api.entries import head_entries
from service import events
from service.migrate import migrate

MAX_BODY = 64 * 1024
MAX_SNAPSHOT = 4 * 1024 * 1024
# The Pane's files: a static folder served as it is. The Product adds no login;
# an Install puts the service behind its own sign-in.
PANE_TYPES = {'.html': 'text/html; charset=utf-8', '.css': 'text/css; charset=utf-8',
              '.js': 'text/javascript; charset=utf-8', '.json': 'application/json',
              '.svg': 'image/svg+xml', '.png': 'image/png', '.woff2': 'font/woff2', '.txt': 'text/plain; charset=utf-8'}


class Handler(BaseHTTPRequestHandler):
    server_version = 'run-record'

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def route(self, method):
        path = urlsplit(self.path)
        known = {'/healthz': ('GET',), '/v1/entries': ('GET',), '/v1/events': ('POST',), '/v1/board': ('GET',),
                 '/v1/repos': ('GET', 'POST')}
        if path.path == '/' or path.path.startswith('/pane/'):
            if method != 'GET':
                return self.reply(405, {'error': f'{path.path} takes GET'})
            return self.pane(path)
        if path.path not in known:
            return self.reply(404, {'error': 'not found'})
        if method not in known[path.path]:
            return self.reply(405, {'error': f'{path.path} takes {" or ".join(known[path.path])}'})
        handlers = {'/healthz': 'healthz', '/v1/entries': 'entries', '/v1/events': 'event', '/v1/board': 'board',
                    '/v1/repos': 'repos_snapshot' if method == 'POST' else 'repos_table'}
        try:
            getattr(self, handlers[path.path])(path)
        except psycopg.Error as err:
            print(f'database error: {err}', file=sys.stderr, flush=True)
            self.reply(503, {'error': 'database unavailable'})

    def do_GET(self):
        self.route('GET')

    def do_POST(self):
        self.route('POST')

    def healthz(self, path):
        self.reply(200, {'status': 'ok'})

    def pane(self, path):
        """One file of the Pane folder; / is its index.html. Nothing outside the folder is ever read."""
        root = self.server.pane_dir
        name = 'index.html' if path.path == '/' else path.path[len('/pane/'):]
        if root is None or not name or '\x00' in name:
            return self.reply(404, {'error': 'no pane'})
        file = (root / name).resolve()
        if root not in file.parents:
            return self.reply(404, {'error': 'not found'})
        try:
            data = file.read_bytes()
        except (FileNotFoundError, IsADirectoryError, NotADirectoryError, PermissionError):
            return self.reply(404, {'error': 'not found'})
        self.send_response(200)
        self.send_header('Content-Type', PANE_TYPES.get(file.suffix, mimetypes.guess_type(file.name)[0] or 'application/octet-stream'))
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-cache')
        self.end_headers()
        self.wfile.write(data)

    def json_body(self, limit):
        """(True, the request's JSON body), or (False, None) after answering 400 or 413."""
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except ValueError:
            length = -1
        if length < 0:
            self.reply(400, {'error': 'Content-Length must be a whole number'})
        elif length > limit:
            self.reply(413, {'error': 'body too large'})
        else:
            try:
                return True, json.loads(self.rfile.read(length) or b'null')
            except ValueError as err:
                self.reply(400, {'error': str(err)})
        return False, None

    def event(self, path):
        ok, body = self.json_body(MAX_BODY)
        if not ok:
            return
        try:
            event = events.parse(body)
        except events.Invalid as err:
            return self.reply(400, {'error': str(err)})
        with psycopg.connect(self.server.database_url) as conn:
            recorded = events.apply(conn, event)
        self.reply(201 if recorded else 200, {'status': 'recorded' if recorded else 'duplicate'})

    def entries(self, path):
        query = parse_qs(path.query)
        try:
            repo, head = query['repo'][0], query['head'][0]
            pr = int(query['pr'][0])
        except (KeyError, ValueError):
            return self.reply(400, {'error': 'repo, pr (a number) and head are required'})
        with psycopg.connect(self.server.database_url) as conn:
            self.reply(200, head_entries(conn, repo, pr, head, self.server.log_link_template))

    def board(self, path):
        query = parse_qs(path.query)
        try:
            repo = query['repo'][0]
            days = int(query.get('days', [DEFAULT_DAYS])[0])
            if not repo or not 1 <= days <= MAX_DAYS:
                raise ValueError
        except (KeyError, ValueError):
            return self.reply(400, {'error': f'repo is required and days, if given, is a whole number from 1 to {MAX_DAYS}'})
        with psycopg.connect(self.server.database_url) as conn:
            self.reply(200, board(conn, repo, days))

    def repos_table(self, path):
        with psycopg.connect(self.server.database_url) as conn:
            self.reply(200, repos.table(conn))

    def repos_snapshot(self, path):
        ok, body = self.json_body(MAX_SNAPSHOT)
        if not ok:
            return
        try:
            at, rows = repos.parse(body)
        except repos.Invalid as err:
            return self.reply(400, {'error': str(err)})
        with psycopg.connect(self.server.database_url) as conn:
            kept = repos.save(conn, at, rows)
        self.reply(200, {'status': 'recorded' if kept else 'older'})

    def log_message(self, format, *args):
        if self.server.access_log:
            print(f'{self.command} {self.path} {args[1] if len(args) > 1 else ""}', file=sys.stderr, flush=True)


def pane_dir(path=None):
    """The Pane folder to serve: PATH, else pane/ beside this package; None when it does not exist."""
    folder = Path(path) if path else Path(__file__).resolve().parents[1] / 'pane'
    folder = folder.resolve()
    return folder if folder.is_dir() else None


def make_server(database_url, log_link_template='', port=8080, host='127.0.0.1', access_log=True, pane=None):
    """Migrates the database, then returns the server (not yet serving)."""
    migrate(database_url)
    server = ThreadingHTTPServer((host, port), Handler)
    server.database_url, server.log_link_template, server.access_log = database_url, log_link_template, access_log
    server.pane_dir = pane_dir(pane)
    return server


def main():
    server = make_server(os.environ['DATABASE_URL'], os.environ.get('LOG_LINK_TEMPLATE', ''),
                         int(os.environ.get('PORT', '8080')), host='0.0.0.0', pane=os.environ.get('PANE_DIR'))
    signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=server.shutdown).start())
    print(f'run-record listening on {server.server_address[1]}', flush=True)
    server.serve_forever()


if __name__ == '__main__':
    main()
