"""The Engine's github step (repo-ci.yaml) tells the Run Record service what it posts to GitHub.

Each test runs the real script of the github template, with github.sh's
network functions replaced (set_status writes a log, ci_statuses reads a file)
and the real record.sh sending to a stub receiver. What GitHub would be told
and what the receiver gets are compared: an Entry must say what its Status says.
"""
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ci_record_sender import Receiver  # noqa: E402

ENGINE = Path(__file__).resolve().parents[1] / 'engine'
SHA = 'b' * 40
CREATED = 1_790_000_000
BASE = 1_767_225_600  # 2026-01-01, the Attempt scale


class Loader(yaml.SafeLoader):
    pass


Loader.add_constructor('tag:yaml.org,2002:value', Loader.construct_yaml_str)


def load(name):
    return yaml.load((ENGINE / name).read_text(), Loader=Loader)


SCRIPTS = load('scripts.yaml')['data']
GITHUB = next(t for t in load('ci-report.yaml')['spec']['templates'] if t['name'] == 'github')

STUBS = r'''
installation_token() { echo tok; }
ci_login() { [ -z "${LOGIN_FAIL:-}" ] || return 1; echo 'ci[bot]'; }
set_status() { printf '%s|%s|%s\n' "$3" "$4" "$5" >>"$STATUS_LOG"; echo "status $4: $3 ($5)"; }
gh_api() { echo '{}'; }
gh_pages() { return 1; }
ci_statuses() { [ -z "${STATUSES_FAIL:-}" ] || return 1; cat "$STATUSES_JSON"; }
fast_status() { return 0; }
shard_join() { return 0; }
'''


def fill(text, inputs, workflow):
    def sub(m):
        kind, name = m[1], m[2]
        return {'inputs': inputs, 'workflow': workflow}[kind].get(name, '')
    text = re.sub(r'\{\{(inputs|workflow)\.parameters\.([\w-]+)\}\}', sub, text)
    text = text.replace('{{workflow.name}}', 'ci-run-1').replace('{{workflow.uid}}', 'uid-1')
    text = text.replace('{{workflow.creationTimestamp.s}}', str(CREATED))
    return text.replace('$(INSTALL_NAME)', 'test').replace('$(ARGO_UI)', 'https://argo.example').replace('$(CI_NAMESPACE)', 'argo-ci')


