"""github-poller: a run whose PR was closed is cleaned up, never on a
partial read of GitHub, a PR labelled ci-priority after its run was made
has that run raised to the Urgent Tier, the default branch's older
runs are superseded like a PR's so its newest commit starts at once, and
a run Argo refused before any step ran is deleted so it starts again."""
import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import tempfile
import unittest
import yaml

import github_sh_fake

ROOT = Path(__file__).resolve().parents[1]


REPO = 'org/app'
SHA = 'a' * 40
NAME = 'ci-org-app-' + SHA[:12]
MAIN = 'ci-org-app-' + 'b' * 12
LOG = []
POSTS = []    # (sha, state, context, description, link) of each Status posted
STOPPED = []  # the Stopped Outcomes find counted


def key(ref):
    return hashlib.sha1(f'{REPO} {ref}'.encode()).hexdigest()


def fake(argv):
    """The fake curl (Kubernetes) and gh_api (GitHub)."""
    state_path = Path(os.environ['FAKE_STATE'])
    state = json.loads(state_path.read_text())
    kind, args = argv[0], argv[1:]
    out = None
    if kind == 'gh':
        method, path = args[0], args[1]
        if path.startswith(f'/repos/{REPO}/pulls'):
            if state.get('pulls_fail'):
                sys.exit(22)
            out = state['pulls']
        elif path == f'/repos/{REPO}':
            out = {'default_branch': 'main'}
        elif path.startswith(f'/repos/{REPO}/commits/main'):
            out = {'sha': 'b' * 40}
        else:
            out = {'statuses': []}
        print(json.dumps(out), end='')
        return
    method, url, data, out_file, write_out = 'GET', None, None, None, None
    i = 0
    while i < len(args):
        a = args[i]
        if a == '-X':
            method = args[i + 1]; i += 1
        elif a == '-d':
            data = json.loads(args[i + 1]); i += 1
        elif a == '-o':
            out_file = args[i + 1]; i += 1
        elif a == '-w':
            write_out = args[i + 1]; i += 1
        elif a in ('-H', '--cacert'):
            i += 1
        elif a.startswith('https://'):
            url = a
        i += 1

    def answer(body, code=200):
        # dep_curl (engine/watch/dep-reason.sh) runs curl -sS ... -o FILE
        # -w '%{http_code}': the body goes to FILE, the HTTP status to stdout,
        # and curl exits 0 on any status. Without -w, the old -f behaviour.
        if write_out is None:
            if code >= 400:
                sys.exit(22)
            print(body, end='')
            return
        if out_file is not None:
            Path(out_file).write_text(body)
        else:
            print(body, end='')
        print(write_out.replace('%{http_code}', str(code)), end='')
    name = url.split('/workflows')[-1].lstrip('/').split('?')[0]
    state['requests'].append({'method': method, 'name': name, 'data': data})
    state_path.write_text(json.dumps(state))
    if method == 'GET' and not name:
        answer(json.dumps({'items': [{'metadata': r['metadata']} for r in state['runs']]}))
    elif method == 'GET':
        run = next((r for r in state['runs'] if r['metadata']['name'] == name), None)
        if run is None:
            answer(json.dumps({'kind': 'Status', 'code': 404, 'reason': 'NotFound'}), 404)
            return
        # moved: started since the list (new resourceVersion, Running).
        # requeued: rewritten by Argo since the list but still waiting.
        if name in state.get('moved', []):
            run = {**run, 'metadata': {**run['metadata'], 'resourceVersion': '8'}, 'status': {'phase': 'Running'}}
        elif name in state.get('requeued', []):
            run = {**run, 'metadata': {**run['metadata'], 'resourceVersion': '8'}}
        answer(json.dumps(run))
    else:
        answer('{}')


def run_meta(name, ref, priority=1, phase=None, sha=None, **labels):
    l = {'argo-ci/head': key(ref), **labels}
    if phase:
        l['workflows.argoproj.io/phase'] = phase
    arguments = [{'name': 'repo', 'value': REPO}, {'name': 'ref', 'value': ref}]
    if sha:
        arguments.append({'name': 'sha', 'value': sha})
    return {'metadata': {'name': name, 'resourceVersion': '7', 'uid': name + '-uid', 'labels': l},
            'spec': {'priority': priority, 'arguments': {'parameters': arguments}}}


