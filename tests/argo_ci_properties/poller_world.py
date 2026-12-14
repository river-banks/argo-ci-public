"""github-poller's find step, run for real from property tests.

tests/argo_ci_poller runs the same script in a container as root (port 443,
/github-app, /ci-checks, an /etc/hosts entry). Here nothing needs root: the
fake GitHub, Kubernetes and Run Record (tests/argo_ci_poller/fakes.py) listen
on localhost on free ports, and the script's hard-coded paths (/github-app,
/ci-checks, /ci-limits, /ci-scripts, /tmp, the service account folder and
the API address) are pointed at a temp folder, as test_janitor_props does for
the janitor. Each poll() is one find step on the Engine from props.ROOT, so
the ledger can run it on the code from before a fix.

The world (world()) is a few repos the CI App sees, each with Checks, a PR
head and a main head; a property changes it (labels, statuses, runs, limits)
and reads back what reached GitHub and Kubernetes."""
import hashlib
import importlib.util
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import props

sys.path.insert(0, str(props.HERE.parent / 'argo_ci_poller'))
import fakes  # noqa: E402

_spec = importlib.util.spec_from_file_location('poller_harness', props.HERE.parent / 'argo_ci_poller/test_poller.py')
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)

NS = 'argo-ci'
TMP = Path(tempfile.mkdtemp(prefix='poller-props-'))
SA = TMP / 'sa'
gh = fakes.GitHub()
kube = fakes.Kube()
record = fakes.RunRecord()
PORTS = {}
REPOS = ['acme/app', 'acme/web', 'acme/docs']
PULLHOST1 = {'login': '', 'repos': '', 'grace': '120', 'pull_only': ''}
_up = False


def free_port():
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        return s.getsockname()[1]


def up():
    """Start the fakes once, on free ports, with a certificate for localhost."""
    global _up
    if _up:
        return
    SA.mkdir(parents=True, exist_ok=True)
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-keyout', str(TMP / 'kube.key'), '-out', str(SA / 'ca.crt'), '-subj', '/CN=localhost',
                    '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1'], check=True, capture_output=True)
    subprocess.run(['openssl', 'genrsa', '-out', str(TMP / 'app.pem'), '2048'], check=True, capture_output=True)
    (SA / 'token').write_text(fakes.SA_TOKEN)
    (SA / 'namespace').write_text(NS)
    PORTS.update(github=free_port(), kube=free_port(), record=free_port())
    fakes.serve(fakes.github_handler(gh), PORTS['github'])
    fakes.serve(fakes.record_handler(record), PORTS['record'])
    fakes.serve(fakes.kube_handler(kube), PORTS['kube'], str(SA / 'ca.crt'), str(TMP / 'kube.key'))
    _up = True


def down():
    # The fake service account token and App key: never leave them behind,
    # nor the empty key folder test_poller.py makes as it is loaded.
    shutil.rmtree(TMP, ignore_errors=True)
    shutil.rmtree(P.keys, ignore_errors=True)


def sha(repo, kind):
    return hashlib.sha1(f'{repo} {kind}'.encode()).hexdigest()


def run_name(repo, commit):
    return P.run_name(repo, commit)


def point(text):
    """The script's hard-coded paths and API address, moved into TMP (one pass,
    so a path already moved is never moved again: TMP is under /tmp)."""
    moves = {'/github-app': f'{TMP}/github-app', '/ci-checks': f'{TMP}/ci-checks',
             '/ci-limits': f'{TMP}/ci-limits', '/ci-scripts': f'{TMP}/ci-scripts', '/tmp/': f'{TMP}/tmp/',
             'https://kubernetes.default.svc': f'https://localhost:{PORTS["kube"]}',
             '/var/run/secrets/kubernetes.io/serviceaccount': str(SA)}
    # Not inside a longer path or name; after "-" too, as in ${X:-/tmp/y}.
    pattern = '|'.join(r'(?<!\w|[.}/])' + re.escape(k) + (r'\b' if k[-1].isalnum() else '') for k in moves)
    return re.sub(pattern, lambda m: moves[m[0]], text)


def world(repos=REPOS):
    """repos, seen by the App (one installation per owner), each with a Check, a PR head
    (pull/7) and a main head. No start bound, pull-host-1's direct route off."""
    up()
    gh.reset()
    kube.reset()
    record.reset()
    PULLHOST1.update(login='', repos='', grace='120', pull_only='')
    P.RECORD.update(send='0', url='')
    shutil.rmtree(TMP / 'tmp', ignore_errors=True)
    (TMP / 'tmp').mkdir()
    for r in repos:
        gh.add_repo(fakes.Repo(r, sha(r, 'pr'), sha(r, 'main')))
    owners = sorted({r.split('/')[0] for r in repos})
    gh.installations = {11 + i: {'account': o, 'repos': [r for r in repos if r.split('/')[0] == o]}
                        for i, o in enumerate(owners)}
    gh.user_repos = list(repos)
    app = TMP / 'github-app'
    shutil.rmtree(app, ignore_errors=True)
    app.mkdir()
    (app / 'app-id').write_text('4242')
    shutil.copy(TMP / 'app.pem', app / 'private-key')
    checks = TMP / 'ci-checks'
    shutil.rmtree(checks, ignore_errors=True)
    checks.mkdir()
    for r in repos:
        owner, name = r.split('/')
        (checks / f'{owner}.{name}.lint.sh').write_text('# argo-ci lane: plain\ntrue\n')
    shutil.rmtree(TMP / 'ci-limits', ignore_errors=True)
    scripts = TMP / 'ci-scripts'
    shutil.rmtree(scripts, ignore_errors=True)
    scripts.mkdir()
    for key, text in props.docs(props.engine('scripts.yaml'))[0]['data'].items():
        (scripts / key).write_text(point(text))


