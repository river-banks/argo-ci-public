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


REPO = 'owner/media'
SHA = '5e3d06010cec' + 'a' * 28
NAME = 'ci-owner-media-5e3d06010cec'
UID = '37b4914a-ec76-4fa4-b339-dc1810ece89f'
URL = 'https://workflows.example.internal/workflows/argo-ci/' + NAME
# A poll takes about 2 s. This only catches one that never ends: twice in CI
# one took over 30 s and the same poll then passed at once (cause not found).
POLL_TIMEOUT = 120


def fixture():
    return {
        'workflow': {
            'metadata': {'name': NAME, 'namespace': 'argo-ci', 'uid': UID,
                         'resourceVersion': '19', 'annotations': {},
                         'labels': {'workflows.argoproj.io/completed': 'true'}},
            'spec': {'workflowTemplateRef': {'name': 'repo-ci'},
                     'arguments': {'parameters': [{'name': 'repo', 'value': REPO},
                         {'name': 'sha', 'value': SHA}, {'name': 'ref', 'value': 'pull/100'}]}},
            'status': {'phase': 'Failed'}},
        'statuses': [{'id': 1, 'context': 'argo-ci/all', 'state': 'pending',
                      'description': 'Running checks', 'created_at': '2026-10-16T01:00:00Z',
                      'target_url': URL + '?uid=' + UID}],
        'comments': [{'id': 123, 'created_at': '2026-10-16T04:00:00Z',
                      'user': {'login': 'maintainer'},
                      'author_association': 'COLLABORATOR', 'body': '/argo-ci rerun'}],
        'updated': '2026-10-16T04:00:00Z', 'requests': [],
    }


def fake_boundary(kind, args):
    path = Path(os.environ['FAKE_STATE'])
    state = json.loads(path.read_text())
    if kind == 'github':
        _, *args = args
        operation, route = args[0], args[1]
        if operation == 'POST' and route.endswith('/comments'):
            state.setdefault('pr_comments', []).append({'route': route, 'body': json.loads(args[2])['body']})
            result = {}
        elif route.endswith('/pulls?state=open&per_page=100'):
            result = [{'head': {'repo': {'full_name': state.get('head_full_name', REPO)}, 'sha': SHA},
                       'number': 100, 'updated_at': state['updated'],
                       'labels': [{'name': n} for n in state.get('labels', [])]}]
        elif '/issues/comments?' in route:
            # The repo's comments in one list (#34): each names its issue,
            # here the one PR, #100.
            result = [dict(c, issue_url=f'https://api.github.com/repos/{REPO}/issues/100') for c in state['comments']]
        elif '/comments?' in route:
            result = state['comments']
        elif route.endswith('/permission'):
            login = route.split('/')[-2]
            state.setdefault('lookups', []).append(login)
            result = {'permission': state.get('permissions', {}).get(login,
                state.get('permission', 'none') if login == 'maintainer' else 'read')}
        elif '/commits/main' in route:
            result = {'sha': 'f' * 40}
        else:
            result = {'default_branch': 'main'}
        path.write_text(json.dumps(state))
        if result is not None:
            print(json.dumps(result))
        return
    method, output, write_code, data = 'GET', None, False, None
    i = 0
    while i < len(args):
        argument = args[i]
        if argument in ['-X', '-o', '-w', '-d', '--data', '--data-binary', '-H', '--cacert']:
            value = args[i + 1]
            if argument == '-X': method = value
            elif argument == '-o': output = value
            elif argument == '-w': write_code = True
            elif argument in ['-d', '--data', '--data-binary']: data = json.loads(value)
            i += 2
        else:
            i += 1
    if any('/configmaps/' in str(a) for a in args):
        sys.exit(22)  # no poller cache: every read is made
    if any(str(a).endswith('-vm') for a in args):
        # The run's vm run (repo-ci-vm): most of these runs have none.
        vm = state.get('vm')
        code = 404 if vm is None else 200
        if method == 'DELETE' and vm is not None:
            state.setdefault('vm_requests', []).append(method)
            state['vm'] = None
        path.write_text(json.dumps(state))
        if output and output != '/dev/null':
            Path(output).write_text(json.dumps(vm if code == 200 and method == 'GET' else {}))
        elif not output and method == 'GET' and code == 200:
            print(json.dumps(vm), end='')
        if write_code:
            print(str(code), end='')
        if code >= 400 and any('f' in x for x in args if x.startswith('-') and not x.startswith('--')):
            sys.exit(22)
        return
    state['requests'].append({'method': method, 'data': data})
    if method == 'GET':
        state['get_count'] = state.get('get_count', 0) + 1
        override = state.get('get_overrides', {}).get(str(state['get_count']), {})
        if 'metadata' in override:
            state['workflow']['metadata'].update(override['metadata'])
    code = state.get('get_code', 200) if state['workflow'] is not None else 404
    if method == 'GET':
        code = override.get('code', code)
    payload = state['workflow'] or {}
    if method == 'DELETE':
        expected = {'preconditions': {'uid': state['workflow']['metadata']['uid'],
                                     'resourceVersion': state['workflow']['metadata']['resourceVersion']}}
        code = 409 if state.get('delete_conflict') else 200
        if data != expected:
            state['bad_delete'] = data
            code = 409
        state['delete_code'] = code
        if code == 200: state['workflow'] = None
        payload = {}
    elif method == 'POST':
        code, payload = 201, {}
        state['workflow'] = data
    path.write_text(json.dumps(state))
    rendered = json.dumps(payload)
    if output:
        Path(output).write_text(rendered) if output != '/dev/null' else None
    else:
        print(rendered, end='')
    if write_code: print(code, end='')
    if code >= 400 and any('f' in x for x in args if x.startswith('-') and not x.startswith('--')):
        sys.exit(22)


