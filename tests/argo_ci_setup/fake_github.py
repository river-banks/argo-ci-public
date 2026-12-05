"""A fake GitHub for the CI App wizard's test: the web pages and API calls
the wizard and the Engine's github.sh make, and nothing else.

  python fake_github.py PORT STATE_DIR ACCOUNTS

ACCOUNTS is "login:Type:repo,repo login:Type:repo ...". Every key the fake
makes for an App is written to STATE_DIR/keys/<id>.pem, so the test can
grep for it, and every other secret it hands out or is sent (manifest
codes, client secrets, installation tokens, the JWTs it is shown) to
STATE_DIR/secrets.txt, one per line. STATE_DIR/requests.log gets one
"METHOD path" line per request (never a header or body). Logins and repo
names match whatever their case, as on GitHub; answers give them as
ACCOUNTS spells them. Real GitHub shows a confirm page before it makes
an App from a manifest; here the form post is the click.

Test-only routes, under /_fake/:
  POST /_fake/install  {"app": slug, "account": login,
                        "selection": "selected"|"all", "repos": [name, ...]}
                       installs the App, as a person does in the browser.
  POST /_fake/set-app  {"app": slug, "events": [...], "hook_url": URL}:
                       changes the App on its page, as its owner can.
  POST /_fake/new-key  {"app": slug}: "Generate a private key" on the App's
                       page; answers {"path": the new .pem}.
"""
import base64
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT, STATE = int(sys.argv[1]), sys.argv[2]
KEYS = os.path.join(STATE, "keys")
os.makedirs(KEYS, exist_ok=True)
ACCOUNTS = {}  # lower-case login -> {login, type, repos}
for word in sys.argv[3].split():
    login, kind, repos = word.split(":")
    ACCOUNTS[login.lower()] = {"login": login, "type": kind, "repos": repos.split(",")}


def account(login):
    return ACCOUNTS.get((login or "").lower())


def has_repo(names, name):
    return name.lower() in (n.lower() for n in names)


def secret(value):
    """Notes a secret the test must never find in the wizard's output."""
    with open(os.path.join(STATE, "secrets.txt"), "a") as f:
        f.write(value + "\n")
    return value

# The permissions the CI App must ask for: what the wizard's APP_PERMISSIONS
# says (engine/setup/github-app.sh).
WANT = {"contents": "read", "pull_requests": "write", "statuses": "write", "metadata": "read"}
# Permission sets other Apps may ask for, made with APP_PERMISSIONS set: a JSON
# list of objects in FAKE_GITHUB_ALSO_WANT. Anything else is refused.
ALSO_WANT = json.loads(os.environ.get("FAKE_GITHUB_ALSO_WANT") or "[]")
apps = {}           # id -> {slug, owner, public, permissions, pub}
codes = {}          # manifest code -> pending app
installations = {}  # id -> {app, account, selection, repos}
tokens = {}         # installation token -> {installation, repos}
next_id = [1000]


def new_id():
    next_id[0] += 1
    return next_id[0]


