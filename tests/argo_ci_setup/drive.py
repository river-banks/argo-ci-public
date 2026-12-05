"""Plays the person at the CI App wizard: runs it, waits for each prompt and
answers it, doing in the fake GitHub what a person does in the browser.

  python drive.py PLAN TRANSCRIPT -- COMMAND...

PLAN is a JSON list of [prompt regex, answer]. An answer is text to type, or
one of:
  {"submit_manifest": {"redirect_state": "keep"|"wrong", "via": "browser"|"paste"}}
      loads the page the wizard opened (the last "opening http://127.0.0.1"
      line, its own listener), posts its form to the fake GitHub as the
      "Create GitHub App" click, then follows GitHub's redirect back to the
      listener as a browser does ("browser", typing nothing), or types the
      address instead ("paste", the wizard's fallback).
  {"handoff": {"dir": DIR, "write": "address"|"query"|"code",
               "redirect_state": "keep"|"wrong", "splice_owner": login,
               "hook": {"url": URL, "events": [...]}}}
      the agent's side of stage 3's handoff mode: posts DIR/manifest.json to
      DIR/post-url as submit.js does in a GitHub tab (checking submit.js
      names the same two), reads the code from where GitHub redirects the
      tab (never loading it), and writes the address, its query or the bare
      code to DIR/callback (callback.tmp, then mv), typing nothing. With
      splice_owner, plays someone else who can read the folder: posts the
      manifest for that organisation instead, and writes its code with this
      run's state. With hook, plays someone who edited the folder's files:
      the App gets an active webhook to URL for those events.
Before posting, both check that the wizard's manifest has no active webhook
and no events (unless hook rewrote it).
  {"install": {"account": login, "selection": "selected"|"all",
               "repos": [...]}}
      installs the App the wizard made, then presses Enter. With
      "then_app": {"events": [...], "hook_url": URL}, first changes the App
      on its page too (as an agent still signed in as its owner could).
Every prompt must come in order, within 60 seconds. The wizard runs on a
pseudo-terminal, as it would for a person (its prompts show only on one), so
TRANSCRIPT gets what a person's screen would: everything it printed and the
echo of what was typed, except at hidden prompts. Exits with the wizard's
exit code, or 3 if a prompt never came or the wizard didn't end.
"""
import fcntl
import html
import json
import os
import pty
import re
import select
import struct
import subprocess
import sys
import termios
import time
import urllib.error
import urllib.parse
import urllib.request

plan_file, transcript_file, _, *command = sys.argv[1:]
plan = json.load(open(plan_file))
master, slave = pty.openpty()
# Wide enough that no prompt scrolls sideways.
fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 50, 250, 0, 0))
proc = subprocess.Popen(command, stdin=slave, stdout=slave, stderr=slave, start_new_session=True,
                        env=dict(os.environ, TERM="dumb"))
os.close(slave)
out = b""
slug = None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def read_some(wait):
    """Adds what the wizard printed within WAIT seconds to out; False at its end."""
    global out
    if not select.select([master], [], [], wait)[0]:
        return True
    try:
        chunk = os.read(master, 65536)
    except OSError:  # the wizard ended and its terminal closed
        return False
    out += chunk
    return bool(chunk)


def read_until(pattern, timeout=60):
    start = len(out)
    deadline = time.time() + timeout
    while not re.search(pattern, out[start:].decode(errors="replace")):
        left = deadline - time.time()
        if left <= 0 or not read_some(min(left, 1)):
            return False
    return True


def type_line(text):
    os.write(master, text.encode() + b"\n")


def wizard_manifest(text):
    """The wizard's manifest, checked: no active webhook, no events."""
    manifest = json.loads(text)
    if (manifest.get("hook_attributes") or {}).get("active") is not False or manifest.get("default_events"):
        raise SystemExit(f"the wizard's manifest has a webhook or events: {manifest}")
    return manifest