def poll(state):
    import yaml
    source = yaml.safe_load((ROOT / 'engine/github-poller.yaml').read_text())
    source = next(t for t in source['spec']['workflowSpec']['templates'] if t['name'] == 'find')['script']['source']
    for var, value in [('CI_NAMESPACE', 'argo-ci'), ('ARGO_UI', 'https://ui')]:
        source = source.replace('$(' + var + ')', value)
    state = {'requests': [], **state}
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        (d / 'state.json').write_text(json.dumps(state))
        sa = d / 'sa'
        sa.mkdir()
        for n in ['namespace', 'token', 'ca.crt']:
            (sa / n).write_text('argo-ci')
        invoke = shlex.quote(sys.executable) + ' ' + shlex.quote(str(Path(__file__).resolve()))
        (d / 'github.sh').write_text(github_sh_fake.library(invoke + ' --fake gh "$@"', real=('run_tier_spec', 'raise_runs', 'ci_repo')))
        # The real record.sh: with RECORD_SEND unset, record_event sends nothing.
        (d / 'record.sh').write_text(yaml.safe_load(github_sh_fake.SCRIPTS.read_text())['data']['record.sh'])
        (d / 'curl').write_text('#!/bin/sh\nexec ' + invoke + ' --fake kube "$@"\n')
        (d / 'curl').chmod(0o700)
        source = source.replace('apk add --no-cache -q curl jq openssl >/dev/null', ':')
        source = source.replace('. /ci-scripts/github.sh', '. ' + shlex.quote(str(d / 'github.sh')))
        source = source.replace('. /ci-scripts/record.sh', '. ' + shlex.quote(str(d / 'record.sh')))
        source = source.replace('. /ci-scripts/dep-reason.sh', '. ' + shlex.quote(str(ROOT / 'engine/watch/dep-reason.sh')))
        source = source.replace('sa=/var/run/secrets/kubernetes.io/serviceaccount', 'sa=' + shlex.quote(str(sa)))
        POSTS[:] = []
        result = subprocess.run(['sh'], input=source, text=True, capture_output=True, timeout=60,
            env={**os.environ, 'PATH': f'{d}{os.pathsep}{os.environ["PATH"]}', 'FAKE_STATE': str(d / 'state.json'),
                 **github_sh_fake.env(d / 'posts', repos=state.get('repos', REPO), statuses=state.get('statuses', '[]'),
                                      found=state.get('found', 0), post_fails=state.get('post_fails'),
                                      priority=1, main_priority=9),
                 'FAST_LABEL': 'ci-priority', 'FAST_PATHS': '', 'STALE_PR_DAYS': '30',
                 'TIER_URGENT': '10', 'TIER_CI_MAIN': '9', 'TIER_NORMAL': '1'})
        assert result.returncode == 0, result.stderr
        LOG[:] = [result.stderr]
        POSTS[:] = [[x['sha'], x['state'], x['context'], x['description'], x['link']]
                    for x in github_sh_fake.read_posts(d / 'posts')]
        STOPPED[:] = json.loads(Path('/tmp/stopped').read_text())
        # The runs find makes itself (#1265) are judged in tests/argo_ci_poller;
        # here only what it does to existing runs.
        return [r for r in json.loads((d / 'state.json').read_text())['requests']
                if r['method'] != 'GET' and not (r['method'] == 'POST' and r['name'] == '')]


def pr(number, sha=SHA, labels=()):
    # updated_at: just now, so the poller's stale-PR cut ($STALE_PR_DAYS)
    # keeps the PR.
    now = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    return {'number': number, 'head': {'sha': sha, 'repo': {'full_name': REPO}},
            'labels': [{'name': x} for x in labels], 'updated_at': now}