class TerminalRerunTests(unittest.TestCase):
    def run_fixture(self, state, priority='1', start_cap=None):
        import yaml

        manifest = Path(os.environ.get('RERUN_MANIFEST', ROOT / 'engine/rerun.yaml'))
        source = yaml.safe_load(manifest.read_text())['spec']['workflowSpec']['templates'][0]['script']['source']
        # The Engine's kustomize vars, filled as platform's Overlay fills them.
        for var, value in [('CI_NAMESPACE', 'argo-ci'), ('ARGO_UI', 'https://workflows.example.internal')]:
            source = source.replace('$(' + var + ')', value)
        with tempfile.TemporaryDirectory() as directory:
            directory = Path(directory)
            state_path = directory / 'state.json'
            state_path.write_text(json.dumps(state))
            sa = directory / 'sa'
            sa.mkdir()
            for name, value in [('namespace', 'argo-ci'), ('token', 'fixture'), ('ca.crt', 'fixture')]:
                (sa / name).write_text(value)
            invoke = shlex.quote(sys.executable) + ' ' + shlex.quote(str(Path(__file__).resolve()))
            helper = directory / 'github.sh'
            helper.write_text(github_sh_fake.library(invoke + ' --fake github api "$@"'))
            posts = directory / 'posts'
            curl = directory / 'curl'
            curl.write_text('#!/bin/sh\nexec ' + invoke + ' --fake curl "$@"\n')
            curl.chmod(0o700)
            source = source.replace('timeout 60 apk add --no-cache -q curl jq openssl >/dev/null', ':')
            source = source.replace('. /ci-scripts/github.sh', '. ' + shlex.quote(str(helper)))
            source = source.replace('sa=/var/run/secrets/kubernetes.io/serviceaccount', 'sa=' + shlex.quote(str(sa)))
            source = source.replace('/tmp/run.json', str(directory / 'run.json'))
            source = source.replace('/tmp/preempted.json', str(directory / 'preempted.json'))
            source = source.replace('/tmp/vm-parent.json', str(directory / 'vm-parent.json'))
            source = source.replace('/tmp/vm.json', str(directory / 'vm.json'))
            source = source.replace('/tmp/lost-parent.json', str(directory / 'lost-parent.json'))
            source = source.replace('/tmp/unfinished.json', str(directory / 'unfinished.json'))
            limit = directory / 'run-starts-per-hour'
            if start_cap is not None:
                limit.write_text(str(start_cap))
            source = source.replace('/ci-limits/run-starts-per-hour', str(limit))
            try:
                result = subprocess.run(['sh'], input=source, text=True, capture_output=True, timeout=POLL_TIMEOUT,
                    env={**os.environ, 'PATH': str(directory) + os.pathsep + os.environ['PATH'],
                         **github_sh_fake.env(posts, repos=REPO, statuses=json.dumps(state['statuses']),
                             statuses_sha=SHA, priority=priority),
                         'FAKE_STATE': str(state_path), 'DRY_RUN': 'false',
                         'FAST_LABEL': 'ci-priority', 'TIER_URGENT': '10'})
            except subprocess.TimeoutExpired as stuck:
                said = stuck.stderr or b''
                said = said if isinstance(said, str) else said.decode(errors='replace')
                self.fail(f'one ci-rerun poll was still going after {POLL_TIMEOUT} s; it had said:\n{said[-2000:]}')
            self.assertEqual(result.returncode, 0, result.stderr)
            final = json.loads(state_path.read_text())
            final['posted_statuses'] = [{k: x[k] for k in ('repo', 'sha', 'state', 'context', 'description')}
                                        for x in github_sh_fake.read_posts(posts)]
            return final

    def assert_restarted(self, state, description):
        result = self.run_fixture(state)
        writes = [x for x in result['requests'] if x['method'] != 'GET']
        self.assertEqual([x['method'] for x in writes], ['DELETE', 'POST'])
        self.assertEqual(writes[0]['data'], {'preconditions': {'uid': UID, 'resourceVersion': '19'}})
        created = writes[1]['data']
        self.assertEqual(created['metadata']['name'], NAME)
        self.assertEqual(created['spec']['workflowTemplateRef'], {'name': 'repo-ci'})
        self.assertEqual(created['spec']['arguments']['parameters'], [
            {'name': 'repo', 'value': REPO}, {'name': 'sha', 'value': SHA}, {'name': 'ref', 'value': 'pull/100'},
            {'name': 'head', 'value': hashlib.sha1(f'{REPO} pull/100'.encode()).hexdigest()}])
        self.assertEqual(result['posted_statuses'], [{'repo': REPO, 'sha': SHA,
            'state': 'pending', 'context': 'argo-ci/all', 'description': description}])

    def assert_protected(self, state):
        result = self.run_fixture(state)
        self.assertEqual([x for x in result['requests'] if x['method'] != 'GET'], [])
        self.assertEqual(result['posted_statuses'], [])

    def test_queued_status_linked_to_another_run_name_remains_protected(self):
        for link in [URL + 'x', URL + '/', URL + '-vm']:
            with self.subTest(link=link):
                state = fixture()
                state['statuses'][0]['target_url'] = link
                self.assert_protected(state)

    def test_live_run_with_queued_status_linked_without_uid_is_not_restarted(self):
        state = fixture()
        state['statuses'][0]['target_url'] = URL
        state['workflow']['metadata']['labels']['workflows.argoproj.io/completed'] = 'false'
        state['workflow']['spec']['priority'] = 1
        self.assert_protected(state)

    def test_active_unknown_and_successful_runs_remain_protected(self):
        for phase in ['Pending', 'Running', 'Succeeded', '', 'Unknown']:
            with self.subTest(phase=phase):
                state = fixture()
                state['workflow']['status']['phase'] = phase
                self.assert_protected(state)

    def test_unreadable_run_remains_protected(self):
        for code in [403, 500]:
            with self.subTest(code=code):
                state = fixture()
                state['get_code'] = code
                self.assert_protected(state)

    def test_terminal_identity_mismatches_remain_protected(self):
        changes = ['uid', 'template', 'repo', 'sha', 'ref', 'completed', 'skip']
        for change in changes:
            with self.subTest(change=change):
                state = fixture()
                run = state['workflow']
                if change == 'uid': state['statuses'][0]['target_url'] = URL + '?uid=another-run'
                elif change == 'template': run['spec']['workflowTemplateRef']['name'] = 'another-template'
                elif change in ['repo', 'sha', 'ref']:
                    for parameter in run['spec']['arguments']['parameters']:
                        if parameter['name'] == change: parameter['value'] = 'different'
                elif change == 'completed':
                    # A live run at its priority already: the comment re-reads
                    # it (test_comment_on_live_run_raises_its_priority).
                    run['metadata']['labels']['workflows.argoproj.io/completed'] = 'false'
                    run['spec']['priority'] = 1
                else: run['metadata']['annotations']['argo-ci/janitor'] = 'skip'
                self.assert_protected(state)

    def test_new_pending_status_with_no_run_remains_protected(self):
        # The poller posts Queued just before it creates the run.
        now = datetime.datetime.now(datetime.timezone.utc)

        def stamp(seconds):
            return (now - datetime.timedelta(seconds=seconds)).strftime('%Y-%m-%dT%H:%M:%SZ')
        state = fixture()
        state['get_code'] = 404
        state['statuses'][0]['created_at'] = stamp(120)
        state['comments'][0]['created_at'] = state['updated'] = stamp(60)
        self.assert_protected(state)

    def test_comment_reruns_a_pending_status_whose_run_is_gone(self):
        # #725: a run deleted while its argo-ci/all was pending (cleared as
        # hung, a router that died) left the commit pending for good, and
        # every /argo-ci rerun on it was dropped.
        state = fixture()
        state['workflow'] = None
        state['statuses'][0]['description'] = 'Waiting for a VM'
        result = self.run_fixture(state)
        writes = [x for x in result['requests'] if x['method'] != 'GET']
        self.assertEqual([x['method'] for x in writes], ['POST'])
        self.assertEqual(writes[0]['data']['metadata']['name'], NAME)
        self.assertEqual(result['posted_statuses'], [{'repo': REPO, 'sha': SHA, 'state': 'pending',
            'context': 'argo-ci/all', 'description': 'Re-run asked in comment 123'}])
        self.assertEqual([c['body'].splitlines()[0] for c in result['pr_comments']],
                         ['<!-- argo-ci-rerun:123 -->'])

    def held_fixture(self):
        # github-poller's start bound held the commit a minute ago: one
        # "Queued" with no run link, and no run was made.
        now = datetime.datetime.now(datetime.timezone.utc)

        def stamp(seconds):
            return (now - datetime.timedelta(seconds=seconds)).strftime('%Y-%m-%dT%H:%M:%SZ')
        state = fixture()
        state['workflow'] = None
        state['statuses'] = [{'id': 1, 'context': 'argo-ci/all', 'state': 'pending', 'description': 'Queued',
                              'created_at': stamp(60), 'target_url': ''}]
        state['comments'][0]['created_at'] = state['updated'] = stamp(30)
        return state

    def test_comment_on_a_held_commit_starts_it_and_never_says_still_running(self):
        # #1116 review: a held commit's linkless "Queued" was read as a
        # live run, so for 10 minutes /argo-ci rerun got "still running"
        # on a commit that had never run.
        result = self.run_fixture(self.held_fixture())
        writes = [x for x in result['requests'] if x['method'] != 'GET']
        self.assertEqual([x['method'] for x in writes], ['POST'])
        self.assertEqual(writes[0]['data']['metadata']['name'], NAME)
        self.assertEqual(result['posted_statuses'], [{'repo': REPO, 'sha': SHA, 'state': 'pending',
            'context': 'argo-ci/all', 'description': 'Re-run asked in comment 123'}])
        bodies = [c['body'] for c in result.get('pr_comments', [])]
        self.assertEqual([b.splitlines()[0] for b in bodies], ['<!-- argo-ci-rerun:123 -->'])
        self.assertFalse(any('still running' in b for b in bodies), bodies)

    def test_held_commit_with_no_comment_is_left_to_the_poller(self):
        state = self.held_fixture()
        state['comments'] = []
        self.assert_protected(state)
        self.assertNotIn('pr_comments', self.run_fixture(state))

    def test_pending_status_with_no_run_and_no_comment_is_left(self):
        state = fixture()
        state['workflow'] = None
        state['comments'] = []
        self.assert_protected(state)

    def test_mixed_case_repo_name_from_github_still_matches(self):
        # GitHub may spell a repo with other case than its Checks key, as it
        # now does for owner/worker (#725).
        state = fixture()
        state['head_full_name'] = 'Owner/Media'
        self.assert_restarted(state, 'Re-run asked in comment 123')

    def test_comment_on_live_run_is_answered_once(self):
        state = fixture()
        state['workflow']['metadata']['labels']['workflows.argoproj.io/completed'] = 'false'
        state['workflow']['spec']['priority'] = 1
        result = self.run_fixture(state)
        self.assertEqual(len(result['pr_comments']), 1)
        self.assertTrue(result['pr_comments'][0]['route'].endswith('/issues/100/comments'))
        self.assertTrue(result['pr_comments'][0]['body'].startswith('<!-- argo-ci-rerun:123 -->\nArgo CI is still running'))
        self.assertEqual(result['posted_statuses'], [])
        state['comments'].append({'id': 124, 'created_at': '2026-10-16T04:01:00Z', 'user': {'login': 'ci-bot[bot]'},
            'author_association': 'NONE', 'body': result['pr_comments'][0]['body']})
        again = self.run_fixture(state)
        self.assertNotIn('pr_comments', again)

    def test_comment_on_live_run_raises_its_priority(self):
        # A run queued before its PR got ci-priority: /argo-ci rerun can't
        # start another while it is live, but moves it to the fast lane.
        state = fixture()
        run = state['workflow']
        run['metadata']['labels']['workflows.argoproj.io/completed'] = 'false'
        run['spec']['priority'] = 1
        result = self.run_fixture(state, priority='10')
        writes = [x for x in result['requests'] if x['method'] != 'GET']
        self.assertEqual(writes, [{'method': 'PATCH', 'data': {
            'metadata': {'uid': UID, 'resourceVersion': '19'},
        'spec': {'priority': 10, 'podPriorityClassName': 'argo-ci-urgent'}}}])
        self.assertEqual(result['posted_statuses'], [])

    def test_missing_unauthorized_old_and_consumed_comments_remain_protected(self):
        for change in ['missing', 'unauthorized', 'old', 'consumed']:
            with self.subTest(change=change):
                state = fixture()
                if change == 'missing': state['comments'] = []
                elif change == 'unauthorized': state['comments'][0]['author_association'] = 'NONE'
                elif change == 'old': state['comments'][0]['created_at'] = '2026-10-15T01:00:00Z'
                else: state['statuses'].append({**state['statuses'][0], 'id': 0,
                    'description': 'Re-run asked in comment 123'})
                self.assert_protected(state)

    def test_private_member_with_write_access_is_trusted(self):
        # GitHub shows CI's App a private org member as a CONTRIBUTOR.
        for permission in ['write', 'admin']:
            with self.subTest(permission=permission):
                state = fixture()
                state['comments'][0]['author_association'] = 'CONTRIBUTOR'
                state['permission'] = permission
                self.assert_restarted(state, 'Re-run asked in comment 123')

    def test_contributor_without_write_access_is_not_trusted(self):
        for permission in ['read', 'none']:
            with self.subTest(permission=permission):
                state = fixture()
                state['comments'][0]['author_association'] = 'CONTRIBUTOR'
                state['permission'] = permission
                self.assert_protected(state)

    def test_newest_trusted_comment_wins_over_newer_untrusted_one(self):
        state = fixture()
        state['comments'].append({'id': 124, 'created_at': '2026-10-16T04:01:00Z',
            'user': {'login': 'stranger'}, 'author_association': 'NONE', 'body': '/argo-ci rerun'})
        self.assert_restarted(state, 'Re-run asked in comment 123')

    def test_newer_private_member_with_write_access_wins(self):
        state = fixture()
        state['comments'].append({'id': 124, 'created_at': '2026-10-16T04:01:00Z',
            'user': {'login': 'ann'}, 'author_association': 'CONTRIBUTOR', 'body': '/argo-ci rerun'})
        state['permissions'] = {'ann': 'write'}
        self.assert_restarted(state, 'Re-run asked in comment 124')

    def test_lookups_skip_bots_repeats_and_stop_at_five(self):
        state = fixture()
        state['comments'][0]['author_association'] = 'NONE'
        state['comments'][0]['user']['login'] = 'dependabot[bot]'
        logins = ['a', 'a', 'b', 'c', 'd', 'e', 'f']
        state['comments'] += [{'id': 200 + i, 'created_at': '2026-10-16T04:01:00Z',
            'user': {'login': login}, 'author_association': 'NONE', 'body': '/argo-ci rerun'}
            for i, login in enumerate(logins)]
        result = self.run_fixture(state)
        self.assertEqual(result['lookups'], ['f', 'e', 'd', 'c', 'b'])
        self.assertEqual(result['posted_statuses'], [])

    def test_delete_conflict_prevents_acknowledgement_and_create(self):
        state = fixture()
        state['delete_conflict'] = True
        result = self.run_fixture(state)
        self.assertEqual([x['method'] for x in result['requests'] if x['method'] != 'GET'], ['DELETE'])
        self.assertEqual(result['posted_statuses'], [])

    def test_replacement_between_reads_remains_protected(self):
        state = fixture()
        state['get_overrides'] = {'2': {'metadata': {'uid': 'replacement-run'}}}
        self.assert_protected(state)

    def test_identity_change_after_confirmation_rejects_stale_delete(self):
        for metadata in [{'resourceVersion': '20'}, {'uid': 'replacement-run'}]:
            with self.subTest(metadata=metadata):
                state = fixture()
                state['get_overrides'] = {'4': {'metadata': metadata}}
                result = self.run_fixture(state)
                writes = [x for x in result['requests'] if x['method'] != 'GET']
                self.assertEqual(writes, [{'method': 'DELETE', 'data': {
                    'preconditions': {'uid': UID, 'resourceVersion': '19'}}}])
                self.assertEqual(result['delete_code'], 409)
                self.assertEqual(result['bad_delete'], writes[0]['data'])
                self.assertEqual(result['workflow']['metadata'], {
                    **fixture()['workflow']['metadata'], **metadata})
                self.assertEqual(result['posted_statuses'], [])

    def test_unreadable_confirmation_prevents_delete_acknowledgement_and_create(self):
        state = fixture()
        state['get_overrides'] = {'3': {'code': 500}}
        result = self.run_fixture(state)
        self.assertEqual(result['get_count'], 3)
        self.assertEqual([x['method'] for x in result['requests']], ['GET', 'GET', 'GET'])
        self.assertEqual(result['workflow'], fixture()['workflow'])
        self.assertEqual(result['posted_statuses'], [])

    def test_run_stopped_for_the_fast_lane_is_started_again(self):
        state = fixture()
        state['comments'] = []
        state['workflow']['metadata']['annotations']['argo-ci/preempted'] = '1792083600'
        state['statuses'][0].update(state='error',
            description='Stopped before it finished (newer commit, or cleared as hung)')
        self.assert_restarted(state, 'Re-run: it made way for a priority run')

    def broke_fixture(self, labels):
        # CI broke on the head of an open PR (30 Nov 2026, platform #1109):
        # the one automatic re-run, while the repo is at the start bound. The
        # fake cluster's run list is unreadable, which holds like a full hour.
        state = fixture()
        state['comments'] = []
        state['labels'] = labels
        state['statuses'][0].update(state='error', description='CI broke: see the run')
        return state

    def test_automatic_rerun_of_a_ci_priority_pr_is_not_held_by_the_start_bound(self):
        result = self.run_fixture(self.broke_fixture(['ci-priority']), start_cap=1)
        writes = [x for x in result['requests'] if x['method'] != 'GET']
        self.assertEqual([x['method'] for x in writes], ['DELETE', 'POST'])
        self.assertTrue(result['posted_statuses'][0]['description'].startswith('Re-run (automatic) once'),
                        result['posted_statuses'])

    def test_automatic_rerun_of_another_pr_waits_at_the_start_bound(self):
        self.assertEqual(self.run_fixture(self.broke_fixture([]), start_cap=1)['posted_statuses'], [])
        result = self.run_fixture(self.broke_fixture([]))
        self.assertEqual([x['method'] for x in result['requests'] if x['method'] != 'GET'], ['DELETE', 'POST'])

    def test_run_stopped_for_another_reason_is_not_started_again(self):
        state = fixture()
        state['comments'] = []
        state['statuses'][0].update(state='error',
            description='Stopped before it finished (newer commit, or cleared as hung)')
        self.assert_protected(state)

    def preempted_vm_fixture(self):
        # #1114, 12b637a on #1103: the run Succeeded and left argo-ci/all
        # to its vm run; ci-janitor stopped the vm run for an Urgent run and
        # then terminated it, which skips the exit handler, so argo-ci/all
        # and the vm run's checks stayed pending.
        state = fixture()
        state['workflow']['status']['phase'] = 'Succeeded'
        state['statuses'] = [
            {'id': 2, 'context': 'argo-ci/all', 'state': 'pending',
             'description': 'Checks done here; the rest is left to the vm run',
             'created_at': '2026-10-16T01:00:00Z', 'target_url': URL + '-vm'},
            {'id': 1, 'context': 'argo-ci/vault-compare', 'state': 'pending',
             'description': 'Waiting for the Sandbox Lane (vm run started)',
             'created_at': '2026-10-16T01:00:00Z', 'target_url': URL + '-vm'}]
        state['vm'] = {
            'metadata': {'name': NAME + '-vm', 'namespace': 'argo-ci', 'uid': 'vm-uid',
                         'resourceVersion': '30',
                         'annotations': {'argo-ci/preempted': '1792083600',
                                         'argo-ci/janitor-stopped': '1792083600',
                                         'argo-ci/orphan-since': '1792083691'},
                         'labels': {'workflows.argoproj.io/completed': 'true', 'argo-ci/parent': NAME}},
            'spec': {'shutdown': 'Terminate',
                     'arguments': {'parameters': [{'name': 'repo', 'value': REPO},
                         {'name': 'sha', 'value': SHA}, {'name': 'ref', 'value': 'pull/100'}]}},
            'status': {'phase': 'Failed', 'message': "Stopped with strategy 'Terminate'"}}
        return state

    def test_comment_reruns_a_commit_whose_preempted_vm_run_was_terminated(self):
        state = self.preempted_vm_fixture()
        self.assert_restarted(state, 'Re-run asked in comment 123')
        result = self.run_fixture(self.preempted_vm_fixture())
        self.assertEqual(result['vm_requests'], ['DELETE'])
        self.assertIsNone(result['vm'])
        self.assertEqual([c['body'].splitlines()[0] for c in result['pr_comments']],
                         ['<!-- argo-ci-rerun:123 -->'])
        self.assertNotIn('still running', result['pr_comments'][0]['body'])

    def test_terminated_preempted_vm_run_is_rerun_on_its_own(self):
        # The made-way re-run takes a pending argo-ci/all too.
        state = self.preempted_vm_fixture()
        state['comments'] = []
        self.assert_restarted(state, 'Re-run: it made way for a priority run')

    def test_preempted_vm_run_counts_whatever_its_phase(self):
        # argo-ci/preempted alone makes it ended, not only Failed/Error.
        for phase in ['Succeeded', None]:
            with self.subTest(phase=phase):
                state = self.preempted_vm_fixture()
                state['comments'] = []
                if phase: state['vm']['status']['phase'] = phase
                else: del state['vm']['status']['phase']
                self.assert_restarted(state, 'Re-run: it made way for a priority run')

    def test_failed_vm_run_with_pending_status_takes_a_comment(self):
        state = self.preempted_vm_fixture()
        state['vm']['metadata']['annotations'] = {}
        self.assert_restarted(state, 'Re-run asked in comment 123')

    def test_failed_vm_run_not_preempted_is_not_rerun_on_its_own(self):
        state = self.preempted_vm_fixture()
        state['vm']['metadata']['annotations'] = {}
        state['comments'] = []
        self.assert_protected(state)

    def test_vm_run_not_ended_or_not_this_commits_stays_still_going(self):
        changes = ['vm-live', 'vm-succeeded', 'parent-live', 'other-parent', 'other-sha', 'skip']
        for change in changes:
            with self.subTest(change=change):
                state = self.preempted_vm_fixture()
                state['comments'] = []
                vm = state['vm']
                if change == 'vm-live':
                    vm['metadata']['labels']['workflows.argoproj.io/completed'] = 'false'
                    vm['status']['phase'] = 'Running'
                elif change == 'vm-succeeded':
                    vm['metadata']['annotations'] = {}
                    vm['status']['phase'] = 'Succeeded'
                elif change == 'parent-live':
                    state['workflow']['metadata']['labels']['workflows.argoproj.io/completed'] = 'false'
                    state['workflow']['status']['phase'] = 'Running'
                elif change == 'other-parent':
                    vm['metadata']['labels']['argo-ci/parent'] = NAME + 'x'
                elif change == 'other-sha':
                    vm['spec']['arguments']['parameters'][1]['value'] = 'b' * 40
                else:
                    vm['metadata']['annotations']['argo-ci/janitor'] = 'skip'
                self.assert_protected(state)

    def lost_vm_fixture(self, marked=True, finished=30, pending=20):
        # #1123, 8d5255f on owner/app#894: the run Succeeded and
        # left argo-ci/all to its vm run; ci-janitor stopped the vm run for
        # an Urgent run, terminated it, and deleted it (rule 1b) before it
        # ended. It marks the parent as it does (janitor.sh hand_over).
        # finished, pending: minutes since the parent ended and since
        # argo-ci/all went pending.
        now = datetime.datetime.now(datetime.timezone.utc)

        def stamp(minutes):
            return (now - datetime.timedelta(minutes=minutes)).strftime('%Y-%m-%dT%H:%M:%SZ')
        state = fixture()
        run = state['workflow']
        run['status'] = {'phase': 'Succeeded', 'finishedAt': stamp(finished)}
        if marked:
            run['metadata']['annotations'] = {'argo-ci/preempted': '1792083600',
                'argo-ci/close-statuses': '1792083600', 'argo-ci/vm-lost': 'lost-vm-uid'}
        state['statuses'] = [
            {'id': 2, 'context': 'argo-ci/all', 'state': 'pending',
             'description': 'Waiting for the other argo-ci checks', 'created_at': stamp(pending),
             'target_url': URL + '?uid=' + UID},
            {'id': 1, 'context': 'argo-ci/sandy', 'state': 'pending',
             'description': 'Waiting to run in platform', 'created_at': stamp(pending),
             'target_url': URL + '?uid=' + UID}]
        state['comments'][0]['created_at'] = state['updated'] = stamp(1)
        return state

    def test_comment_reruns_a_commit_whose_preempted_vm_run_was_deleted(self):
        # Was: "Argo CI is still running", until the parent's 2 hour ttl.
        self.assert_restarted(self.lost_vm_fixture(), 'Re-run asked in comment 123')
        result = self.run_fixture(self.lost_vm_fixture())
        self.assertEqual([c['body'].splitlines()[0] for c in result['pr_comments']],
                         ['<!-- argo-ci-rerun:123 -->'])
        self.assertNotIn('still running', result['pr_comments'][0]['body'])

    def test_deleted_preempted_vm_run_is_rerun_on_its_own(self):
        # Pending (no 10 minute wait: ci-janitor's mark says what
        # happened), or closed by github-poller first.
        for closed in [False, True]:
            with self.subTest(closed=closed):
                state = self.lost_vm_fixture(finished=2, pending=2)
                state['comments'] = []
                if closed:
                    state['statuses'][0].update(state='error',
                        description='Stopped before it finished (stopped for an Urgent run)')
                self.assert_restarted(state, 'Re-run: it made way for a priority run')

    def test_comment_reruns_a_finished_run_with_no_vm_run_after_10_minutes(self):
        self.assert_restarted(self.lost_vm_fixture(marked=False), 'Re-run asked in comment 123')

    def test_comment_reruns_a_failed_run_whose_vm_run_is_gone(self):
        # A hung vm run deleted on its age (rule 1) is not handed over, and
        # argo-ci/all links to it, so no other branch takes the commit.
        for phase in ['Failed', 'Error']:
            with self.subTest(phase=phase):
                state = self.lost_vm_fixture(marked=False)
                state['workflow']['status']['phase'] = phase
                state['statuses'][0]['target_url'] = URL + '-vm?uid=vm-uid'
                self.assert_restarted(state, 'Re-run asked in comment 123')

    def test_unmarked_lost_vm_run_is_not_rerun_on_its_own(self):
        state = self.lost_vm_fixture(marked=False)
        state['comments'] = []
        self.assert_protected(state)

    def test_just_finished_run_with_no_vm_run_waits_and_is_not_called_running(self):
        # The parent makes its vm run before it ends, and a re-run makes
        # both anew: within 10 minutes the comment waits for a later
        # sweep, and is not told the commit is "still running" either. It
        # is answered once (#725), so the ask is not silently dropped.
        for finished, pending in [(3, 30), (30, 3)]:
            with self.subTest(finished=finished, pending=pending):
                state = self.lost_vm_fixture(marked=False, finished=finished, pending=pending)
                result = self.run_fixture(state)
                self.assertEqual([x for x in result['requests'] if x['method'] != 'GET'], [])
                self.assertEqual(result['posted_statuses'], [])
                self.assertEqual(len(result['pr_comments']), 1)
                body = result['pr_comments'][0]['body']
                self.assertTrue(body.startswith('<!-- argo-ci-rerun:123 -->\nArgo CI\'s run on 5e3d060 has ended'), body)
                self.assertNotIn('still running', body)
                state['comments'].append({'id': 124, 'created_at': state['comments'][0]['created_at'],
                    'user': {'login': 'ci-bot[bot]'}, 'author_association': 'NONE', 'body': body})
                self.assertNotIn('pr_comments', self.run_fixture(state))

    def test_unreadable_or_not_yet_made_run_leaves_the_comment_for_a_later_sweep(self):
        # A read that fails is not "ended", and a commit with no run yet
        # (argo-ci/all pending under 10 minutes) is not answered either:
        # a later sweep reads it again, and its answer is never a wrong one.
        for case in ['unreadable', 'not-made']:
            with self.subTest(case=case):
                state = self.lost_vm_fixture(marked=False, finished=3, pending=3)
                if case == 'unreadable': state['get_code'] = 500
                else: state['workflow'] = None
                result = self.run_fixture(state)
                self.assertEqual([x for x in result['requests'] if x['method'] != 'GET'], [])
                self.assertEqual(result['posted_statuses'], [])
                self.assertNotIn('pr_comments', result)

    def test_ended_run_with_its_vm_run_kept_and_status_pending_is_answered_not_running(self):
        # The parent and its vm run both Succeeded and are kept, but
        # argo-ci/all stayed pending (an exit handler that failed to post).
        state = self.lost_vm_fixture(marked=False)
        state['vm'] = {'metadata': {'name': NAME + '-vm', 'uid': 'vm-uid', 'annotations': {},
                                    'labels': {'workflows.argoproj.io/completed': 'true', 'argo-ci/parent': NAME}},
                       'status': {'phase': 'Succeeded'}}
        result = self.run_fixture(state)
        self.assertEqual(result['posted_statuses'], [])
        self.assertEqual(len(result['pr_comments']), 1)
        self.assertIn('has ended, but its status is still pending', result['pr_comments'][0]['body'])

    def test_lost_vm_run_of_another_commit_or_skipped_is_left(self):
        for change in ['sha', 'skip', 'live']:
            with self.subTest(change=change):
                state = self.lost_vm_fixture()
                run = state['workflow']
                if change == 'sha': run['spec']['arguments']['parameters'][1]['value'] = 'b' * 40
                elif change == 'skip': run['metadata']['annotations']['argo-ci/janitor'] = 'skip'
                else: run['metadata']['labels']['workflows.argoproj.io/completed'] = 'false'
                state['comments'] = []
                self.assert_protected(state)

    def test_labels_with_spaces_do_not_break_the_poll(self):
        state = fixture()
        state['labels'] = ['needs review', 'ci-priority']
        self.assert_restarted(state, 'Re-run asked in comment 123')

    def test_rerun_starts_at_the_commits_own_priority(self):
        result = self.run_fixture(fixture(), priority='10')
        created = [x for x in result['requests'] if x['method'] == 'POST'][0]['data']
        self.assertEqual(created['spec']['priority'], 10)

    def test_existing_automatic_error_retry_is_preserved(self):
        state = fixture()
        state['comments'] = []
        state['statuses'][0].update(state='error', description='CI broke at clone')
        self.assert_restarted(state, 'Re-run (automatic) once. CI broke at clone')

    def test_own_missing_rerun_mark_resumes_without_delete(self):
        state = fixture()
        state['workflow'] = None
        state['comments'] = []
        state['statuses'][0]['description'] = 'Re-run asked in comment 123'
        result = self.run_fixture(state)
        self.assertEqual([x['method'] for x in result['requests'] if x['method'] != 'GET'], ['POST'])
        self.assertEqual(result['posted_statuses'][0]['description'], 'Re-run asked in comment 123')


if __name__ == '__main__':
    if len(sys.argv) > 1 and sys.argv[1] == '--fake':
        fake_boundary(sys.argv[2], sys.argv[3:])
    else:
        unittest.main()
