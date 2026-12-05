"""The Pull Lane router's route step tells the Run Record what happens to a Check offered to a host.

The router's own script runs under sh with a stub Kubernetes API (a `curl`
ahead of the real one on PATH) and a stub Run Record that keeps what it gets.
Time is a fake clock that the stub `sleep` moves, so a 3-minute wait for a
claim takes no time.
"""
import base64
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import threading
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'
ROUTER = yaml.safe_load((ENGINE / 'components/pull-lane/router.yaml').read_text())
SOURCE = next(t for t in ROUTER['spec']['templates'] if t['name'] == 'route')['script']['source']
SCRIPTS = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']
HEAD = 'b' * 40
NOW = 1792141200

# What the stub Kubernetes API does. The router makes a Job, polls it for the
# Agent's claim, then for its report.
KUBE_STUB = r'''#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
url = next((a for a in args if a.startswith('http')), '')
if '127.0.0.1' in url:
    os.execv('/usr/bin/curl', ['curl'] + args)
if 'kubernetes.default.svc' not in url:
    sys.exit(0)
scenario = json.load(open(os.environ['SCENARIO']))
method = args[args.index('-X') + 1] if '-X' in args else 'GET'
if method == 'POST':
    out = args[args.index('-o') + 1]
    code = scenario.get('make', 201)
    open(os.path.join(os.path.dirname(os.environ['SCENARIO']), 'posted.json'), 'w').write(sys.stdin.read())
    open(out, 'w').write(json.dumps({'message': scenario.get('make_message', '')}))
    if code == 'fail':
        sys.exit(7)
    print(code, end='')
elif method == 'DELETE':
    # Every delete is written down; one with a resourceVersion precondition
    # is refused (409) when the scenario's Agent claims just before it lands.
    here = os.path.dirname(os.environ['SCENARIO'])
    body = args[args.index('--data') + 1] if '--data' in args else ''
    with open(os.path.join(here, 'deletes'), 'a') as f:
        f.write(body + '\n')
    if body and scenario.get('late_claim'):
        open(os.path.join(here, 'claimed'), 'w').close()
        print(409, end='')
    elif '-w' in args:
        print(200, end='')
elif method == 'GET':
    nodes = []
    late = os.path.exists(os.path.join(os.path.dirname(os.environ['SCENARIO']), 'claimed'))
    if scenario.get('claim', True) or late:
        nodes.append({'displayName': 'claim', 'phase': 'Succeeded', 'outputs': {'parameters': [{'value': 'pull-host-1-agent'}]}})
    if scenario.get('result') is not None:
        nodes.append({'displayName': 'report', 'outputs': {'parameters': [{'name': 'result', 'value': scenario['result']}]}})
    body = json.dumps({'metadata': {'resourceVersion': '41' if late else '40'}, 'status': {'phase': 'Succeeded', 'nodes': nodes}})
    if '-o' in args:
        open(args[args.index('-o') + 1], 'w').write(body)
        if '-w' in args:
            print(scenario.get('get', 200), end='')
    else:
        print(body)
'''

DATE_STUB = '''#!/bin/sh
if [ "$1" = +%s ]; then
  echo $((NOW + $(cat "$CLOCK" 2>/dev/null || echo 0)))
else
  exec /usr/bin/date "$@"
fi
'''

SLEEP_STUB = '''#!/bin/sh
echo $(($(cat "$CLOCK" 2>/dev/null || echo 0) + ${1%%.*})) >"$CLOCK"
'''

GITHUB_STUB = '''API=https://api.github.invalid
timeout_minutes() { echo 5; }
repo_token() { echo token; }
archive_url() { echo https://github.invalid/archive.tgz; }
'''


class Receiver:
    """A stub Run Record: keeps each event it is sent and answers `status`."""

    def __init__(self, status=201):
        self.events = []
        receiver = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers['Content-Length']))
                receiver.events.append(json.loads(body))
                self.send_response(status)
                self.send_header('Content-Length', '2')
                self.end_headers()
                self.wfile.write(b'{}')

            def log_message(self, *args):
                pass

        self.server = HTTPServer(('127.0.0.1', 0), Handler)
        self.url = f'http://127.0.0.1:{self.server.server_address[1]}'
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def agent_result(**result):
    return base64.urlsafe_b64encode(json.dumps(result).encode()).decode().rstrip('=')