class OrphanTests(unittest.TestCase):
    def test_queued_run_of_closed_pr_is_deleted_and_started_one_stopped(self):
        writes = poll({'pulls': [], 'runs': [
            run_meta('ci-org-app-old', 'pull/173'),
            run_meta('ci-org-app-old2-vm', 'pull/173', phase='Running', **{'argo-ci/parent': 'x'})]})
        self.assertEqual(writes, [
            {'method': 'DELETE', 'name': 'ci-org-app-old', 'data': {'preconditions': {'resourceVersion': '7'}}},
            {'method': 'PATCH', 'name': 'ci-org-app-old2-vm',
             'data': {'metadata': {'labels': {'argo-ci/stopped': 'true'}, 'annotations': {'argo-ci/stop-reason': 'pr-closed'}},
                      'spec': {'shutdown': 'Stop'}}}])

    def test_no_orphans_while_a_watched_repo_cannot_be_seen(self):
        writes = poll({'found': 2, 'pulls': [], 'runs': [run_meta('ci-org-app-old', 'pull/173')]})
        self.assertEqual(writes, [])

    def test_stopped_queued_orphan_is_still_deleted_and_stopped_started_one_left(self):
        writes = poll({'pulls': [], 'runs': [
            run_meta('ci-org-app-q', 'pull/173', **{'argo-ci/stopped': 'true'}),
            run_meta('ci-org-app-r', 'pull/173', phase='Running', **{'argo-ci/stopped': 'true'})]})
        self.assertEqual(writes, [{'method': 'DELETE', 'name': 'ci-org-app-q',
                                   'data': {'preconditions': {'resourceVersion': '7'}}}])

    def test_pr_head_pushed_to_the_default_branch_keeps_its_run(self):
        # Fast-forward: main's head is the closed PR's head, whose run has
        # the PR's key.
        main_sha = 'b' * 40
        name = 'ci-org-app-' + main_sha[:12]
        writes = poll({'pulls': [], 'statuses': '[{"context":"argo-ci/x"}]', 'runs': [
            run_meta(name, 'pull/7', phase='Running'),
            run_meta(name + '-vm', 'pull/7', **{'argo-ci/parent': name})]})
        self.assertEqual(writes, [])

    def test_open_pr_default_branch_skip_and_hand_runs_are_kept(self):
        skip = run_meta('ci-org-app-skip', 'pull/9')
        skip['metadata']['annotations'] = {'argo-ci/janitor': 'skip'}
        hand = run_meta('hand', 'pull/9')
        hand['metadata']['labels']['argo-ci/head'] = ''
        writes = poll({'pulls': [pr(5)], 'statuses': '[{"context":"argo-ci/x"}]', 'runs': [
            run_meta(NAME, 'pull/5'), run_meta(MAIN, 'main', phase='Running'), skip, hand,
            run_meta('ci-org-app-done', 'pull/9', **{'workflows.argoproj.io/completed': 'true'})]})
        self.assertEqual(writes, [])

    def test_nothing_is_an_orphan_when_github_cant_be_read_in_full(self):
        for state in [{'pulls_fail': True, 'pulls': []}, {'pulls': [pr(n, sha=f'{n:040d}') for n in range(100)]},
                      {'pulls': [], 'repos': ' '}]:
            with self.subTest(full=len(state['pulls'])):
                state['runs'] = [run_meta('ci-org-app-old', 'pull/173')]
                state['statuses'] = '[{"context":"argo-ci/x"}]'
                writes = poll(state)
                self.assertEqual([w for w in writes if w['name'] == 'ci-org-app-old'], [])


class DefaultBranchTests(unittest.TestCase):
    STOP = {'metadata': {'labels': {'argo-ci/stopped': 'true'}, 'annotations': {'argo-ci/stop-reason': 'newer-commit'}},
            'spec': {'shutdown': 'Stop'}}

    def test_older_main_runs_are_superseded_and_newest_starts(self):
        # 16 Oct 2026: main's older vm runs, kept and waiting for a VM at
        # priority 2, held main's newest commit back for hours.
        writes = poll({'pulls': [], 'runs': [
            run_meta('ci-org-app-q', 'main', priority=0),
            run_meta('ci-org-app-r', 'main', phase='Running'),
            run_meta('ci-org-app-r-vm', 'main', priority=2, phase='Running', **{'argo-ci/parent': 'ci-org-app-r'}),
            run_meta('ci-org-app-p-vm', 'main', priority=2, **{'argo-ci/parent': 'ci-org-app-p'})]})
        self.assertEqual(writes, [
            {'method': 'DELETE', 'name': 'ci-org-app-q', 'data': {'preconditions': {'resourceVersion': '7'}}},
            {'method': 'PATCH', 'name': 'ci-org-app-r', 'data': self.STOP},
            {'method': 'PATCH', 'name': 'ci-org-app-r-vm', 'data': self.STOP},
            {'method': 'DELETE', 'name': 'ci-org-app-p-vm', 'data': {'preconditions': {'resourceVersion': '7'}}}])
        self.assertIn(f'start {MAIN} for {REPO} main', LOG[0])

    def test_newest_main_runs_own_vm_run_is_left_alone(self):
        writes = poll({'pulls': [], 'statuses': '[{"context":"argo-ci/x"}]', 'runs': [
            run_meta(MAIN, 'main', priority=9, **{'workflows.argoproj.io/completed': 'true'}),
            run_meta(MAIN + '-vm', 'main', priority=9, phase='Running', **{'argo-ci/parent': MAIN})]})
        self.assertEqual(writes, [])


