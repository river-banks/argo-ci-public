"""Stands in for the parts of GitHub's REST API that repo-ci's setup and
github steps call (github.sh in the Engine's scripts.yaml), so they can run
in Docker with no GitHub and no cluster. tests/vault_bootstrap/fake_kube.py
is the prior art.

Statuses are kept in memory, in the order they were posted, each with an
id and the stopgap token's user as its creator, as GitHub does. The test
reads them back with GET /_test/statuses/<sha> and starts afresh with
POST /_test/reset. A pull request's head and merge commit come from
/t/pr.json, which the scenario writes once it has made the repo.

Usage: fake_github.py [port]
"""
import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

LOGIN = "ci-bot"
PR_FILE = "/t/pr.json"
lock = threading.Lock()
statuses = {}  # sha -> [status], oldest first
next_id = [1]


class Handler(BaseHTTPRequestHandler):
    def reply(self, body, code=200):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_POST(self):
        path = urlparse(self.path).path
        if path == "/_test/reset":
            with lock:
                statuses.clear()
            return self.reply({})
        m = re.fullmatch(r"/repos/[^/]+/[^/]+/statuses/([0-9a-f]{40})", path)
        if not m:
            return self.reply({"message": "Not Found"}, 404)
        if self.headers.get("Authorization") != "Bearer test-token":
            return self.reply({"message": "Bad credentials"}, 401)
        s = self.body()
        if s.get("state") not in ("pending", "success", "failure", "error") or not s.get("context"):
            return self.reply({"message": "Validation Failed"}, 422)
        with lock:
            s.update(id=next_id[0], creator={"login": LOGIN})
            next_id[0] += 1
            statuses.setdefault(m.group(1), []).append(s)
        self.reply(s, 201)

    def do_GET(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        if url.path == "/user":
            return self.reply({"login": LOGIN})
        m = re.fullmatch(r"/_test/statuses/([0-9a-f]{40})", url.path)
        if m:
            with lock:
                return self.reply(statuses.get(m.group(1), []))
        m = re.fullmatch(r"/repos/[^/]+/[^/]+/commits/([0-9a-f]{40})/(statuses|status)", url.path)
        if m:
            with lock:
                newest_first = list(reversed(statuses.get(m.group(1), [])))
            if m.group(2) == "status":
                # The combined status: the newest per context.
                seen, combined = set(), []
                for s in newest_first:
                    if s["context"] not in seen:
                        seen.add(s["context"])
                        combined.append(s)
                return self.reply({"state": "pending", "statuses": combined})
            per, page = int(q.get("per_page", ["30"])[0]), int(q.get("page", ["1"])[0])
            return self.reply(newest_first[(page - 1) * per:page * per])
        m = re.fullmatch(r"/repos/[^/]+/[^/]+/pulls/(\d+)", url.path)
        if m:
            with open(PR_FILE) as f:
                pr = json.load(f)
            return self.reply({"number": int(m.group(1)), "head": {"sha": pr["head"]},
                               "mergeable": True, "merge_commit_sha": pr["merge"]})
        self.reply({"message": "Not Found"}, 404)

    def log_message(self, *args):
        pass


ThreadingHTTPServer(("", int(sys.argv[1]) if len(sys.argv) > 1 else 8080), Handler).serve_forever()