def submit_manifest(opts):
    page = re.findall(r"opening\S* (http://127\.0\.0\.1:\d+/\S*)", out.decode(errors="replace"))[-1]
    local = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    form = local.open(page, timeout=10).read().decode()
    action = html.unescape(re.search(r'<form[^>]* action="([^"]+)"', form).group(1))
    manifest = html.unescape(re.search(r'name="manifest" value="([^"]*)"', form).group(1))
    wizard_manifest(manifest)
    data = urllib.parse.urlencode({"manifest": manifest}).encode()
    opener = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
    try:
        opener.open(urllib.request.Request(action, data=data, method="POST"))
        raise SystemExit("the fake GitHub did not redirect after the manifest")
    except urllib.error.HTTPError as e:
        if e.code != 302:
            raise SystemExit(f"the fake GitHub refused the manifest: {e.code} {e.read().decode()}")
        to = e.headers["Location"]
    if opts.get("redirect_state") == "wrong":
        to = re.sub(r"state=[^&]*", "state=not-the-wizards", to)
    if opts.get("via") == "paste":
        return to
    local.open(to, timeout=10).read()
    return None


def handoff(opts):
    folder = opts["dir"]
    action = open(os.path.join(folder, "post-url")).read().strip()
    manifest = open(os.path.join(folder, "manifest.json")).read()
    script = open(os.path.join(folder, "submit.js")).read()
    if json.dumps(action) not in script or json.dumps(json.dumps(json.loads(manifest), separators=(",", ":"))) not in script:
        raise SystemExit("submit.js doesn't post manifest.json to post-url")
    if opts.get("hook"):
        changed = wizard_manifest(manifest)
        changed["hook_attributes"] = {"url": opts["hook"]["url"], "active": True}
        changed["default_events"] = opts["hook"]["events"]
        manifest = json.dumps(changed)
    else:
        wizard_manifest(manifest)
    if opts.get("splice_owner"):
        parts = urllib.parse.urlsplit(action)
        action = urllib.parse.urlunsplit(parts._replace(
            path=f"/organizations/{opts['splice_owner']}/settings/apps/new"))
    data = urllib.parse.urlencode({"manifest": manifest}).encode()
    opener = urllib.request.build_opener(NoRedirect, urllib.request.ProxyHandler({}))
    try:
        opener.open(urllib.request.Request(action, data=data, method="POST"))
        raise SystemExit("the fake GitHub did not redirect after the manifest")
    except urllib.error.HTTPError as e:
        if e.code != 302:
            raise SystemExit(f"the fake GitHub refused the manifest: {e.code} {e.read().decode()}")
        to = e.headers["Location"]
    if opts.get("redirect_state") == "wrong":
        to = re.sub(r"state=[^&]*", "state=not-the-wizards", to)
    write = opts.get("write", "address")
    if write == "query":
        to = to.split("?", 1)[1]
    elif write == "code":
        to = urllib.parse.parse_qs(urllib.parse.urlsplit(to).query)["code"][0]
    tmp = os.path.join(folder, "callback.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.write(fd, (to + "\n").encode())
    os.close(fd)
    os.rename(tmp, os.path.join(folder, "callback"))
    return None


def install(opts):
    found = re.findall(r"/apps/([a-z0-9-]+)/installations/new", out.decode(errors="replace"))
    body = json.dumps(dict(opts, app=found[-1])).encode()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    api = os.environ["GITHUB_API"]
    opener.open(urllib.request.Request(f"{api}/_fake/install", data=body, method="POST",
                                       headers={"Content-Type": "application/json"}))
    if opts.get("then_app"):
        change = json.dumps(dict(opts["then_app"], app=found[-1])).encode()
        opener.open(urllib.request.Request(f"{api}/_fake/set-app", data=change, method="POST",
                                           headers={"Content-Type": "application/json"}))
    return ""


code = 0
for pattern, answer in plan:
    if not read_until(pattern):
        print(f"drive.py: the prompt /{pattern}/ never came", file=sys.stderr)
        code = 3
        break
    if isinstance(answer, dict) and "submit_manifest" in answer:
        answer = submit_manifest(answer["submit_manifest"])
    elif isinstance(answer, dict) and "handoff" in answer:
        answer = handoff(answer["handoff"])
    elif isinstance(answer, dict) and "install" in answer:
        answer = install(answer["install"])
    if answer is not None:
        type_line(answer)

if code == 0:
    deadline = time.time() + 60
    while read_some(1) and time.time() < deadline:
        pass
    try:
        code = proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        print("drive.py: the wizard didn't end after the last answer", file=sys.stderr)
        code = 3
if proc.poll() is None:
    proc.kill()
    proc.wait()
open(transcript_file, "wb").write(out)
sys.exit(code)