class FailedAtSubmitTests(unittest.TestCase):
    """A run Argo refused before any step ran posted nothing, and its name
    blocked a new one: it is deleted so the next poll starts the commit
    (17 Oct 2026: eight PR heads stuck after an outage)."""

    def failed(self, age, pods=False, phase='Failed', completed='true'):
        r = run_meta(NAME, 'pull/5', phase=phase, **{'workflows.argoproj.io/completed': completed})
        ts = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=age)
        r['metadata']['creationTimestamp'] = ts.strftime('%Y-%m-%dT%H:%M:%SZ')
        r['status'] = {'phase': 'Failed', 'message': 'invalid spec: templates.main not found',
                       'nodes': {'n': {'type': 'Pod'}} if pods else {}}
        return r

    def test_refused_run_is_deleted_once_it_is_ten_minutes_old(self):
        writes = poll({'pulls': [pr(5)], 'runs': [self.failed(700)]})
        self.assertEqual([w for w in writes if w['name'] == NAME], [
            {'method': 'DELETE', 'name': NAME, 'data': {'preconditions': {'uid': NAME + '-uid', 'resourceVersion': '7'}}}])
        self.assertIn('failed before any step ran (invalid spec', LOG[0])

    def test_errored_run_is_deleted_too(self):
        writes = poll({'pulls': [pr(5)], 'runs': [self.failed(700, phase='Error')]})
        self.assertEqual([w['method'] for w in writes if w['name'] == NAME], ['DELETE'])

    def test_young_refused_run_or_one_that_ran_a_step_is_left(self):
        compressed = self.failed(700)
        compressed['status']['compressedNodes'] = 'H4sI'
        skipped = self.failed(700)
        skipped['metadata']['annotations'] = {'argo-ci/janitor': 'skip'}
        for case, run in [('young', self.failed(60)), ('pods', self.failed(700, pods=True)),
                          ('compressed', compressed), ('skip', skipped),
                          ('running', self.failed(700, phase='Running', completed='false'))]:
            with self.subTest(case=case):
                writes = poll({'pulls': [pr(5)], 'runs': [run]})
                self.assertEqual([w for w in writes if w['name'] == NAME], [])


OLD = 'c' * 40
OLD_NAME = 'ci-org-app-' + OLD[:12]
UI = 'https://ui/workflows/argo-ci/'


def pending(context, name, id_):
    return {'context': context, 'state': 'pending', 'id': id_, 'target_url': UI + name}