def route(rx, scenario, send='1', ref='pull/7/head', attempt=1, url=None):
    """Runs the route script once. Returns the files it leaves for Argo's outputs."""
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        for sub in ('tmp', 'ci-scripts', 'ci-checks', 'bin', 'sa'):
            (d / sub).mkdir()
        (d / 'ci-scripts/github.sh').write_text(GITHUB_STUB)
        (d / 'ci-scripts/record.sh').write_text(SCRIPTS['record.sh'])
        (d / 'ci-scripts/dep-reason.sh').write_text(SCRIPTS['dep-reason.sh'])
        (d / 'ci-scripts/check-result.sh').write_text(SCRIPTS['check-result.sh'].replace('/tmp/', f'{d}/tmp/'))
        (d / 'ci-checks/lint.sh').write_text('echo lint\n')
        (d / 'ci-checks/tools.sh').write_text('echo tools\n')
        (d / 'sa/namespace').write_text('argo-ci')
        (d / 'sa/token').write_text('t')
        (d / 'sa/ca.crt').write_text('')
        (d / 'scenario.json').write_text(json.dumps(scenario))
        for name, text in (('curl', KUBE_STUB), ('date', DATE_STUB), ('sleep', SLEEP_STUB)):
            p = d / 'bin' / name
            p.write_text(text)
            p.chmod(p.stat().st_mode | stat.S_IEXEC)
        source = (SOURCE.replace('/tmp/', '@TMP@/').replace('/ci-scripts', '@SCRIPTS@').replace('/ci-checks/', '@CHECKS@/')
                  .replace('/var/run/secrets/kubernetes.io/serviceaccount', '@SA@')
                  .replace('@TMP@', f'{d}/tmp').replace('@SCRIPTS@', f'{d}/ci-scripts')
                  .replace('@CHECKS@', f'{d}/ci-checks').replace('@SA@', f'{d}/sa'))
        env = {'PATH': f'{d}/bin:/usr/bin:/bin', 'NOW': str(NOW), 'CLOCK': str(d / 'clock'), 'SCENARIO': str(d / 'scenario.json'),
               'POD': 'ci-run-lint-route-1', 'REPO': 'octo-org/octo-repo', 'TESTED': 'c' * 40, 'SHA': HEAD, 'REF': ref,
               'NAME': 'lint', 'FETCH': '', 'FILE': 'lint.sh', 'IMAGE': 'img', 'SERVICES': '[]', 'LANE': 'pull-host-1',
               'SHARD': '', 'SHARDS': '', 'SINCE': '', 'WAIT_SECONDS': '0', 'RUN': 'run-1', 'ATTEMPT': str(attempt), 'RUN_UID': 'uid-1', 'RUN_CREATED': str(NOW - 20),
               'DEP_NOTES': str(d / 'tmp/dep-notes'), 'RECORD_URL': url or rx.url, 'RECORD_FAILURES_FILE': str(d / 'tmp/record-failures'), 'RECORD_RETRY_DELAY': '0'}
        if send is not None:
            env['RECORD_SEND'] = send
        r = subprocess.run(['sh', '-c', source], env=env, capture_output=True, text=True, timeout=120)
        out = {p.name: p.read_text() for p in (d / 'tmp').iterdir() if p.name in
               ('fallback', 'rc', 'why', 'time-to-start', 'record-failures', 'deps', 'phase-vm', 'phase-download', 'phase-pull')}
        if (d / 'posted.json').exists():
            out['posted'] = (d / 'posted.json').read_text()
        if (d / 'deletes').exists():
            out['deletes'] = (d / 'deletes').read_text().splitlines()
        return r, out


def shape(rx):
    return [(e['type'], e.get('reason_code'), e.get('reason_text', '')) for e in rx.events]