def run_github(receiver_url, action, send='1', ref='pull/7', statuses=(), workflow=None, ring_mode='enforce', flaky='',
               real_join=False, statuses_raw=None, statuses_fail=False, flaky_entries=None, login_fail=False,
               point=lambda text: text, **inputs):
    """Runs the github template's script once; returns (result, status log lines, failures count).
    flaky_entries: the Flaky list's files, {"<owner>.<repo>.<check>": entry}.
    point: moves the scripts' /tmp elsewhere (argo_ci_poller/podbox.py's Box.point)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'ci-scripts').mkdir()
        (tmp / 'ci-checks').mkdir()
        (tmp / 'ci-flaky').mkdir()
        for key, entry in (flaky_entries or {}).items():
            (tmp / 'ci-flaky' / key).write_text(json.dumps(entry))
        stubs = STUBS.replace('shard_join() { return 0; }\n', '') if real_join else STUBS
        github = SCRIPTS['github.sh'] + stubs + ('flaky_in() { return 0; }\n' if flaky else '')
        (tmp / 'ci-scripts/github.sh').write_text(point(github))
        (tmp / 'ci-scripts/record.sh').write_text(point(SCRIPTS['record.sh']))
        (tmp / 'ci-scripts/dep-reason.sh').write_text(point(SCRIPTS['dep-reason.sh']))
        # statuses_raw: what a broken read hands back instead of a JSON list;
        # statuses_fail: the read itself fails (ci_statuses returns 1).
        (tmp / 'statuses.json').write_text(json.dumps(list(statuses)) if statuses_raw is None else statuses_raw)
        params = {p['name']: p.get('default', '') for p in GITHUB['inputs']['parameters']}
        params.update(action=action, **inputs)
        wf = {'repo': 'octo-org/octo-repo', 'sha': SHA, 'ref': ref, 'attempt': '', 'parent-created': ''}
        wf.update(workflow or {})
        env = {}
        for e in GITHUB['script']['env']:
            if 'value' in e:
                env[e['name']] = fill(e['value'], params, wf)
        env['RECORD_SEND'] = send
        env['RECORD_URL'] = receiver_url
        # jq may live outside /usr/bin (a vm Check's own install): keep its folder.
        path = ':'.join(dict.fromkeys([str(Path(shutil.which('jq') or '/usr/bin/jq').parent), '/usr/bin', '/bin']))
        env.update({'PATH': path, 'STATUS_LOG': str(tmp / 'status.log'), 'STATUSES_JSON': str(tmp / 'statuses.json'),
                    'CI_CHECKS': str(tmp / 'ci-checks'), 'FLAKY_DIR': str(tmp / 'ci-flaky'),
                    'RECORD_RETRY_DELAY': '0', 'RECORD_FAILURES_FILE': '/tmp/record-failures-test-' + tmp.name})
        env['RING_MODE'] = ring_mode
        if statuses_fail:
            env['STATUSES_FAIL'] = '1'
        if login_fail:  # ci_login (GET /app) fails and prints nothing.
            env['LOGIN_FAIL'] = '1'
        source = point(fill(GITHUB['script']['source'], params, wf)).replace('/ci-scripts/', f'{tmp}/ci-scripts/')
        r = subprocess.run(['sh', '-c', source], capture_output=True, text=True, env=env, timeout=60)
        log = tmp / 'status.log'
        lines = log.read_text().splitlines() if log.exists() else []
        failures_file = Path(env['RECORD_FAILURES_FILE'])
        failures = int(failures_file.read_text()) if failures_file.exists() else 0
        failures_file.unlink(missing_ok=True)
        return r, lines, failures


def events(rx):
    return [body for (_, _, body) in rx.requests]


def attempt(offset=CREATED):
    return offset - BASE


class Base(unittest.TestCase):
    def setUp(self):
        self.rx = Receiver()
        self.addCleanup(self.rx.close)

    def go(self, action, **kw):
        r, lines, failures = run_github(self.rx.url, action, **kw)
        self.assertEqual(r.returncode, 0, r.stderr)
        return lines, failures


CHECKS = json.dumps([
    {'name': 'lint', 'ring': 'repo', 'lane': 'plain', 'runon': ''},
    {'name': 'unit', 'ring': 'type', 'lane': 'sandbox', 'runon': ''},
    {'name': 'e2e', 'ring': 'repo', 'lane': 'vm', 'runon': ''},
    {'name': 'routed', 'ring': 'repo', 'lane': 'sandbox', 'runon': 'pull-host-1'},
])


class PendingTests(Base):
    def test_every_check_waiting_is_queued_with_its_reason_ring_lane_and_host(self):
        lines, _ = self.go('pending', checks=CHECKS)
        queued = {e['check']: e for e in events(self.rx)}
        self.assertEqual(sorted(queued), ['e2e', 'lint', 'routed', 'unit'])
        self.assertEqual({k: (e['type'], e['reason_code'], e['ring'], e['lane'], e.get('host')) for k, e in queued.items()}, {
            'lint': ('queued', 'no_run_slot', 'repo', 'plain', None),
            'unit': ('queued', 'no_run_slot', 'type', 'sandbox', None),
            'e2e': ('queued', 'no_vm_slot', 'repo', 'vm', None),
            'routed': ('queued', 'agent_unclaimed', 'repo', 'sandbox', 'pull-host-1')})
        self.assertEqual(len([line for line in lines if line.startswith('pending|argo-ci/') and not line.startswith('pending|argo-ci/all')]), 4)

    def test_an_event_carries_the_pr_head_run_attempt_and_when_ci_saw_it(self):
        self.go('pending', checks=CHECKS)
        e = events(self.rx)[0]
        self.assertEqual((e['repo'], e['pr'], e['head'], e['run'], e['attempt']), ('octo-org/octo-repo', 7, SHA, 'ci-run-1', attempt()))
        self.assertEqual(e['seen'], '2026-09-21T14:13:20Z')
        self.assertEqual(e['key'], f'ci-run-1/{e["check"]}/{attempt()}/queued')

    def test_the_attempt_the_poller_chose_wins(self):
        self.go('pending', checks=CHECKS, workflow={'attempt': '5000'})
        self.assertEqual({e['attempt'] for e in events(self.rx)}, {5000})

    def test_a_vm_run_uses_its_parents_attempt(self):
        self.go('vm-pending', checks=CHECKS, workflow={'parent-created': str(CREATED - 600)})
        self.assertEqual({e['attempt'] for e in events(self.rx)}, {attempt(CREATED - 600)})

    def test_a_sharded_check_waits_for_its_shards(self):
        # mark_pending (github.sh, #969) marks the group too, as vm-pending
        # did: repo-ci's clone now marks every Check and the vm run doesn't.
        checks = json.dumps([
            {'name': 'e2e-1of2', 'group': 'e2e', 'ring': 'repo', 'lane': 'sandbox', 'runon': 'pull-host-1'},
            {'name': 'e2e-2of2', 'group': 'e2e', 'ring': 'repo', 'lane': 'sandbox', 'runon': 'pull-host-1'},
        ])
        lines, _ = self.go('pending', checks=checks)
        self.assertIn('pending|argo-ci/e2e|Waiting for its shards', lines)
        self.assertIn('pending|argo-ci/e2e-1of2|Waiting to run in test', lines)
        self.assertEqual(lines[-1], 'success|argo-ci/setup|Checks picked')

    def test_a_branch_commit_is_not_recorded(self):
        lines, _ = self.go('pending', checks=CHECKS, ref='main')
        self.assertEqual(self.rx.requests, [])
        self.assertIn('pending|argo-ci/lint|Waiting to run in test', lines)


class ReportTests(Base):
    def test_a_pass_is_running_then_passed(self):
        lines, _ = self.go('report', check='lint', rc='0', started=str(CREATED + 30))
        self.assertIn('success|argo-ci/lint|Passed', lines)
        got = events(self.rx)
        self.assertEqual([(e['type'], e['check']) for e in got], [('running', 'lint'), ('passed', 'lint')])
        self.assertEqual(got[0]['at'], '2026-09-21T14:13:50Z')
        self.assertEqual(got[1]['reason_text'], 'Passed')

    def test_a_failure_is_failed_with_the_last_error_line(self):
        lines, _ = self.go('report', check='lint', rc='2', why='boom')
        self.assertIn('failure|argo-ci/lint|Failed (exit 2): boom', lines)
        [e] = events(self.rx)
        self.assertEqual((e['type'], e['reason_text']), ('failed', 'Failed (exit 2): boom'))
        self.assertIs(e.get('report_only'), False)

    def test_an_enforced_result_says_report_only_false_so_an_earlier_true_does_not_survive(self):
        self.go('report', check='lint', rc='')
        [e] = events(self.rx)
        self.assertEqual((e['type'], e.get('report_only')), ('broke', False))

    def test_a_ring_check_in_report_mode_is_failed_and_report_only_though_its_status_is_success(self):
        lines, _ = self.go('report', check='lint', rc='1', ring_mode='report')
        self.assertTrue(lines[0].startswith('success|argo-ci/lint|Report only, not enforced: Failed (exit 1)'))
        [e] = events(self.rx)
        self.assertEqual((e['type'], e.get('report_only')), ('failed', True))

    def test_a_failure_on_the_flaky_list_is_failed_and_report_only(self):
        lines, _ = self.go('report', check='lint', rc='1', flaky='1')
        self.assertTrue(lines[0].startswith('success|argo-ci/lint|Flaky (quarantined), failed'))
        [e] = events(self.rx)
        self.assertEqual((e['type'], e.get('report_only')), ('failed', True))

    def shards(self, states):
        return [{'id': i + 1, 'context': f'argo-ci/bak-{i + 1}of{len(states)}', 'state': st, 'description': st}
                for i, st in enumerate(states)]

    def test_the_last_shard_settles_the_group_entry_the_poller_queued(self):
        lines, _ = self.go('report', check='bak-2of2', group='bak', rc='0', real_join=True,
                           statuses=self.shards(['success', 'success']))
        self.assertIn('success|argo-ci/bak|Passed (2 shards)', lines)
        got = {(e['check'], e['type']) for e in events(self.rx)}
        self.assertEqual(got, {('bak-2of2', 'passed'), ('bak', 'passed')})

    def test_a_group_with_a_shard_that_did_not_pass_is_failed_and_enforced(self):
        self.go('report', check='bak-2of2', group='bak', rc='0', real_join=True,
                statuses=self.shards(['failure', 'success']))
        [g] = [e for e in events(self.rx) if e['check'] == 'bak']
        self.assertEqual((g['type'], g['reason_text'], g.get('report_only')), ('failed', 'Not passed: 1of2', False))

    def test_a_group_with_a_shard_still_pending_sends_nothing_for_the_group(self):
        self.go('report', check='bak-1of2', group='bak', rc='0', real_join=True,
                statuses=self.shards(['success', 'pending']))
        self.assertEqual([e['check'] for e in events(self.rx)], ['bak-1of2'])

    def test_no_exit_code_is_broke(self):
        lines, _ = self.go('report', check='lint', rc='')
        self.assertEqual(lines, ['error|argo-ci/lint|Did not run: see the run'])
        self.assertEqual([(e['type'], e['reason_text']) for e in events(self.rx)], [('broke', 'Did not run: see the run')])

    def test_a_did_not_run_reason_is_the_status_and_still_broke(self):
        # #1271: a re-offered Check says whether its host stayed busy or had
        # no Agent working.
        why = 'Did not run: pull-host-1 stayed busy for the whole wait (vm-busy-wait-seconds)'
        lines, _ = self.go('report', check='lint', rc='', why=why)
        self.assertEqual(lines, [f'error|argo-ci/lint|{why}'])
        self.assertEqual([(e['type'], e['reason_text']) for e in events(self.rx)], [('broke', why)])

    def test_a_check_stopped_by_the_stale_gate_is_stopped_for_a_newer_commit(self):
        lines, _ = self.go('report', check='e2e', rc='', why='superseded by abcdef1234567')
        self.assertEqual(lines, ['error|argo-ci/e2e|superseded by abcdef1234567'])
        [e] = events(self.rx)
        self.assertEqual((e['type'], e['reason_code'], e['reason_text']), ('stopped', 'newer_commit', 'superseded by abcdef1234567'))


VM = load('repo-ci-vm.yaml')['spec']['templates']


def vm_template(name):
    return next(t for t in VM if t['name'] == name)


def step_args(template, step_name):
    steps = [s for group in template['steps'] for s in group if s['name'] == step_name]
    return {p['name']: p['value'] for p in steps[0]['arguments']['parameters']}


class OfferAttemptTests(Base):
    """Every offer to a Pull Lane host is its own Attempt, so a later pass is not shadowed by an earlier broke."""

    def test_the_bump_is_added_to_the_attempt(self):
        self.go('report', check='lint', rc='0', **{'attempt-bump': '2'})
        self.assertEqual({e['attempt'] for e in events(self.rx)}, {attempt() + 2})

    def test_a_non_number_bump_is_ignored(self):
        self.go('report', check='lint', rc='0', **{'attempt-bump': '{{x}}'})
        self.assertEqual({e['attempt'] for e in events(self.rx)}, {attempt()})

    def test_each_offer_gives_the_router_the_runs_attempt_plus_the_offers_before_it(self):
        for name, has_try in (('routed-check', False), ('routed-vm-check', False), ('routed-vm-second-offer', True)):
            with self.subTest(template=name):
                value = step_args(vm_template(name), 'route')['attempt']
                self.assertIn("workflow.parameters.attempt", value)
                self.assertIn("workflow.parameters['parent-created']) - 1767225600", value)
                self.assertEqual('asInt(inputs.parameters.try) - 1' in value, has_try)

    def test_the_second_offer_that_passes_is_reported_under_the_attempt_the_router_ran_it_as(self):
        report = step_args(vm_template('routed-vm-second-offer'), 'report')
        # fallback empty: the router ran it as Attempt base + try - 1.
        self.assertIn("fallback == '' ? asInt(inputs.parameters.try) - 1 :", report['attempt-bump'])

    def test_the_verdict_that_no_host_took_it_is_a_new_attempt_after_the_last_offer(self):
        report = step_args(vm_template('routed-vm-second-offer'), 'report')
        self.assertTrue(report['attempt-bump'].endswith(": asInt(inputs.parameters.try)}}"))

    def test_the_sandbox_lane_run_after_a_fallback_is_the_next_attempt(self):
        report = step_args(vm_template('sandbox-check'), 'report')
        self.assertEqual(report['attempt-bump'], "{{=inputs.parameters.fallback == '' ? '0' : '1'}}")

    def test_the_vm_run_gets_its_parents_attempt(self):
        create = next(t for t in load('repo-ci.yaml')['spec']['templates'] if t['name'] == 'create-vm-run')
        text = create['script']['source'].split("<<'MANIFEST'\n", 1)[1].split('\nMANIFEST\n', 1)[0]
        self.assertIn('value: "{{workflow.parameters.attempt}}"', text)
        self.assertIn('value: "{{workflow.creationTimestamp.s}}"', text)


class FailureTests(Base):
    def test_sending_off_makes_no_call_and_the_status_is_posted(self):
        lines, failures = self.go('report', check='lint', rc='0', send='0')
        self.assertEqual((self.rx.requests, failures), ([], 0))
        self.assertIn('success|argo-ci/lint|Passed', lines)

    def test_a_service_that_is_down_never_fails_the_step_and_is_counted(self):
        r, lines, failures = run_github('http://127.0.0.1:1', 'report', check='lint', rc='0', started=str(CREATED))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('success|argo-ci/lint|Passed', lines)
        self.assertEqual(failures, 2)

    def test_the_failure_count_is_an_output_for_the_metric(self):
        outputs = {p['name']: p for p in GITHUB['outputs']['parameters']}
        self.assertEqual(outputs['record-failures']['valueFrom'], {'path': '/tmp/record-failures', 'default': '0'})
        metrics = [m for m in GITHUB['metrics']['prometheus'] if m['name'] == 'ci_record_send_failures_total']
        self.assertEqual(len(metrics), 1)
        self.assertEqual(metrics[0]['counter']['value'], '{{outputs.parameters.record-failures}}')


def pending(*names):
    return [{'context': f'argo-ci/{n}', 'state': 'pending', 'description': 'Waiting', 'id': i + 1,
             'target_url': 'https://argo.example/workflows/argo-ci/ci-run-1?uid=uid-1', 'creator': {'login': 'ci[bot]'}}
            for i, n in enumerate(names)]


class FinishTests(Base):
    def finish(self, labels='{}', annotations='{}', run='Failed', failures='[]', names=('lint', 'unit')):
        return self.go('finish', statuses=pending(*names, 'setup'), run=run, labels=labels, annotations=annotations, failures=failures)

    def test_a_run_the_poller_stopped_closes_its_open_checks_as_stopped_for_a_newer_commit(self):
        lines, _ = self.finish(labels='{"argo-ci/stopped":"true"}')
        self.assertIn('error|argo-ci/lint|Did not finish. Stopped before it finished (newer commit, or cleared as hung)', lines)
        got = {e['check']: e for e in events(self.rx)}
        self.assertEqual(sorted(got), ['lint', 'unit'])
        self.assertEqual({(e['type'], e['reason_code']) for e in got.values()}, {('stopped', 'newer_commit')})

    def test_the_janitor_clearing_a_hung_run_is_stopped_hung(self):
        self.finish(annotations='{"argo-ci/janitor-stopped":"1792083600"}')
        self.assertEqual({(e['type'], e['reason_code']) for e in events(self.rx)}, {('stopped', 'hung')})

    def test_a_preempted_run_is_stopped_preempted(self):
        self.finish(annotations='{"argo-ci/preempted":"1","argo-ci/janitor-stopped":"1"}')
        self.assertEqual({(e['type'], e['reason_code']) for e in events(self.rx)}, {('stopped', 'preempted')})

    def test_a_quarantined_check_is_stopped_quarantined_with_the_cause_as_text(self):
        cause = 'quarantined: lint: image pull failed, 3 minutes ago; the Check is tried again 27 minutes from now'
        self.finish(annotations=json.dumps({'argo-ci/cause': cause, 'argo-ci/janitor-stopped': '1'}))
        got = events(self.rx)
        self.assertEqual({(e['type'], e['reason_code']) for e in got}, {('stopped', 'quarantined')})
        self.assertTrue(got[0]['reason_text'].startswith('Stopped: quarantined: lint'))

    def test_any_other_pod_cause_is_stopped_pod_fault(self):
        self.finish(annotations='{"argo-ci/cause":"workspace volume gone","argo-ci/janitor-stopped":"1"}')
        self.assertEqual({(e['type'], e['reason_code']) for e in events(self.rx)}, {('stopped', 'pod_fault')})

    def test_a_run_whose_ci_broke_closes_its_checks_as_broke_not_stopped(self):
        failures = json.dumps([{'displayName': 'clone', 'message': 'exit code 1', 'finishedAt': '2026-11-06T10:00:00Z'}])
        self.finish(failures=failures)
        self.assertEqual({e['type'] for e in events(self.rx)}, {'broke'})
        self.assertTrue(events(self.rx)[0]['reason_text'].startswith('Did not finish. CI broke at clone'))

    def test_setup_is_not_a_check(self):
        self.finish(labels='{"argo-ci/stopped":"true"}')
        self.assertNotIn('setup', {e['check'] for e in events(self.rx)})

    def test_a_check_with_a_result_is_not_closed_again(self):
        done = pending('lint')
        done[0]['state'] = 'success'
        self.go('finish', statuses=done + pending('unit')[:0], run='Succeeded')
        self.assertEqual(self.rx.requests, [])


CLONE = next(t for t in load('repo-ci.yaml')['spec']['templates'] if t['name'] == 'clone')


def git(*args, cwd):
    env = {'PATH': '/usr/bin:/bin', 'HOME': str(cwd), 'GIT_AUTHOR_NAME': 't', 'GIT_AUTHOR_EMAIL': 't@t',
           'GIT_COMMITTER_NAME': 't', 'GIT_COMMITTER_EMAIL': 't@t'}
    return subprocess.run(['git', *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()


def make_remote(tmp, pr_files, base_files):
    """A repo with main, and a PR whose head and merge commit refs/pull/7/* exist. Returns (path, head, merge)."""
    remote = tmp / 'remote'
    remote.mkdir()
    git('init', '-q', '-b', 'main', cwd=remote)
    for name, text in base_files.items():
        (remote / name).parent.mkdir(parents=True, exist_ok=True)
        (remote / name).write_text(text)
    git('add', '.', cwd=remote)
    git('commit', '-q', '-m', 'base', cwd=remote)
    git('checkout', '-q', '-b', 'pr', cwd=remote)
    for name, text in pr_files.items():
        (remote / name).parent.mkdir(parents=True, exist_ok=True)
        (remote / name).write_text(text)
    git('add', '.', cwd=remote)
    git('commit', '-q', '-m', 'pr', cwd=remote)
    head = git('rev-parse', 'HEAD', cwd=remote)
    git('checkout', '-q', '-b', 'merging', 'main', cwd=remote)
    git('merge', '-q', '--no-ff', '-m', 'merge', 'pr', cwd=remote)
    merge = git('rev-parse', 'HEAD', cwd=remote)
    git('update-ref', 'refs/pull/7/merge', merge, cwd=remote)
    git('update-ref', 'refs/pull/7/head', head, cwd=remote)
    git('checkout', '-q', 'main', cwd=remote)
    return remote, head, merge


def run_clone(receiver_url, checks, pr_files, base_files, ring_mode='report', send='1', ref='pull/7', vm_lane='', only='',
              statuses=(), route_login=''):
    """Runs the clone step's real script against a local git remote; returns (result, Check files that ran as /tmp/plain.json).
    statuses: what the commit has on GitHub, or a function of (remote, head) that gives it;
    route_login: the Overlay's direct-route-login."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        remote, head, merge = make_remote(tmp, pr_files, base_files)
        if callable(statuses):
            statuses = statuses(remote, head)
            merge = git('rev-parse', 'refs/pull/7/merge', cwd=remote)
        for d in ('ci-scripts', 'ci-checks', 'work', 'tmp'):
            (tmp / d).mkdir()
        (tmp / 'ci-scripts/github.sh').write_text(SCRIPTS['github.sh'] + STUBS + f'''
gh_api() {{
  case "$1 $2" in
    "GET /repos/octo-org/octo-repo/pulls/7") echo '{{"head":{{"sha":"{head}"}},"mergeable":true,"merge_commit_sha":"{merge}"}}' ;;
    *) echo '{{}}' ;;
  esac
}}
''')
        (tmp / 'ci-scripts/record.sh').write_text(SCRIPTS['record.sh'])
        (tmp / 'ci-scripts/dep-reason.sh').write_text(SCRIPTS['dep-reason.sh'])
        for name, text in checks.items():
            (tmp / 'ci-checks' / name).write_text(text)
        (tmp / 'statuses.json').write_text(json.dumps(list(statuses)))
        wf = {'repo': 'octo-org/octo-repo', 'sha': head, 'ref': ref, 'attempt': '', 'parent-created': '', 'vm-lane': vm_lane, 'only': only}
        env = {}
        for e in CLONE['script']['env']:
            if 'value' in e:
                env[e['name']] = fill(e['value'], {}, wf)
        env.update({'PATH': '/usr/bin:/bin', 'HOME': str(tmp), 'RECORD_SEND': send, 'RECORD_URL': receiver_url,
                    'RECORD_RETRY_DELAY': '0', 'RING_MODE': ring_mode, 'CI_CHECKS': str(tmp / 'ci-checks'),
                    'DIRECT_ROUTE_LOGIN': route_login,
                    'STATUS_LOG': str(tmp / 'status.log'), 'STATUSES_JSON': str(tmp / 'statuses.json'),
                    'GIT_CONFIG_COUNT': '1', 'GIT_CONFIG_KEY_0': f'url.{remote}.insteadOf',
                    'GIT_CONFIG_VALUE_0': 'https://github.com/octo-org/octo-repo.git',
                    'RECORD_FAILURES_FILE': str(tmp / 'record-failures')})
        source = fill(CLONE['script']['source'], {}, wf)
        for old, new in (('/tmp/', f'{tmp}/tmp/'), ('/ci-scripts/', f'{tmp}/ci-scripts/'), ('/work/', f'{tmp}/work/'),
                         ('/ci-checks/', f'{tmp}/ci-checks/')):
            source = source.replace(old, new)
        r = subprocess.run(['sh', '-c', source], capture_output=True, text=True, env=env, timeout=120)
        status = (tmp / 'status.log').read_text().splitlines() if (tmp / 'status.log').exists() else []
        checks_json = json.loads((tmp / 'tmp/checks.json').read_text()) if (tmp / 'tmp/checks.json').exists() else []
        return r, status, checks_json


def check_file(lane='plain', paths='', extra=''):
    return (f'# argo-ci lane: {lane}\n' + ('# argo-ci image: example.com/x:1\n' if lane == 'plain' else '') +
            (f'# argo-ci paths: {paths}\n' if paths else '') + extra + 'true\n')


HOST = 'pull-host-1[bot]'


def posts(*rows):
    """GitHub's list, newest first, of (login, context, state, description[, link]), given oldest first."""
    return [{'id': i, 'context': c, 'state': s, 'description': d, 'creator': {'login': who},
             'target_url': (link or [''])[0]}
            for i, (who, c, s, d, *link) in enumerate(rows, 1)][::-1]


class KeptTests(Base):
    """A run started by github-poller's takeover keeps what the pull host already passed (#48)."""
    BASE = {'README.md': 'x', 'pyproject.toml': '[project]'}
    PR = {'docs/guide.md': 'changed'}
    CLAIM = (HOST, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:41:07Z')
    LONG = (HOST, 'argo-ci/long', 'success', 'pull-host-1: passed in 32m1s')
    TOOK = ('ci[bot]', 'argo-ci/all', 'pending', 'cluster: took over from pull-host-1 10:20:00Z')
    KEPT = 'success|argo-ci/long|Kept from the pull host: pull-host-1: passed in 32m1s'
    FILES = {f'octo-org.octo-repo.{n}.sh': check_file() for n in ('long', 'docs')}
    LINK = 'https://argo.example/workflows/argo-ci/ci-run-1?uid=uid-1'

    def clone(self, *rows, files=None, **kw):
        kw.setdefault('statuses', posts(*rows))
        r, status, ran = run_clone(self.rx.url, files or self.FILES, self.PR, self.BASE, **{'route_login': HOST, **kw})
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return status, sorted(c['name'] for c in ran)

    def runs_all(self, *rows, **kw):
        status, ran = self.clone(*rows, **kw)
        self.assertIn('long', ran, status)
        self.assertFalse([l for l in status if 'Kept' in l], status)

    def test_a_takeover_runs_only_what_the_pull_host_has_not_passed_and_all_sums_both(self):
        status, ran = self.clone(self.CLAIM, self.LONG, (HOST, 'argo-ci/docs', 'pending', 'pull-host-1: queued'), self.TOOK)
        self.assertEqual(ran, ['docs'])
        self.assertIn(self.KEPT, status)
        self.assertNotIn('pending|argo-ci/long|Waiting to run in test', status)
        self.assertEqual([(e['type'], e['reason_text']) for e in events(self.rx) if e['check'] == 'long'],
                         [('passed', 'Kept from the pull host: pull-host-1: passed in 32m1s')])
        # The run's finish, on what the clone posted and then docs's own result.
        for state, want in (('success', 'success|argo-ci/all|All 2 checks passed'), ('failure', 'failure|argo-ci/all|Not passed: docs')):
            mine = [('ci[bot]', c, s, d, self.LINK) for s, c, d in (l.split('|', 2) for l in status)]
            sts = posts(*mine, ('ci[bot]', 'argo-ci/docs', state, 'x', self.LINK))
            _, lines, _ = run_github(self.rx.url, 'finish', statuses=sts, run='Succeeded')
            self.assertIn(want, lines)

    def test_a_result_that_is_not_a_pass_runs_again(self):
        for state, desc in (('failure', 'pull-host-1: failed (exit 1) in 2m'), ('error', 'pull-host-1: error: stopped'),
                            ('pending', 'pull-host-1: running'), ('success', 'report-only: failed (exit 1) in 2m'),
                            ('success', 'nothing changed under x/**')):
            with self.subTest(desc):
                self.runs_all(self.CLAIM, (HOST, 'argo-ci/long', state, desc), self.TOOK)

    def test_only_the_newest_status_counts_and_only_the_pull_hosts(self):
        self.runs_all(self.CLAIM, self.LONG, (HOST, 'argo-ci/long', 'pending', 'pull-host-1: queued'), self.TOOK)
        self.runs_all(self.CLAIM, ('ci[bot]', 'argo-ci/long', 'success', 'Passed'), self.TOOK)

    def test_a_rerun_runs_every_check(self):
        asked = 'cluster: took over from pull-host-1[bot] 10:20:00Z, rerun comment 77'
        self.runs_all(self.CLAIM, self.LONG, ('ci[bot]', 'argo-ci/all', 'pending', asked))
        self.runs_all(self.CLAIM, self.LONG, self.TOOK, ('ci[bot]', 'argo-ci/all', 'pending', 'Re-run asked in comment 77'))
        # The pull host answered a rerun, which had not reached this Check yet when it was taken over.
        self.runs_all(self.CLAIM, self.LONG, (HOST, 'argo-ci/all', 'success', 'pull-host-1: 2 of 2 checks passed'),
                      (HOST, 'argo-ci/all', 'pending', 'pull-host-1: claimed 11:00:00Z, rerun 77'), self.TOOK)

    def test_without_a_takeover_or_the_route_nothing_is_kept(self):
        self.runs_all(self.CLAIM, self.LONG)
        self.runs_all(self.CLAIM, self.LONG, self.TOOK, route_login='')

    def test_a_clone_tried_again_keeps_the_same_checks(self):
        status, ran = self.clone(self.CLAIM, self.LONG, self.TOOK,
                                 ('ci[bot]', 'argo-ci/long', 'success', 'Kept from the pull host: x', self.LINK),
                                 ('ci[bot]', 'argo-ci/all', 'pending', 'Waiting for the other argo-ci checks', self.LINK))
        self.assertEqual(ran, ['docs'])
        self.assertIn(self.KEPT, status)

    def test_the_pull_hosts_key_must_be_this_checks(self):
        # The pull host's key is of the head's own files; its salt is the name, the file's sha256 and
        # <lane>:<image> (ci-pull-agent, "reuse"). The base has moved, so the merge's tree is another.
        import hashlib
        sha = lambda t: hashlib.sha256(t.encode()).hexdigest()
        text = self.FILES['octo-org.octo-repo.long.sh']

        def keyed(image, script=text, after=False):
            def make(remote, head):
                (remote / 'moved').write_text('x')
                git('add', '.', cwd=remote)
                git('commit', '-q', '-m', 'base moved', cwd=remote)
                git('checkout', '-q', '-B', 'merging', 'main', cwd=remote)
                git('merge', '-q', '--no-ff', '-m', 'merge', 'pr', cwd=remote)
                git('update-ref', 'refs/pull/7/merge', 'HEAD', cwd=remote)
                git('checkout', '-q', 'main', cwd=remote)
                tree = git('rev-parse', f'{head}^{{tree}}', cwd=remote)
                self.assertNotEqual(tree, git('rev-parse', 'merging^{tree}', cwd=remote))
                key = (HOST, 'argo-ci-key/long', 'success', sha(f'long\n{sha(script)}\nplain:{image}\n{tree}\n'))
                return posts(self.CLAIM, *([self.LONG, key] if after else [key, self.LONG]), self.TOOK)
            return make
        self.assertIn(self.KEPT, self.clone(statuses=keyed('example.com/x:1'))[0])
        for other in (keyed('example.com/x:2'), keyed('example.com/x:1', script=text + '# older'), keyed('example.com/x:1', after=True)):
            status, ran = self.clone(statuses=other)
            self.assertEqual(ran, ['docs', 'long'], status)
        self.runs_all(self.CLAIM, (HOST, 'argo-ci-key/long', 'success', 'no key: unread'), self.LONG, self.TOOK)

    def test_a_kept_check_needs_no_lane_but_one_that_publishes_runs(self):
        vm = lambda extra: {**self.FILES, 'octo-org.octo-repo.long.sh': check_file(lane='vm', extra=extra)}
        status, ran = self.clone(self.CLAIM, self.LONG, self.TOOK, files=vm(''))
        self.assertIn(self.KEPT, status)
        self.runs_all(self.CLAIM, self.LONG, self.TOOK, files=vm('# argo-ci publish: ci/image\n'), vm_lane='on')


class SkipTests(Base):
    BASE = {'README.md': 'x', 'pyproject.toml': '[project]'}
    PR = {'docs/guide.md': 'changed'}

    def clone(self, checks, **kw):
        r, status, ran = run_clone(self.rx.url, checks, self.PR, self.BASE, **kw)
        self.assertEqual(r.returncode, 0, r.stderr + r.stdout)
        return {e['check']: e for e in events(self.rx)}, status, ran

    def test_a_check_whose_paths_did_not_change_is_skipped_with_its_reason(self):
        got, _, ran = self.clone({
            'octo-org.octo-repo.docs.sh': check_file(paths='docs/**'),
            'octo-org.octo-repo.golang.sh': check_file(paths='**.go')})
        self.assertEqual([c['name'] for c in ran], ['docs'])
        self.assertEqual({k: (e['type'], e['reason_code'], e['ring'], e['lane']) for k, e in got.items() if k == 'golang'},
                         {'golang': ('skipped', 'no_changed_file', 'repo', 'plain')})
        self.assertIn('**.go', got['golang']['reason_text'])

    def test_a_ring_check_on_a_lane_that_is_off_in_report_mode_is_skipped(self):
        got, _, ran = self.clone({'_org.audit.sh': check_file(lane='vm'), 'octo-org.octo-repo.docs.sh': check_file()})
        self.assertEqual((got['audit']['type'], got['audit']['reason_code'], got['audit']['ring']), ('skipped', 'lane_off_report_only', 'org'))

    def test_a_repos_own_check_on_a_lane_that_is_off_is_failed_not_skipped(self):
        got, status, _ = self.clone({'octo-org.octo-repo.e2e.sh': check_file(lane='vm'), 'octo-org.octo-repo.docs.sh': check_file()})
        self.assertIn('failure|argo-ci/e2e|VM lane not available', status)
        self.assertEqual((got['e2e']['type'], got['e2e']['reason_text'], got['e2e']['ring']), ('failed', 'VM lane not available', 'repo'))

    def test_an_enforced_ring_check_on_a_lane_that_is_off_is_failed(self):
        got, _, _ = self.clone({'_org.audit.sh': check_file(lane='vm'), 'octo-org.octo-repo.docs.sh': check_file()}, ring_mode='enforce')
        self.assertEqual(got['audit']['type'], 'failed')

    def test_a_type_with_no_check_is_skipped_with_that_reason(self):
        got, _, _ = self.clone({'octo-org.octo-repo.docs.sh': check_file()})
        self.assertEqual((got['_type-python']['type'], got['_type-python']['reason_code'], got['_type-python']['ring']),
                         ('skipped', 'no_check_of_type', 'type'))

    def test_a_type_that_has_a_check_is_not_skipped(self):
        got, _, _ = self.clone({'_type-python.lint.sh': check_file(paths='**'), 'octo-org.octo-repo.docs.sh': check_file()})
        self.assertNotIn('_type-python', got)

    def test_the_default_branch_skips_nothing_by_path(self):
        r, _, ran = run_clone(self.rx.url, {'octo-org.octo-repo.golang.sh': check_file(paths='**.go')}, self.PR, self.BASE, ref='main')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([c['name'] for c in ran], ['golang'])
        self.assertEqual(self.rx.requests, [])

    def test_a_ring_check_the_repos_own_check_covers_is_skipped_on_a_pull_request(self):
        got, _, ran = self.clone({'_org.secret-scan.sh': check_file(extra='# argo-ci pr-skip-when: gitleaks\n'),
                                  'octo-org.octo-repo.gitleaks.sh': check_file()})
        self.assertEqual([c['name'] for c in ran], ['gitleaks'])
        e = got['secret-scan']
        self.assertEqual((e['type'], e['reason_code'], e['ring'], e['lane']), ('skipped', 'covered_by_repo_check', 'org', 'plain'))
        self.assertIn('own gitleaks Check', e['reason_text'])

    def test_a_ring_check_runs_on_a_pull_request_of_a_repo_without_the_covering_check(self):
        got, _, ran = self.clone({'_org.secret-scan.sh': check_file(extra='# argo-ci pr-skip-when: gitleaks\n'),
                                  'octo-org.octo-repo.docs.sh': check_file()})
        self.assertEqual(sorted(c['name'] for c in ran), ['docs', 'secret-scan'])
        self.assertNotEqual(got.get('secret-scan', {}).get('type'), 'skipped')

    def test_a_branch_push_runs_a_ring_check_the_repo_covers_on_pull_requests(self):
        r, _, ran = run_clone(self.rx.url, {'_org.secret-scan.sh': check_file(extra='# argo-ci pr-skip-when: gitleaks\n'),
                                            'octo-org.octo-repo.gitleaks.sh': check_file()}, self.PR, self.BASE, ref='main')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(c['name'] for c in ran), ['gitleaks', 'secret-scan'])

    # A run of only some Checks (repo-ci's only): the pull host posted
    # "<name>: needs the cluster" on each, so one this run skips must still
    # get a final Status, or the pull host waits for it (backup review of #1264).
    def test_a_handed_over_check_skipped_by_paths_is_answered_as_skipped(self):
        got, status, ran = self.clone({'octo-org.octo-repo.golang.sh': check_file(paths='**.go'),
                                       'octo-org.octo-repo.docs.sh': check_file()}, only='golang')
        self.assertEqual(ran, [])
        self.assertIn('success|argo-ci/golang|Skipped: nothing changed under **.go', status)
        self.assertEqual(got['golang']['reason_code'], 'no_changed_file')
        self.assertFalse([l for l in status if '|argo-ci/docs|' in l], status)

    def test_a_handed_over_ring_check_on_a_lane_that_is_off_is_answered_as_skipped(self):
        _, status, _ = self.clone({'_org.audit.sh': check_file(lane='vm'), 'octo-org.octo-repo.docs.sh': check_file()},
                                  only='audit')
        self.assertIn('success|argo-ci/audit|Skipped: the vm lane is off and this Check is report-only', status)

    def test_a_handed_over_ring_check_the_repo_covers_is_answered_as_skipped(self):
        _, status, _ = self.clone({'_org.secret-scan.sh': check_file(extra='# argo-ci pr-skip-when: gitleaks\n'),
                                   'octo-org.octo-repo.gitleaks.sh': check_file()}, only='secret-scan')
        line = next(l for l in status if l.startswith('success|argo-ci/secret-scan|'))
        self.assertIn('Skipped: ', line)
        self.assertIn('own gitleaks Check', line)

    def test_a_run_of_only_some_checks_runs_just_the_ones_handed_over(self):
        got, status, ran = self.clone({'octo-org.octo-repo.golang.sh': check_file(),
                                       'octo-org.octo-repo.docs.sh': check_file()}, only='docs')
        self.assertEqual([c['name'] for c in ran], ['docs'])
        self.assertNotIn('golang', got)
        self.assertFalse([l for l in status if '|argo-ci/golang|' in l], status)

    def test_a_handed_over_check_the_cluster_has_none_of_fails_and_is_recorded_as_failed(self):
        # the Status alone left the Run Record without the Check.
        got, status, ran = self.clone({'octo-org.octo-repo.docs.sh': check_file()}, only='docs windows')
        self.assertEqual([c['name'] for c in ran], ['docs'])
        self.assertIn('failure|argo-ci/windows|Not run: the cluster has no Check windows', status)
        e = got['windows']
        self.assertEqual((e['type'], e['reason_text'], e['ring'], e['report_only']),
                         ('failed', 'Not run: the cluster has no Check windows', 'repo', False))

    def test_a_skipped_check_nobody_handed_over_posts_no_status_of_its_own(self):
        _, status, _ = self.clone({'octo-org.octo-repo.golang.sh': check_file(paths='**.go'),
                                   'octo-org.octo-repo.docs.sh': check_file()})
        self.assertFalse([l for l in status if '|argo-ci/golang|' in l], status)

    def test_sending_off_the_clone_step_runs_as_before(self):
        r, status, ran = run_clone(self.rx.url, {'octo-org.octo-repo.golang.sh': check_file(paths='**.go'),
                                                 'octo-org.octo-repo.docs.sh': check_file()}, self.PR, self.BASE, send='0')
        self.assertEqual((r.returncode, self.rx.requests, [c['name'] for c in ran]), (0, [], ['docs']))

    def test_a_service_that_is_down_never_fails_the_clone(self):
        r, _, ran = run_clone('http://127.0.0.1:1', {'octo-org.octo-repo.golang.sh': check_file(paths='**.go'),
                                                    'octo-org.octo-repo.docs.sh': check_file()}, self.PR, self.BASE)
        self.assertEqual((r.returncode, [c['name'] for c in ran]), (0, ['docs']))


WORDS = ('# argo-ci name: Secret scan\n# argo-ci looks-for: Keys committed by mistake.\n'
         '# argo-ci plain: Reads every changed file.\n# argo-ci plain: Fails on a {{token}} "match".\n')


class WordsTests(Base):
    BASE = SkipTests.BASE
    PR = SkipTests.PR
    clone = SkipTests.clone

    def test_a_skipped_check_carries_its_words_and_band(self):
        got, _, _ = self.clone({'_org.audit.sh': check_file(lane='vm', extra=WORDS), 'octo-org.octo-repo.docs.sh': check_file()})
        self.assertEqual({k: got['audit'][k] for k in ('name', 'looks_for', 'plain', 'band')}, {
            'name': 'Secret scan', 'looks_for': 'Keys committed by mistake.',
            'plain': 'Reads every changed file. Fails on a token match.', 'band': 'every repo'})

    def test_a_check_without_header_lines_sends_no_words_but_still_its_band(self):
        got, _, _ = self.clone({'octo-org.octo-repo.golang.sh': check_file(paths='**.go'), 'octo-org.octo-repo.docs.sh': check_file()})
        self.assertEqual(('name' in got['golang'], 'plain' in got['golang'], got['golang']['band']), (False, False, 'this repo only'))

    def test_the_band_follows_the_ring(self):
        got, _, _ = self.clone({'_type-python.lint.sh': check_file(paths='**.go'), 'octo-org.octo-repo.docs.sh': check_file(),
                                '_org.audit.sh': check_file(paths='**.go')})
        self.assertEqual((got['lint']['band'], got['audit']['band']), ('repos like this one', 'every repo'))

    def test_a_type_with_no_check_is_in_the_type_band(self):
        got, _, _ = self.clone({'octo-org.octo-repo.docs.sh': check_file()})
        self.assertEqual(got['_type-python']['band'], 'repos like this one')

    def test_a_check_that_will_run_carries_its_words_for_the_queued_event(self):
        _, _, ran = self.clone({'octo-org.octo-repo.docs.sh': check_file(extra=WORDS)})
        [c] = ran
        self.assertEqual((c['label'], c['looks'], c['band']), ('Secret scan', 'Keys committed by mistake.', 'this repo only'))
        self.assertEqual(c['plain'], 'Reads every changed file. Fails on a token match.')

    def test_a_long_word_is_cut_to_what_the_service_accepts(self):
        got, _, _ = self.clone({'_org.audit.sh': check_file(lane='vm', extra='# argo-ci name: ' + 'n' * 300 + '\n'),
                                'octo-org.octo-repo.docs.sh': check_file()})
        self.assertEqual(len(got['audit']['name']), 128)

    def test_the_queued_event_carries_the_words_of_the_check_json(self):
        checks = json.dumps([{'name': 'lint', 'ring': 'repo', 'lane': 'plain', 'runon': '', 'label': 'Lint', 'looks': 'Style slips.',
                              'plain': 'Reads the code.', 'band': 'this repo only'}])
        self.go('pending', checks=checks)
        [e] = events(self.rx)
        self.assertEqual((e['name'], e['looks_for'], e['plain'], e['band']), ('Lint', 'Style slips.', 'Reads the code.', 'this repo only'))



class FlakySecondsTests(Base):
    """Flaky seconds (CI speed 18, #834): a Check on the flaky list says how
    long it ran, per Check and Lane, whatever its result."""

    OUT = Path('/tmp/flaky-seconds')

    def report(self, **kw):
        self.OUT.unlink(missing_ok=True)
        self.go('report', check='lint', **kw)
        value = self.OUT.read_text().strip() if self.OUT.exists() else ''
        self.OUT.unlink(missing_ok=True)
        return value

    def test_a_check_on_the_flaky_list_gives_its_seconds_passed_or_failed(self):
        for rc in ('0', '1'):
            with self.subTest(rc=rc):
                self.assertEqual(self.report(rc=rc, flaky='1', lane='pull-host-1', **{'check-seconds': '312'}), '312')

    def test_a_check_not_on_the_list_or_with_no_lane_or_seconds_gives_none(self):
        self.assertEqual(self.report(rc='1', lane='plain', **{'check-seconds': '40'}), '')
        self.assertEqual(self.report(rc='1', flaky='1', **{'check-seconds': '40'}), '')
        self.assertEqual(self.report(rc='1', flaky='1', lane='plain'), '')
        self.assertEqual(self.report(rc='1', flaky='1', lane='plain', **{'check-seconds': 'soon'}), '')

    def test_the_metric_is_per_check_and_lane_from_that_output(self):
        [m] = [m for m in GITHUB['metrics']['prometheus'] if m['name'] == 'ci_flaky_seconds']
        self.assertEqual({x['key']: x['value'] for x in m['labels']},
                         {'repo': '{{workflow.parameters.repo}}', 'check': '{{inputs.parameters.check}}',
                          'lane': '{{inputs.parameters.lane}}', 'install': '$(INSTALL_NAME)'})
        self.assertEqual((m['when'], m['histogram']['value']),
                         ("'{{outputs.parameters.flaky-seconds}}' != ''", '{{outputs.parameters.flaky-seconds}}'))
        [out] = [o for o in GITHUB['outputs']['parameters'] if o['name'] == 'flaky-seconds']
        self.assertEqual(out['valueFrom'], {'path': str(self.OUT), 'default': ''})

    def test_every_check_report_passes_its_lane_and_seconds(self):
        # Each Lane's report step: plain, vm, vm publish (and its release
        # mode's report-release), sandbox, and the host offers.
        found = []
        for name in ('repo-ci.yaml', 'repo-ci-vm.yaml'):
            for t in load(name)['spec']['templates']:
                for group in t.get('steps') or []:
                    for step in group:
                        args = {a['name']: a.get('value') for a in (step.get('arguments') or {}).get('parameters') or []}
                        if args.get('action') == 'report' and 'rc' in args:
                            found.append((t['name'], args.get('lane'), args.get('check-seconds', '')))
        self.assertEqual(len(found), 8, found)
        for tname, lane, secs in found:
            self.assertTrue(lane, tname)
            self.assertRegex(secs, r'^\{\{steps\.(run|route)\.outputs\.parameters\.phase_check\}\}$', tname)


if __name__ == '__main__':
    unittest.main()