class WaitingRunTests(unittest.TestCase):
    """ADR 0014: a waiting run CI no longer needs is deleted, after its
    Statuses are ended as its exit handler would have."""
    STATUSES = json.dumps([pending('argo-ci/all', OLD_NAME, 1), pending('argo-ci/lint', OLD_NAME, 2),
                           pending('argo-ci/unit', 'ci-other-run', 3)])

    def superseded(self, **extra):
        return {'pulls': [pr(5)], 'statuses': self.STATUSES,
                'runs': [run_meta(OLD_NAME, 'pull/5', sha=OLD), *extra.pop('runs', [])], **extra}

    def test_waiting_run_ends_with_stopped_statuses_then_is_deleted_and_counted(self):
        writes = poll(self.superseded())
        self.assertEqual(POSTS, [
            [OLD, 'error', 'argo-ci/lint', 'Did not finish. Stopped before it finished (newer commit)', UI + NAME],
            [OLD, 'error', 'argo-ci/all', 'Stopped before it finished (newer commit)', UI + NAME]])
        self.assertIn({'method': 'DELETE', 'name': OLD_NAME, 'data': {'preconditions': {'resourceVersion': '7'}}}, writes)
        self.assertEqual(STOPPED, [{'repo': REPO, 'lane': 'plain', 'branch': 'pr'}])

    def test_statuses_linked_with_the_runs_uid_are_ended_too(self):
        # repo-ci's own Statuses link to <run>?uid=<uid>.
        statuses = json.dumps([{**pending('argo-ci/lint', OLD_NAME, 2), 'target_url': UI + OLD_NAME + '?uid=abc'},
                               {**pending('argo-ci/unit', OLD_NAME + '-x', 3)}])
        poll(self.superseded(statuses=statuses))
        self.assertEqual([p[2] for p in POSTS], ['argo-ci/lint', 'argo-ci/all'])

    def test_running_run_is_stopped_not_deleted_and_posts_nothing(self):
        state = self.superseded()
        state['runs'][0] = run_meta(OLD_NAME, 'pull/5', phase='Running', sha=OLD)
        writes = poll(state)
        self.assertEqual([w for w in writes if w['name'] == OLD_NAME],
                         [{'method': 'PATCH', 'name': OLD_NAME,
                           'data': {'metadata': {'labels': {'argo-ci/stopped': 'true'},
                                                 'annotations': {'argo-ci/stop-reason': 'newer-commit'}},
                                    'spec': {'shutdown': 'Stop'}}}])
        self.assertEqual([p for p in POSTS if p[0] == OLD], [])
        self.assertEqual(STOPPED, [])

    def test_run_that_started_since_the_list_is_left_for_the_next_poll(self):
        writes = poll(self.superseded(moved=[OLD_NAME]))
        self.assertEqual([p for p in POSTS if p[0] == OLD], [])
        self.assertEqual([w for w in writes if w['method'] == 'DELETE'], [])
        self.assertEqual(STOPPED, [])

    def test_queued_run_rewritten_since_the_list_is_cleared_with_its_new_version(self):
        # #1052: Argo rewrites a waiting run's status, so the first delete's
        # resourceVersion is stale. Read again and still queued, it is ended
        # and deleted with the new one, not stopped (and later "hung").
        writes = poll(self.superseded(requeued=[OLD_NAME]))
        self.assertEqual([p[2:4] for p in POSTS if p[0] == OLD], [
            ['argo-ci/lint', 'Did not finish. Stopped before it finished (newer commit)'],
            ['argo-ci/all', 'Stopped before it finished (newer commit)']])
        self.assertEqual([w for w in writes if w['method'] == 'DELETE'],
                         [{'method': 'DELETE', 'name': OLD_NAME, 'data': {'preconditions': {'resourceVersion': '8'}}}])
        self.assertEqual([w for w in writes if w['method'] == 'PATCH' and w['name'] == OLD_NAME], [])

    def test_vm_run_ends_only_the_statuses_of_its_own_checks(self):
        vm = run_meta(OLD_NAME + '-vm', 'pull/5', sha=OLD, **{'argo-ci/parent': OLD_NAME})
        vm['spec']['arguments']['parameters'].append({'name': 'checks', 'value': json.dumps([{'name': 'vmtest'}])})
        state = self.superseded(runs=[vm], statuses=json.dumps(
            [pending('argo-ci/lint', OLD_NAME, 2), pending('argo-ci/vmtest', OLD_NAME, 3)]))
        del state['runs'][0]
        poll(state)
        self.assertEqual([p[2:4] for p in POSTS], [
            ['argo-ci/vmtest', 'Did not finish. Stopped before it finished (newer commit)'],
            ['argo-ci/all', 'Stopped before it finished (newer commit)']])
        self.assertEqual(STOPPED, [{'repo': REPO, 'lane': 'vm', 'branch': 'pr'}])

    def test_orphan_waiting_run_of_a_closed_pr_is_ended_the_same_way(self):
        poll({'pulls': [], 'statuses': self.STATUSES, 'runs': [run_meta(OLD_NAME, 'pull/173', sha=OLD)]})
        self.assertEqual([p[2:4] for p in POSTS], [
            ['argo-ci/lint', 'Did not finish. Stopped before it finished (PR closed or branch gone)'],
            ['argo-ci/all', 'Stopped before it finished (PR closed or branch gone)']])
        self.assertEqual(STOPPED, [{'repo': REPO, 'lane': 'plain', 'branch': 'pr'}])

    def test_run_ci_janitor_marked_is_ended_and_deleted(self):
        # A run told to stop that never left the queue (a hand stop, or a
        # Stop Argo ignored): ci-janitor marks it argo-ci/clear.
        # #1052: it is ended with the reason it was told to stop; "cleared
        # as hung" only when ci-janitor stopped it for its age.
        for marks, why in [({}, 'told to stop while still queued'),
                           ({'argo-ci/janitor-stopped': '1'}, 'cleared as hung'),
                           ({'argo-ci/preempted': '1'}, 'stopped for an Urgent run'),
                           ({'argo-ci/stop-reason': 'newer-commit'}, 'newer commit'),
                           ({'argo-ci/stop-reason': 'pr-closed'}, 'PR closed or branch gone')]:
            with self.subTest(why=why):
                STOPPED[:] = []
                marked = run_meta(NAME, 'pull/5', sha=SHA)
                marked['metadata']['annotations'] = {'argo-ci/clear': '1792000000', **marks}
                writes = poll({'pulls': [pr(5)], 'statuses': json.dumps([pending('argo-ci/all', NAME, 1)]), 'runs': [marked]})
                self.assertEqual([p[2:4] for p in POSTS], [['argo-ci/all', f'Stopped before it finished ({why})']])
                self.assertEqual([(w['method'], w['name']) for w in writes if w['method'] == 'DELETE'], [('DELETE', NAME)])
                self.assertEqual(STOPPED, [{'repo': REPO, 'lane': 'plain', 'branch': 'pr'}])

    def test_status_that_cannot_be_posted_leaves_the_run_for_the_next_poll(self):
        writes = poll(self.superseded(post_fails=True))
        self.assertEqual([w for w in writes if w['method'] == 'DELETE'], [])
        self.assertEqual(STOPPED, [])