class ClaimedTests(unittest.TestCase):
    def setUp(self):
        self.rx = Receiver()
        self.addCleanup(self.rx.close)

    def test_claimed_and_passed_is_queued_then_running_then_passed(self):
        r, out = route(self.rx, {'result': agent_result(exit_code=0, log='ok\n')})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([e['type'] for e in self.rx.events], ['queued', 'running', 'passed'])
        queued, running, passed = self.rx.events
        self.assertEqual((queued['reason_code'], queued['reason_text']),
                         ('agent_unclaimed', "its host's Agent has not claimed it"))
        for e in self.rx.events:
            self.assertEqual((e['repo'], e['pr'], e['head'], e['check'], e['run'], e['attempt'], e['lane'], e['host']),
                             ('octo-org/octo-repo', 7, HEAD, 'lint', 'run-1', 1, 'pull-host-1', 'pull-host-1'))
            self.assertEqual(e['key'], f"run-1/lint/1/{e['type']}")
            if e['type'] != 'queued':
                self.assertNotIn('reason_code', e)
        self.assertEqual(out['fallback'].strip(), '')

    def test_the_job_names_its_repo_and_check_so_the_agent_can_label_its_metrics(self):
        r, out = route(self.rx, {'result': agent_result(exit_code=0, log='ok\n')})
        self.assertEqual(r.returncode, 0, r.stderr)
        job = json.loads(json.loads(out['posted'])['metadata']['annotations']['ci-pull-agent/job'])
        self.assertEqual((job['repo'], job['check']), ('octo-org/octo-repo', 'lint'))

    def test_the_agents_getting_ready_times_ride_on_the_result(self):
        route(self.rx, {'result': agent_result(exit_code=0, log='ok\n', download_seconds=4.5, pull_seconds=0)})
        passed = self.rx.events[-1]
        self.assertEqual((passed['type'], passed['download_seconds'], passed['pull_seconds']), ('passed', 4.5, 0))
        self.assertNotIn('download_seconds', self.rx.events[0])

    def test_a_check_that_broke_while_getting_ready_keeps_the_times(self):
        route(self.rx, {'result': agent_result(exit_code=125, log='no image\n', download_seconds=4.5, pull_seconds=12)})
        broke = self.rx.events[-1]
        self.assertEqual((broke['type'], broke['download_seconds'], broke['pull_seconds']), ('broke', 4.5, 12))

    def test_the_agents_vm_boot_time_is_the_vm_phase(self):
        # CI speed 3 (#836): ci_phase_seconds{phase="vm"} reads phase_vm.
        r, out = route(self.rx, {'result': agent_result(exit_code=0, log='ok\n', boot_seconds=12.6)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(out.get('phase-vm', '').strip(), '13')
        route_t = next(t for t in ROUTER['spec']['templates'] if t['name'] == 'route')
        vm = [m for m in route_t['metrics']['prometheus']
              if {'key': 'phase', 'value': 'vm'} in m.get('labels', [])]
        self.assertEqual([(m['name'], m['histogram']['value']) for m in vm],
                         [('ci_phase_seconds', '{{outputs.parameters.phase_vm}}')])

    def test_a_job_with_no_vm_boot_time_has_no_vm_phase(self):
        for result in (agent_result(exit_code=0, log='ok\n'), agent_result(exit_code=0, log='ok\n', boot_seconds='soon')):
            with self.subTest(result=result):
                r, out = route(self.rx, {'result': result})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn('phase-vm', out)

    def test_the_agents_download_and_pull_times_are_their_phases(self):
        # CI speed 18 (#834): ci_phase_seconds{phase="download"|"pull"} on the host's Lane.
        r, out = route(self.rx, {'result': agent_result(exit_code=1, log='Error: boom\n', download_seconds=4.5, pull_seconds=0)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((out.get('phase-download', '').strip(), out.get('phase-pull', '').strip()), ('5', '0'))
        route_t = next(t for t in ROUTER['spec']['templates'] if t['name'] == 'route')
        for phase in ('download', 'pull'):
            got = [(m['name'], m['histogram']['value'], m['labels'][2]['value']) for m in route_t['metrics']['prometheus']
                   if {'key': 'phase', 'value': phase} in m.get('labels', [])]
            self.assertEqual(got, [('ci_phase_seconds', f'{{{{outputs.parameters.phase_{phase}}}}}', '{{inputs.parameters.lane}}')])

    def test_a_check_that_broke_while_getting_ready_keeps_its_download_time(self):
        r, out = route(self.rx, {'result': agent_result(exit_code=125, log='no image\n', download_seconds=30, pull_seconds=61.2)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual((out.get('phase-download', '').strip(), out.get('phase-pull', '').strip()), ('30', '61'))

    def test_no_or_bad_times_give_no_download_or_pull_phase(self):
        for result in (agent_result(exit_code=0, log='ok\n'), agent_result(exit_code=0, log='ok\n', download_seconds='soon', pull_seconds='.')):
            with self.subTest(result=result):
                r, out = route(self.rx, {'result': result})
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertNotIn('phase-download', out)
                self.assertNotIn('phase-pull', out)

    def test_an_agent_that_sends_no_times_sends_none(self):
        route(self.rx, {'result': agent_result(exit_code=1, log='Error: boom\n')})
        failed = self.rx.events[-1]
        self.assertEqual(failed['type'], 'failed')
        self.assertNotIn('download_seconds', failed)
        self.assertNotIn('pull_seconds', failed)

    def test_a_failed_check_is_failed_with_its_status_line(self):
        r, out = route(self.rx, {'result': agent_result(exit_code=1, log='Error: boom\n')})
        self.assertEqual([e['type'] for e in self.rx.events], ['queued', 'running', 'failed'])
        self.assertEqual(self.rx.events[-1]['reason_text'], 'Error: boom')
        self.assertEqual(out['fallback'].strip(), '')

    def test_a_passed_or_failed_attempt_is_never_a_fallback(self):
        route(self.rx, {'result': agent_result(exit_code=3, log='x\n')})
        self.assertNotIn('broke', [e['type'] for e in self.rx.events])

    def test_the_attempt_comes_from_the_caller(self):
        route(self.rx, {'result': agent_result(exit_code=0)}, attempt=3)
        self.assertEqual({e['attempt'] for e in self.rx.events}, {3})
        self.assertEqual(self.rx.events[0]['key'], 'run-1/lint/3/queued')


class FallbackTests(unittest.TestCase):
    def setUp(self):
        self.rx = Receiver()
        self.addCleanup(self.rx.close)

    def broke(self):
        return [e for e in self.rx.events if e['type'] == 'broke']

    def test_no_claim_stays_queued_then_broke_with_its_reason_code(self):
        r, out = route(self.rx, {'claim': False})
        self.assertEqual(out['fallback'].strip(), 'no-claim')
        self.assertEqual([e['type'] for e in self.rx.events], ['queued', 'broke'])
        text = self.broke()[0]['reason_text']
        self.assertTrue(text.startswith('fell back to the Sandbox Lane (no-claim): '), text)

    def test_no_claim_deletes_the_job_only_as_it_was_last_read(self):
        r, out = route(self.rx, {'claim': False})
        self.assertEqual(out['fallback'].strip(), 'no-claim')
        # One delete, pinned to the read that found it unclaimed; finish
        # does not delete it again.
        self.assertEqual(out['deletes'], ['{"preconditions": {"resourceVersion": "40"}}'])

    def test_a_claim_that_lands_as_the_3_minutes_run_out_is_kept(self):
        # The Agent claims after the router's last read: the pinned delete is
        # refused, the router reads the claim and waits for the host's result
        # (docs/argo-ci-invariants, finding F4: the Job used to be deleted and
        # the host's run thrown away).
        r, out = route(self.rx, {'claim': False, 'late_claim': True, 'result': agent_result(exit_code=0, log='ok\n')})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(out.get('fallback', '').strip(), '', r.stdout)
        self.assertEqual([e['type'] for e in self.rx.events], ['queued', 'running', 'passed'])
        self.assertIn('claimed the Job as the 3 minutes ran out', r.stdout)

    def test_a_host_that_failed_after_the_claim_is_running_then_broke(self):
        r, out = route(self.rx, {'result': agent_result(exit_code=125, log='podman\n')})
        self.assertEqual(out['fallback'].strip(), 'podman')
        self.assertEqual([e['type'] for e in self.rx.events], ['queued', 'running', 'broke'])
        self.assertIn('(podman)', self.broke()[0]['reason_text'])

    def test_a_booted_vms_exit_125_is_the_checks_own_failure(self):
        # The guest's script exited 125 (a docker run inside the VM, say):
        # the host worked, so the Check failed and nothing falls back.
        r, out = route(self.rx, {'result': agent_result(exit_code=125, log='docker: Error\n', boot_seconds=11.2)})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(out['fallback'].strip(), '')
        self.assertEqual(out['rc'].strip(), '125')
        self.assertEqual([e['type'] for e in self.rx.events], ['queued', 'running', 'failed'])

    def test_exit_125_with_no_or_bad_boot_time_is_still_the_hosts_failure(self):
        for result in (agent_result(exit_code=125, log='podman\n'), agent_result(exit_code=125, log='podman\n', boot_seconds='soon')):
            with self.subTest(result=result):
                rx = Receiver()
                self.addCleanup(rx.close)
                r, out = route(rx, {'result': result})
                self.assertEqual(out['fallback'].strip(), 'podman')

    def test_the_agents_own_error_is_the_reason(self):
        route(self.rx, {'result': agent_result(exit_code=1, error='no podman')})
        self.assertIn('(agent-error)', self.broke()[0]['reason_text'])

    def test_a_job_the_api_refused_was_never_offered_so_it_is_only_broke(self):
        r, out = route(self.rx, {'make': 403, 'make_message': 'denied'})
        self.assertEqual(out['fallback'].strip(), 'refused')
        self.assertEqual([e['type'] for e in self.rx.events], ['broke'])
        self.assertIn('(refused)', self.rx.events[0]['reason_text'])

    def test_a_reason_text_is_short_enough_for_the_service(self):
        route(self.rx, {'make': 403, 'make_message': 'x' * 900})
        self.assertLessEqual(len(self.rx.events[0]['reason_text']), 1024)


class NeverFailsTheCheckTests(unittest.TestCase):
    def test_off_by_default_makes_no_call(self):
        rx = Receiver()
        self.addCleanup(rx.close)
        r, out = route(rx, {'result': agent_result(exit_code=0)}, send=None)
        self.assertEqual((rx.events, r.returncode, out['fallback'].strip(), out['rc'].strip()), ([], 0, '', '0'))

    def test_a_service_that_refuses_every_event_changes_nothing_and_is_counted(self):
        rx = Receiver(status=500)
        self.addCleanup(rx.close)
        r, out = route(rx, {'result': agent_result(exit_code=0)})
        self.assertEqual((r.returncode, out['fallback'].strip(), out['rc'].strip()), (0, '', '0'))
        self.assertEqual(out['record-failures'].strip(), '3')

    def test_a_service_that_is_not_there_changes_nothing(self):
        rx = Receiver()
        self.addCleanup(rx.close)
        r, out = route(rx, {'claim': False}, url='http://127.0.0.1:9')
        self.assertEqual((r.returncode, out['fallback'].strip()), (0, 'no-claim'))

    def test_a_branch_run_has_no_pull_request_so_records_nothing(self):
        rx = Receiver()
        self.addCleanup(rx.close)
        r, out = route(rx, {'result': agent_result(exit_code=0)}, ref='main')
        self.assertEqual((rx.events, out['fallback'].strip()), ([], ''))


class DependencyTests(unittest.TestCase):
    """Health signals #486: what the Kubernetes API answered is the run's `deps` output."""

    def setUp(self):
        self.rx = Receiver()
        self.addCleanup(self.rx.close)

    def test_a_claimed_check_says_the_api_is_fine(self):
        _, out = route(self.rx, {'result': agent_result(rc=0, log='ok')})
        self.assertEqual(json.loads(out['deps']), {'kubernetes-api': 'ok'})

    def test_an_admission_denial_of_the_job_is_named(self):
        _, out = route(self.rx, {'make': 403, 'make_message': 'admission webhook "x" denied the request: no'})
        self.assertEqual(json.loads(out['deps']), {'kubernetes-api': 'admission_denied'})
        self.assertEqual(out['fallback'].strip(), 'refused')

    def test_a_forbidden_write_is_named(self):
        _, out = route(self.rx, {'make': 403, 'make_message': 'workflows is forbidden'})
        self.assertEqual(json.loads(out['deps']), {'kubernetes-api': 'forbidden_403'})

    def test_a_refused_connection_is_other(self):
        _, out = route(self.rx, {'make': 'fail'})
        self.assertEqual(json.loads(out['deps']), {'kubernetes-api': 'other'})


if __name__ == '__main__':
    unittest.main()