def start_bound(cap, repo=None, made=(), minutes_ago=10):
    """ci-limits run-starts-per-hour = cap, and one finished run of repo for
    each name in made, created minutes_ago."""
    (TMP / 'ci-limits').mkdir(exist_ok=True)
    (TMP / 'ci-limits/run-starts-per-hour').write_text(str(cap))
    at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - minutes_ago * 60))
    for x in made:
        name = run_name(repo, sha(repo, x))
        kube.workflows[NS, name] = {'metadata': {
            'name': name, 'resourceVersion': '1', 'creationTimestamp': at,
            'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'workflows.argoproj.io/phase': 'Succeeded',
                       'workflows.argoproj.io/completed': 'true'}}}


def find_template():
    doc = props.docs(props.engine('github-poller.yaml'))[0]
    spec = doc['spec']['workflowSpec']
    return spec, next(t for t in spec['templates'] if t['name'] == 'find')


def poll():
    """One find step. Returns (the commits it would start, its log). A find
    step that fails raises RuntimeError: a crash proves nothing."""
    spec, t = find_template()
    params = {p['name']: str(p.get('value', '')) for p in spec['arguments']['parameters']}
    P.PULLHOST1.update(PULLHOST1)
    env = {}
    for e in t['script'].get('env', []):
        m = re.fullmatch(r'\{\{workflow\.parameters\.([\w-]+)\}\}', str(e.get('value', '')))
        env[e['name']] = P.fill(params[m[1]] if m else str(e.get('value', '')), '')
    source = re.sub(r'^.*\bapk add\b.*$', ':', t['script']['source'], flags=re.M)
    source = point(P.fill(source, NS))
    for o in t.get('outputs', {}).get('parameters', []):
        Path(point(o['valueFrom']['path'])).unlink(missing_ok=True)
    r = subprocess.run(props.shells()[0], input=source, text=True, capture_output=True, timeout=600,
                       env={'PATH': os.environ['PATH'], 'HOME': str(TMP), 'TMPDIR': str(TMP / 'tmp'),
                            'GITHUB_API': f'http://127.0.0.1:{PORTS["github"]}', 'RECORD_RETRY_DELAY': '0',
                            'GH_PERMS_DIR': str(TMP / 'tmp/gh-perms'), **env})
    if r.returncode != 0:
        raise RuntimeError(f'find exited {r.returncode}:\n{r.stderr[-4000:]}')
    return json.loads(r.stdout.strip().splitlines()[-1]), r.stderr


def posted(repo, context='argo-ci/all'):
    """[(sha, state, description, target_url)] CI posted on repo, in order."""
    return [(x, b['state'], b.get('description', ''), b.get('target_url') or '')
            for r, x, b in gh.posted if r.lower() == repo.lower() and b.get('context') == context]


def link(name, uid):
    """A Status's target_url for run NAME with this uid, as CI posts it."""
    return f'{P.ARGO_UI}/workflows/{NS}/{name}?uid={uid}'


def add_run(repo, commit, name, phase, annotations=None, **labels):
    """A run of repo at commit, as Kubernetes keeps it: completed once its
    phase is final, uid uid-NAME."""
    labels = {'app.kubernetes.io/part-of': 'argo-ci', 'workflows.argoproj.io/phase': phase, **labels}
    if phase in ('Succeeded', 'Failed', 'Error'):
        labels['workflows.argoproj.io/completed'] = 'true'
    kube.workflows[NS, name] = {
        'metadata': {'name': name, 'namespace': NS, 'uid': 'uid-' + name, 'resourceVersion': '7',
                     'creationTimestamp': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 1800)),
                     'labels': labels, 'annotations': dict(annotations or {})},
        'spec': {'arguments': {'parameters': [{'name': 'repo', 'value': repo}, {'name': 'sha', 'value': commit},
                                              {'name': 'ref', 'value': 'pull/7'}]}}}


def apply_patches():
    """The metadata of each Workflow PATCH the poll made, merged in (the fake
    keeps only spec), as the API server would before the next poll."""
    for ns, name, body in kube.patched:
        w = kube.workflows.get((ns, name))
        if w is not None:
            w['metadata'].setdefault('annotations', {}).update(((body or {}).get('metadata') or {}).get('annotations') or {})
    kube.patched.clear()