class TerminatedRunTests(unittest.TestCase):
    """#1114, 12b637a on #1103: ci-janitor stopped a vm run for an Urgent
    run, then terminated it with no live pod. Terminate runs no exit
    handler, and the parent had Succeeded, so argo-ci/all and the vm run's
    checks stayed pending for good. ci-janitor marks such a run
    argo-ci/close-statuses; once it has ended, the poll closes them."""
    VM = NAME + '-vm'
    WHY = 'Stopped before it finished (stopped for an Urgent run)'

    def state(self, completed=True, marks=None, all_description='Checks done; the rest is left to the vm run'):
        labels = {'argo-ci/parent': NAME}
        if completed:
            labels['workflows.argoproj.io/completed'] = 'true'
        vm = run_meta(self.VM, 'pull/5', sha=SHA, phase='Failed' if completed else 'Running', **labels)
        vm['metadata']['annotations'] = {'argo-ci/preempted': '1792083600', 'argo-ci/janitor-stopped': '1792083600',
                                         'argo-ci/orphan-since': '1792083691', 'argo-ci/close-statuses': '1792083991',
                                         **(marks or {})}
        vm['spec']['arguments']['parameters'] += [
            {'name': 'checks', 'value': json.dumps([{'name': 'vmtest'}])},
            {'name': 'sandbox', 'value': json.dumps([{'name': 'sandy', 'lane': 'sandbox'}])}]
        parent = run_meta(NAME, 'pull/5', phase='Succeeded', sha=SHA, **{'workflows.argoproj.io/completed': 'true'})
        statuses = [
            {**pending('argo-ci/all', NAME, 5), 'description': all_description},
            {**pending('argo-ci/sandy', self.VM, 4), 'description': 'Waiting for the Sandbox Lane (vm run started)'},
            {**pending('argo-ci/vmtest', self.VM, 3), 'state': 'success', 'description': 'Passed'},
            {**pending('argo-ci/lint', NAME, 2), 'state': 'success', 'description': 'Passed'}]
        return {'pulls': [pr(5)], 'statuses': json.dumps(statuses), 'runs': [parent, vm]}

    def test_terminated_preempted_vm_run_has_its_statuses_closed_and_is_kept(self):
        writes = poll(self.state())
        self.assertEqual([p[1:] for p in POSTS], [
            ['error', 'argo-ci/sandy', 'Did not finish. ' + self.WHY, UI + self.VM],
            ['error', 'argo-ci/all', self.WHY, UI + self.VM]])
        self.assertEqual([w['method'] for w in writes if w['name'] == self.VM], ['PATCH'])
        patch = [w for w in writes if w['name'] == self.VM][0]['data']
        self.assertEqual(set(patch['metadata']['annotations']), {'argo-ci/statuses-closed'})
        # Tied to the run it read, so a re-run of the same name is not marked.
        self.assertEqual((patch['metadata']['uid'], patch['metadata']['resourceVersion']), (self.VM + '-uid', '7'))
        self.assertEqual([w for w in writes if w['method'] == 'DELETE'], [])
        self.assertIn(f'closed {self.VM}', LOG[0])

    def test_closed_once(self):
        poll(self.state(marks={'argo-ci/statuses-closed': '1792084000'}))
        self.assertEqual(POSTS, [])

    def test_left_until_the_run_has_ended(self):
        writes = poll(self.state(completed=False))
        self.assertEqual(POSTS, [])
        self.assertEqual([w for w in writes if w['name'] == self.VM], [])

    def test_left_while_the_parent_still_runs(self):
        # ci-janitor stops one run at a time: the vm run can be terminated
        # while its parent still runs and may still post.
        state = self.state()
        state['runs'][0] = run_meta(NAME, 'pull/5', phase='Running', sha=SHA)
        writes = poll(state)
        self.assertEqual(POSTS, [])
        self.assertEqual([w for w in writes if w['name'] == self.VM], [])

    def test_a_terminated_parent_waits_for_its_live_vm_run(self):
        # ci-janitor can preempt a parent while its vm run goes on.
        state = self.state()
        parent = state['runs'][0]
        parent['metadata']['annotations'] = {'argo-ci/preempted': '1', 'argo-ci/close-statuses': '2'}
        parent['metadata']['labels']['workflows.argoproj.io/phase'] = 'Failed'
        vm = run_meta(self.VM, 'pull/5', phase='Running', sha=SHA, **{'argo-ci/parent': NAME})
        state['runs'] = [parent, vm]
        writes = poll(state)
        self.assertEqual(POSTS, [])
        self.assertEqual([w for w in writes if w['name'] == NAME], [])
        # Once the vm run has ended (and is not marked itself), it is closed.
        vm['metadata']['labels']['workflows.argoproj.io/completed'] = 'true'
        poll(state)
        self.assertEqual([p[2] for p in POSTS], ['argo-ci/all'])

    def test_a_gone_parent_does_not_hold_it(self):
        state = self.state()
        del state['runs'][0]
        poll(state)
        self.assertEqual([p[2] for p in POSTS], ['argo-ci/sandy', 'argo-ci/all'])

    def test_a_newer_runs_status_of_the_same_name_is_left(self):
        state = self.state()
        statuses = json.loads(state['statuses'])
        statuses[1]['target_url'] = UI + self.VM + '?uid=a-newer-run'
        statuses.append({**pending('argo-ci/vm2', self.VM, 6), 'target_url': UI + self.VM + '?uid=' + self.VM + '-uid'})
        state['statuses'] = json.dumps(statuses)
        poll(state)
        self.assertEqual([p[2] for p in POSTS], ['argo-ci/vm2', 'argo-ci/all'])

    def test_a_re_runs_argo_ci_all_is_left(self):
        poll(self.state(all_description='Re-run asked in comment 123'))
        self.assertEqual([p[2] for p in POSTS], ['argo-ci/sandy'])

    def test_a_status_that_cannot_be_posted_leaves_the_mark_for_the_next_poll(self):
        state = self.state()
        state['post_fails'] = True
        writes = poll(state)
        self.assertEqual([w for w in writes if w['name'] == self.VM], [])