def b64url_decode(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def verify_jwt(header):
    """The App a JWT in an Authorization header is signed for, or None."""
    m = re.fullmatch(r"Bearer (\S+)\.(\S+)\.(\S+)", header or "")
    if not m:
        return None
    secret(f"{m.group(1)}.{m.group(2)}.{m.group(3)}")
    try:
        claims = json.loads(b64url_decode(m.group(2)))
        app = apps.get(int(claims["iss"]))
    except (ValueError, KeyError):
        return None
    now = time.time()
    if not app or not claims["iat"] <= now + 60 or not now < claims["exp"] <= now + 660:
        return None
    for key in app["pubs"]:
        with tempfile.NamedTemporaryFile() as sig, tempfile.NamedTemporaryFile("w") as pub:
            sig.write(b64url_decode(m.group(3)))
            sig.flush()
            pub.write(key)
            pub.flush()
            r = subprocess.run(["openssl", "dgst", "-sha256", "-verify", pub.name, "-signature", sig.name],
                               input=f"{m.group(1)}.{m.group(2)}".encode(), capture_output=True)
        if r.returncode == 0:
            return app
    return None


def new_key(path):
    """Makes an RSA key at PATH; returns its public half."""
    subprocess.run(["openssl", "genrsa", "-out", path, "2048"], check=True, capture_output=True)
    return subprocess.run(["openssl", "rsa", "-in", path, "-pubout"], check=True,
                          capture_output=True, text=True).stdout


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body=None, headers=()):
        data = b"" if body is None else json.dumps(body).encode()
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def body(self):
        return self.rfile.read(int(self.headers.get("Content-Length") or 0))

    def route(self, method):
        url = urllib.parse.urlsplit(self.path)
        with open(os.path.join(STATE, "requests.log"), "a") as log:
            # The manifest code is in a path; the log keeps no secret.
            log.write(f"{method} {re.sub(r'^/app-manifests/[^/]+/', '/app-manifests/CODE/', url.path)}\n")
        path, query = url.path, urllib.parse.parse_qs(url.query)
        auth = self.headers.get("Authorization")

        m = re.fullmatch(r"(?:/organizations/([^/]+))?/settings/apps/new", path)
        if method == "POST" and m:
            form = urllib.parse.parse_qs(self.body().decode())
            manifest = json.loads(form["manifest"][0])
            owner = m.group(1) or "octo-user"
            problems = []
            if manifest.get("default_permissions") not in [WANT, *ALSO_WANT]:
                problems.append(f"permissions {manifest.get('default_permissions')}")
            # An active webhook is accepted, as GitHub does: drive.py checks the
            # wizard's own manifest has none, and the wizard checks the App.
            if not manifest.get("name") or not manifest.get("url") or not manifest.get("redirect_url"):
                problems.append("name, url or redirect_url missing")
            if problems:
                return self.reply(422, {"message": "; ".join(problems)})
            code = secrets.token_hex(10)
            codes[secret(code)] = {"manifest": manifest, "owner": account(owner)["login"]}
            to = manifest["redirect_url"] + "?" + urllib.parse.urlencode(
                {"code": code, "state": query.get("state", [""])[0]})
            return self.reply(302, None, [("Location", to)])

        m = re.fullmatch(r"/app-manifests/([^/]+)/conversions", path)
        if method == "POST" and m:
            pending = codes.pop(m.group(1), None)
            if not pending:
                return self.reply(404, {"message": "Not Found"})
            app_id = new_id()
            key = os.path.join(KEYS, f"{app_id}.pem")
            pub = new_key(key)
            pem = open(key).read()
            man = pending["manifest"]
            slug = re.sub(r"[^a-z0-9]+", "-", man["name"].lower()).strip("-")
            apps[app_id] = {"id": app_id, "slug": slug, "owner": pending["owner"],
                            "public": man.get("public", False), "permissions": man["default_permissions"],
                            "events": man.get("default_events", []),
                            "hook_url": (man.get("hook_attributes") or {}).get("url"),
                            "pubs": [pub]}
            return self.reply(201, {"id": app_id, "slug": slug, "name": man["name"],
                                    "owner": {"login": pending["owner"]}, "pem": pem,
                                    "webhook_secret": None, "client_id": f"Iv1.{secrets.token_hex(8)}",
                                    "client_secret": secret(secrets.token_hex(20)),
                                    "permissions": man["default_permissions"],
                                    "events": man.get("default_events", []),
                                    "html_url": f"http://github.example/apps/{slug}"})

        m = re.fullmatch(r"/users/([^/]+)", path)
        if method == "GET" and m:
            acct = account(m.group(1))
            return self.reply(200, {"login": acct["login"], "type": acct["type"]}) if acct \
                else self.reply(404, {"message": "Not Found"})

        if method == "POST" and path == "/_fake/install":
            req = json.loads(self.body())
            app = next((a for a in apps.values() if a["slug"] == req["app"]), None)
            acct = account(req["account"])
            if not app or not acct:
                return self.reply(404, {"message": "no such app or account"})
            if acct["login"] != app["owner"] and not app["public"]:
                return self.reply(403, {"message": "a private App installs only on its owner"})
            repos = acct["repos"] if req["selection"] == "all" else req["repos"]
            iid = new_id()
            installations[iid] = {"app": app["id"], "account": acct["login"],
                                  "selection": req["selection"], "repos": repos}
            return self.reply(201, {"id": iid})

        if method == "POST" and path == "/_fake/set-app":
            req = json.loads(self.body())
            app = next((a for a in apps.values() if a["slug"] == req["app"]), None)
            if not app:
                return self.reply(404, {"message": "no such app"})
            app["events"] = req.get("events", app["events"])
            app["hook_url"] = req.get("hook_url", app["hook_url"])
            return self.reply(200, {})

        if method == "POST" and path == "/_fake/new-key":
            req = json.loads(self.body())
            app = next((a for a in apps.values() if a["slug"] == req["app"]), None)
            if not app:
                return self.reply(404, {"message": "no such app"})
            key = os.path.join(KEYS, f"{app['id']}-{len(app['pubs']) + 1}.pem")
            app["pubs"].append(new_key(key))
            return self.reply(201, {"path": key})

        # From here on: the API, as the App (a JWT) or an installation (a token).
        if path in ("/app", "/app/hook/config", "/app/installations") or path.startswith("/app/installations/") or \
                re.fullmatch(r"/repos/[^/]+/[^/]+/installation", path):
            app = verify_jwt(auth)
            if not app:
                return self.reply(401, {"message": "A JSON web token could not be decoded"})
            if method == "GET" and path == "/app":
                return self.reply(200, {"id": app["id"], "slug": app["slug"],
                                        "owner": {"login": app["owner"]}, "permissions": app["permissions"],
                                        "events": app["events"]})
            if method == "GET" and path == "/app/hook/config":
                if not app["hook_url"]:
                    return self.reply(404, {"message": "Not Found"})
                return self.reply(200, {"url": app["hook_url"], "content_type": "json", "insecure_ssl": "0"})
            mine = {i: v for i, v in installations.items() if v["app"] == app["id"]}
            if method == "GET" and path == "/app/installations":
                return self.reply(200, [{"id": i, "account": {"login": v["account"]},
                                         "repository_selection": v["selection"]} for i, v in mine.items()])
            m = re.fullmatch(r"/repos/([^/]+)/([^/]+)/installation", path)
            if method == "GET" and m:
                for i, v in mine.items():
                    if v["account"].lower() == m.group(1).lower() and has_repo(v["repos"], m.group(2)):
                        return self.reply(200, {"id": i, "account": {"login": v["account"]}})
                return self.reply(404, {"message": "Not Found"})
            m = re.fullmatch(r"/app/installations/(\d+)/access_tokens", path)
            if method == "POST" and m and int(m.group(1)) in mine:
                inst = mine[int(m.group(1))]
                want = (json.loads(self.body() or b"{}") or {}).get("repositories") or inst["repos"]
                if not all(has_repo(inst["repos"], r) for r in want):
                    return self.reply(422, {"message": "repository not in installation"})
                t = secret("ghs_" + secrets.token_hex(18))
                tokens[t] = {"installation": int(m.group(1)), "account": inst["account"], "repos": want}
                return self.reply(201, {"token": t, "expires_at": "2099-01-01T00:00:00Z"})
            return self.reply(404, {"message": "Not Found"})

        tok = tokens.get((auth or "").removeprefix("Bearer ").removeprefix("token "))
        m = re.fullmatch(r"/repos/([^/]+)/([^/]+)", path)
        if method == "GET" and m:
            if tok and tok["account"].lower() == m.group(1).lower() and has_repo(tok["repos"], m.group(2)):
                return self.reply(200, {"full_name": f"{m.group(1)}/{m.group(2)}"})
            return self.reply(404, {"message": "Not Found"})
        if method == "GET" and path == "/installation/repositories" and tok:
            names = [f"{tok['account']}/{r}" for r in tok["repos"]]
            return self.reply(200, {"total_count": len(names),
                                    "repositories": [{"full_name": n} for n in names]})
        if method == "DELETE" and path == "/installation/token" and tok:
            tokens.pop((auth or "").split()[-1], None)
            return self.reply(204)
        return self.reply(404, {"message": "Not Found"})

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_DELETE(self):
        self.route("DELETE")


ThreadingHTTPServer(("127.0.0.1", PORT), Handler).serve_forever()
