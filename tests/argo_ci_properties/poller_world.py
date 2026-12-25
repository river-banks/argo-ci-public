"""github-poller's find step, run for real from property tests.

The fake GitHub, Kubernetes and Run Record and the Box they run in (the
script's paths and ports, moved to where any user can have them:
tests/argo_ci_poller/podbox.py) are test_poller.py's own. Each poll() is one
find step on the Engine from props.ROOT, so the ledger can run it on the code
from before a fix.

The world (world()) is a few repos the CI App sees, each with Checks, a PR
head and a main head; a property changes it (labels, statuses, runs, limits)
and reads back what reached GitHub and Kubernetes."""
import importlib.util
import json
import re
import shutil
import sys
import time

import props

sys.path.insert(0, str(props.HERE.parent / 'argo_ci_poller'))
import fakes  # noqa: E402

_spec = importlib.util.spec_from_file_location('poller_harness', props.HERE.parent / 'argo_ci_poller/test_poller.py')
P = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(P)

NS = 'argo-ci'
gh, kube, record = P.gh, P.kube, P.record
sha, run_name, start_bound = P.sha, P.run_name, P.start_bound
REPOS = ['acme/app', 'acme/web', 'acme/docs']
PULLHOST1 = {'login': '', 'repos': '', 'grace': '120', 'pull_only': ''}


def up():
    """Start the fakes and their Box, once."""
    if P.box is None:
        P.setUpModule()


def down():
    P.tearDownModule()


def world(repos=REPOS):
    """repos, seen by the App (one installation per owner), each with a Check, a PR head
    (pull/7) and a main head. No start bound, pull-host-1's direct route off."""
    up()
    gh.reset()
    kube.reset()
    record.reset()
    PULLHOST1.update(login='', repos='', grace='120', pull_only='')
    P.RECORD.update(send='0', url='')
    for r in repos:
        gh.add_repo(fakes.Repo(r, sha(r, 'pr'), sha(r, 'main')))
    owners = sorted({r.split('/')[0] for r in repos})
    gh.installations = {11 + i: {'account': o, 'repos': [r for r in repos if r.split('/')[0] == o]}
                        for i, o in enumerate(owners)}
    gh.user_repos = list(repos)
    shutil.rmtree(P.box.path('/ci-limits'), ignore_errors=True)
    for d in (P.box.tmp, *map(P.box.path, ('/github-app', '/ci-checks', '/ci-scripts'))):
        shutil.rmtree(d, ignore_errors=True)
        d.mkdir()
    P.box.path('/github-app/app-id').write_text('4242')
    shutil.copy(P.box.root / 'app.pem', P.box.path('/github-app/private-key'))
    for r in repos:
        owner, name = r.split('/')
        P.box.path(f'/ci-checks/{owner}.{name}.lint.sh').write_text('# argo-ci lane: plain\ntrue\n')
    for key, text in props.docs(props.engine('scripts.yaml'))[0]['data'].items():
        P.box.path(f'/ci-scripts/{key}').write_text(P.box.point(text))


def find_template():
    doc = props.docs(props.engine('github-poller.yaml'))[0]
    spec = doc['spec']['workflowSpec']
    return spec, next(t for t in spec['templates'] if t['name'] == 'find')


def poll():
    """One find step. Returns (the commits it would start, its log). A find
    step that fails raises RuntimeError: a crash proves nothing."""
    spec, t = find_template()
    params = {p['name']: str(p.get('value', '')) for p in spec['arguments']['parameters']}
    if '/' in params.get('repos', ''):  # an old Engine that lists its own repos
        params['repos'] = ' '.join(gh.user_repos)
    P.PULLHOST1.update(PULLHOST1)
    env = {}
    for e in t['script'].get('env', []):
        m = re.fullmatch(r'\{\{workflow\.parameters\.([\w-]+)\}\}', str(e.get('value', '')))
        env[e['name']] = P.fill(params[m[1]] if m else str(e.get('value', '')), '')
    for o in t.get('outputs', {}).get('parameters', []):
        P.box.path(o['valueFrom']['path']).unlink(missing_ok=True)
    r = P.box.run(P.fill(props.poller_find(), NS),
                  **{'GITHUB_API': f'http://127.0.0.1:{P.GITHUB_PORT}', 'RECORD_RETRY_DELAY': '0', **env})
    if r.returncode != 0:
        raise RuntimeError(f'find exited {r.returncode}:\n{r.stderr[-4000:]}')
    return json.loads(r.stdout.strip().splitlines()[-1]), r.stderr


def rerun():
    """One ci-rerun sweep. Returns its log; one that fails raises RuntimeError."""
    t = next(x for x in props.docs(props.engine('rerun.yaml'))[0]['spec']['workflowSpec']['templates'] if 'script' in x)
    P.PULLHOST1.update(PULLHOST1)
    P.ENGINE = props.engine('rerun.yaml').parent
    r = P.run('rerun.yaml', NS, t['name'])
    if r.returncode != 0:
        raise RuntimeError(f'ci-rerun exited {r.returncode}:\n{r.stderr[-4000:]}')
    return r.stderr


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