class LostVmRunTests(unittest.TestCase):
    """#1123, 8d5255f on owner/app#894: the parent Succeeded and
    left argo-ci/all and its vm checks ("Waiting to run in platform") to its
    vm run; ci-janitor stopped that vm run for an Urgent run, terminated it,
    and deleted it (rule 1b) before it ever ended. ci-janitor marks the
    parent as it deletes it (argo-ci/preempted, argo-ci/close-statuses and
    argo-ci/vm-lost, the vm run's uid): the poll closes them."""
    VM = NAME + '-vm'
    WHY = 'Stopped before it finished (stopped for an Urgent run)'

    def state(self, vm=None, marks=None):
        parent = run_meta(NAME, 'pull/5', phase='Succeeded', sha=SHA, **{'workflows.argoproj.io/completed': 'true'})
        parent['metadata']['annotations'] = {'argo-ci/preempted': '1792083600', 'argo-ci/close-statuses': '1792083600',
                                             'argo-ci/vm-lost': 'lost-vm-uid', **(marks or {})}
        mine = '?uid=' + NAME + '-uid'
        statuses = [
            {**pending('argo-ci/all', NAME + mine, 6), 'description': 'Waiting for the other argo-ci checks'},
            {**pending('argo-ci/sandy', NAME + mine, 5), 'description': 'Waiting to run in platform'},
            {**pending('argo-ci/vmtest', self.VM + '?uid=lost-vm-uid', 4), 'description': 'Running'},
            {**pending('argo-ci/vm2', self.VM + '?uid=a-newer-run', 3), 'description': 'Running'},
            {**pending('argo-ci/lint', NAME + mine, 2), 'state': 'success', 'description': 'Passed'}]
        return {'pulls': [pr(5)], 'statuses': json.dumps(statuses), 'runs': [parent] + ([vm] if vm else [])}

    def test_parent_of_a_deleted_preempted_vm_run_has_its_statuses_closed(self):
        writes = poll(self.state())
        self.assertEqual([p[1:] for p in POSTS], [
            ['error', 'argo-ci/sandy', 'Did not finish. ' + self.WHY, UI + NAME],
            ['error', 'argo-ci/vmtest', 'Did not finish. ' + self.WHY, UI + NAME],
            ['error', 'argo-ci/all', self.WHY, UI + NAME]])
        patch = [w for w in writes if w['name'] == NAME and w['method'] == 'PATCH'][0]['data']
        self.assertEqual(set(patch['metadata']['annotations']), {'argo-ci/statuses-closed'})
        self.assertEqual(patch['metadata']['uid'], NAME + '-uid')
        # Kept: ci-rerun reads its argo-ci/preempted to re-run the commit.
        self.assertEqual([w for w in writes if w['method'] == 'DELETE'], [])
        self.assertIn(f'closed {NAME}', LOG[0])

    def test_closed_once(self):
        poll(self.state(marks={'argo-ci/statuses-closed': '1792084000'}))
        self.assertEqual(POSTS, [])

    def test_left_while_its_vm_run_is_still_there(self):
        # ci-janitor marks the parent just before the delete: a poll in
        # between finds the vm run unfinished, and waits.
        vm = run_meta(self.VM, 'pull/5', phase='Running', sha=SHA, **{'argo-ci/parent': NAME})
        writes = poll(self.state(vm=vm))
        self.assertEqual(POSTS, [])
        self.assertEqual([w for w in writes if w['name'] == NAME], [])

    def test_without_the_vm_runs_uid_its_links_are_left(self):
        state = self.state()
        del state['runs'][0]['metadata']['annotations']['argo-ci/vm-lost']
        poll(state)
        self.assertEqual([p[2] for p in POSTS], ['argo-ci/sandy', 'argo-ci/all'])


class LabelRaiseTests(unittest.TestCase):
    def test_label_added_later_raises_run_and_vm_run(self):
        writes = poll({'pulls': [pr(5, labels=['ci-priority'])], 'statuses': '[{"context":"argo-ci/x"}]',
                       'runs': [run_meta(NAME, 'pull/5'), run_meta(NAME + '-vm', 'pull/5', priority=2, **{'argo-ci/parent': NAME})]})
        self.assertEqual(writes, [
            {'method': 'PATCH', 'name': n, 'data': {'metadata': {'uid': n + '-uid', 'resourceVersion': '7'},
                                                    'spec': {'priority': 10, 'podPriorityClassName': 'argo-ci-urgent'}}}
            for n in (NAME, NAME + '-vm')])

    def test_no_label_already_raised_or_skip_changes_nothing(self):
        for labels, priority, skip in [((), 1, False), (('ci-priority',), 10, False), (('ci-priority',), 1, True)]:
            with self.subTest(labels=labels, skip=skip):
                run = run_meta(NAME, 'pull/5', priority=priority)
                if skip:
                    run['metadata']['annotations'] = {'argo-ci/janitor': 'skip'}
                writes = poll({'pulls': [pr(5, labels=labels)], 'statuses': '[{"context":"argo-ci/x"}]',
                               'runs': [run]})
                self.assertEqual(writes, [])


if __name__ == '__main__':
    if sys.argv[1:2] == ['--fake']:
        fake(sys.argv[2:])
    else:
        unittest.main()
