"""Dependency reasons (health signals #476, ticket #477): a failed call to
the Kubernetes API is classified into one reason from a fixed list
(watch/dep-reason.sh), ci-watch and the reconciler publish
argo_ci_dependency_up with it, and the reason replaces the old one in place.

The scripts run for real, with a fake curl in front of PATH that answers
with the status, body and exit code a case names.
"""
import os
from pathlib import Path
import re
import signal
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'
LIB = ENGINE / 'watch/dep-reason.sh'

# argo-ci's fake curl: CASE_FILE holds "<exit code> <http code> <body>", or
# nothing for a good answer (an empty list). -o names where the body goes,
# -w '%{http_code}' asks for the status, like the real calls.
FAKE_CURL = r'''#!/bin/sh
out=; want_code=false
while [ $# -gt 0 ]; do
  case $1 in
    -o) out=$2; shift ;;
    -w) want_code=true; shift ;;
  esac
  shift
done
rc=0; code=200; body='{"items":[]}'
if [ -s "$CASE_FILE" ]; then
  read -r rc code body <"$CASE_FILE"
fi
[ -z "$out" ] || printf '%s' "$body" >"$out"
if [ -z "$out" ]; then printf '%s' "$body"; fi
$want_code && printf '%s' "$code"
exit "$rc"
'''

CASES = [
    # exit, http, body, reason
    (0, 200, '{}', 'ok'),
    (0, 204, '', 'ok'),
    (0, 302, '', 'ok'),
    (28, 0, '', 'timeout'),
    (6, 0, '', 'dns'),
    (35, 0, '', 'tls'),
    (60, 0, '', 'tls'),
    (7, 0, '', 'other'),
    (22, 401, 'Unauthorized', 'unauthorized_401'),
    (22, 403, 'forbidden: User cannot list', 'forbidden_403'),
    (22, 404, 'the server could not find the requested resource', 'not_found_404'),
    (22, 403, 'admission webhook "x.kyverno.svc" denied the request: policy', 'admission_denied'),
    (22, 400, 'admission webhook "x" denied the request', 'admission_denied'),
    (22, 422, 'ValidatingAdmissionPolicy \'p\' with binding \'b\' denied request', 'admission_denied'),
    (22, 500, 'internal error', 'server_5xx'),
    (22, 503, '', 'server_5xx'),
    (22, 418, '', 'other'),
    (0, 0, '', 'other'),
]


def sh(script, env=None, cwd=None):
    return subprocess.run(['sh', '-c', script], env={**os.environ, **(env or {})},
                          capture_output=True, text=True, cwd=cwd)


def kube_fn():
    return re.search(r'^kube\(\) \{\n.*?^\}\n', (ENGINE / 'watch/ci-watch.sh').read_text(), re.S | re.M)[0]


class Sandbox:
    """A directory with the fake curl first on PATH and a ServiceAccount."""

    def __init__(self, test):
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        d = Path(self.dir.name)
        (d / 'bin').mkdir()
        (d / 'bin/curl').write_text(FAKE_CURL)
        (d / 'bin/curl').chmod(0o755)
        (d / 'sa').mkdir()
        (d / 'sa/token').write_text('t')
        (d / 'sa/ca.crt').write_text('c')
        self.path = d
        self.case = d / 'case'

    def answer(self, rc=0, code=200, body='{"items":[]}'):
        self.case.write_text(f'{rc} {code} {body}\n')

    def good(self):
        self.case.write_text('')

    @property
    def env(self):
        return {'PATH': f'{self.path}/bin:' + os.environ['PATH'], 'CASE_FILE': str(self.case),
                'SA': str(self.path / 'sa'), 'API': 'https://api', 'DEP_LIB': str(LIB),
                'DEP_FILE': str(self.path / 'dep')}


class Classifier(unittest.TestCase):
    def test_every_call_gets_its_reason(self):
        for rc, code, body, reason in CASES:
            with self.subTest(rc=rc, code=code, body=body):
                got = subprocess.run(['sh', '-c', f'. {LIB}; dep_reason "$@"', 'x', str(rc), str(code), body],
                                     capture_output=True, text=True).stdout.strip()
                self.assertEqual(got, reason)

    def test_metric_has_one_series_with_its_value(self):
        def metric(reason):
            return sh(f'. {LIB}; dep_metric ci-watch kubernetes-api {reason}').stdout.splitlines()
        self.assertEqual(metric('ok')[-1],
                         'argo_ci_dependency_up{component="ci-watch",dependency="kubernetes-api",reason="ok"} 1')
        self.assertEqual(metric('timeout')[-1],
                         'argo_ci_dependency_up{component="ci-watch",dependency="kubernetes-api",reason="timeout"} 0')
        self.assertEqual(len([l for l in metric('dns') if not l.startswith('#')]), 1)


class CiWatchKube(unittest.TestCase):
    def call(self, sb):
        r = sh(f'. "$DEP_LIB"; {kube_fn()}\nkube https://api/x', sb.env)
        dep = (sb.path / 'dep')
        return r, dep.read_text().strip() if dep.exists() else None

    def test_good_answer_is_printed_and_recorded_ok(self):
        sb = Sandbox(self)
        sb.good()
        r, dep = self.call(sb)
        self.assertEqual((r.returncode, r.stdout, dep), (0, '{"items":[]}', 'ok'))

    def test_each_failure_keeps_its_reason(self):
        for rc, code, body, reason in CASES:
            if reason == 'ok':
                continue
            with self.subTest(reason=reason, code=code):
                sb = Sandbox(self)
                sb.answer(rc, code, body)
                r, dep = self.call(sb)
                self.assertEqual((r.returncode, r.stdout, dep), (1, '', reason))
                self.assertIn(reason, r.stderr)

    def test_a_later_good_call_does_not_hide_a_failure(self):
        sb = Sandbox(self)
        (sb.path / 'dep').write_text('forbidden_403\n')
        sb.good()
        r, dep = self.call(sb)
        self.assertEqual(dep, 'forbidden_403')


class Reconciler(unittest.TestCase):
    def run_once(self, sb):
        www = sb.path / 'www'
        jan = sb.path / 'janitor.sh'
        jan.write_text('echo swept\n')
        env = {**sb.env, 'JANITOR': str(jan), 'PORT': '', 'WWW': str(www), 'ONCE': 'true',
               'NAMESPACES': 'argo-ci', 'DEP_LIB': str(LIB), 'HEAL': ''}
        r = subprocess.run(['sh', str(ENGINE / 'reconciler/reconciler.sh')], env={**os.environ, **env},
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        return (www / 'metrics.txt').read_text()

    def series(self, text):
        return [l for l in text.splitlines() if l.startswith('argo_ci_dependency_up')]

    def test_reads_ok(self):
        sb = Sandbox(self)
        sb.good()
        text = self.run_once(sb)
        self.assertEqual(self.series(text), [
            'argo_ci_dependency_up{component="reconciler",dependency="kubernetes-api",reason="ok"} 1'])
        self.assertIn('argo_ci_reconciler_last_successful_sweep_timestamp_seconds ', text)

    def test_failed_read_has_its_reason_and_no_good_sweep(self):
        for rc, code, body, reason in CASES:
            if reason in ('ok',):
                continue
            with self.subTest(reason=reason):
                sb = Sandbox(self)
                sb.answer(rc, code, body)
                text = self.run_once(sb)
                self.assertEqual(self.series(text), [
                    f'argo_ci_dependency_up{{component="reconciler",dependency="kubernetes-api",reason="{reason}"}} 0'])
                self.assertFalse([l for l in text.splitlines()
                                  if l.startswith('argo_ci_reconciler_last_successful_sweep_timestamp_seconds ')])


class CiWatchLoop(unittest.TestCase):
    """The main loop: a failed read keeps the last numbers, says why, and
    leaves the file's age alone for the liveness probe."""

    def test_failure_after_a_good_read(self):
        sb = Sandbox(self)
        sb.good()
        www = sb.path / 'www'
        # sleep: after the first pass the API starts refusing; after the
        # second the script is stopped.
        (sb.path / 'bin/sleep').write_text(
            '#!/bin/sh\n'
            f'n=$(cat {sb.path}/n 2>/dev/null || echo 0); n=$((n + 1)); echo $n >{sb.path}/n\n'
            f'[ "$n" -ne 1 ] || echo "22 401 Unauthorized" >{sb.case}\n'
            '[ "$n" -lt 2 ] || kill $PPID\n')
        (sb.path / 'bin/sleep').chmod(0o755)
        (sb.path / 'bin/busybox-extras').write_text('#!/bin/sh\nexit 0\n')
        (sb.path / 'bin/busybox-extras').chmod(0o755)
        env = {**os.environ, **sb.env, 'NAMESPACE': 'argo-ci', 'RUN_TEMPLATES': 'repo-ci repo-ci-vm',
               'LIMITS': '', 'WWW': str(www), 'STATE': str(sb.path / 'idle.json'), 'INTERVAL': '1',
               'DONE_STATE': str(sb.path / 'done.json'), 'LAPS': str(sb.path / 'laps')}
        subprocess.run(['sh', str(ENGINE / 'watch/ci-watch.sh')], env=env, capture_output=True, text=True, timeout=60)
        text = (www / 'metrics.txt').read_text()
        series = [l for l in text.splitlines() if l.startswith('argo_ci_dependency_up')]
        self.assertEqual(series, [
            'argo_ci_dependency_up{component="ci-watch",dependency="kubernetes-api",reason="unauthorized_401"} 0'])
        self.assertIn('argo_ci_watch_updated_timestamp_seconds ', text)


class ShortLivedNotes(unittest.TestCase):
    """dep_curl and dep_dump (#483): what the poller and the janitor record
    for ci-watch to publish."""

    def call(self, sb, script, **extra):
        notes = sb.path / 'notes'
        env = {**sb.env, 'DEP_NOTES': str(notes), **extra}
        return sh(f'set -eu; . {LIB}; {script}', env), notes

    def test_a_good_call_prints_the_answer_and_notes_ok(self):
        sb = Sandbox(self)
        sb.good()
        r, notes = self.call(sb, 'dep_curl kubernetes-api https://api/x; dep_dump')
        # The answer is printed as it came (it has no newline), then the notes.
        self.assertEqual(r.stdout, '{"items":[]}{"kubernetes-api": "ok"}\n', r.stderr)

    def test_a_failed_call_returns_22_and_notes_why(self):
        for rc, code, body, reason in CASES:
            if reason == 'ok':
                continue
            with self.subTest(rc=rc, code=code):
                sb = Sandbox(self)
                sb.answer(rc, code, body)
                r, _ = self.call(sb, 'dep_curl github-api https://api/x || echo "returned $?"; dep_dump')
                self.assertEqual(r.stdout.splitlines()[-2:], ['returned 22', '{"github-api": "%s"}' % reason], r.stderr)

    def test_a_failure_sticks_whatever_comes_after_and_the_first_wins(self):
        sb = Sandbox(self)
        r, _ = self.call(sb, 'dep_note github-api ok; dep_note github-api dns; dep_note github-api ok; '
                             'dep_note github-api tls; dep_note kubernetes-api ok; dep_dump')
        self.assertEqual(r.stdout.strip(), '{"github-api": "dns", "kubernetes-api": "ok"}')

    def test_nothing_noted_is_an_empty_object(self):
        sb = Sandbox(self)
        r, _ = self.call(sb, 'dep_dump')
        self.assertEqual(r.stdout.strip(), '{}')

    def test_a_missing_object_still_means_the_api_server_answered(self):
        # DEP_OBJECT=1: a call about one object, which may be gone (404) or
        # changed (409). Still 22, but the dependency is up.
        for code, body in [(404, 'gone'), (409, 'conflict')]:
            with self.subTest(code=code):
                sb = Sandbox(self)
                sb.answer(22, code, body)
                r, _ = self.call(sb, 'DEP_OBJECT=1 dep_curl kubernetes-api https://api/x || echo "returned $?"; dep_dump')
                self.assertEqual(r.stdout.splitlines()[-2:], ['returned 22', '{"kubernetes-api": "ok"}'], r.stderr)

    def test_a_refusal_is_a_failure_even_for_an_object(self):
        for code, body, reason in [(403, 'forbidden', 'forbidden_403'), (401, 'no', 'unauthorized_401'),
                                   (500, 'x', 'server_5xx'),
                                   (400, 'admission webhook "x" denied the request', 'admission_denied')]:
            with self.subTest(code=code):
                sb = Sandbox(self)
                sb.answer(22, code, body)
                r, _ = self.call(sb, 'DEP_OBJECT=1 dep_curl kubernetes-api https://api/x || true; dep_dump')
                self.assertEqual(r.stdout.strip().splitlines()[-1], '{"kubernetes-api": "%s"}' % reason)

    def test_a_connection_that_never_answers_is_a_failure_even_for_an_object(self):
        sb = Sandbox(self)
        sb.answer(28, 0, '')
        r, _ = self.call(sb, 'DEP_OBJECT=1 dep_curl kubernetes-api https://api/x || true; dep_dump')
        self.assertEqual(r.stdout.strip().splitlines()[-1], '{"kubernetes-api": "timeout"}')

    def test_the_copy_in_ci_scripts_is_the_same_file(self):
        import yaml
        copy = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']['dep-reason.sh']
        self.assertEqual(copy, LIB.read_text(), 'scripts.yaml dep-reason.sh must be a copy of watch/dep-reason.sh')


    def test_the_janitor_finds_the_classifier_where_the_reconciler_runs_it(self):
        # ci-reconciler runs janitor.sh with /reconciler (its own copy) and no /ci-scripts.
        self.assertIn('. /reconciler/dep-reason.sh', (ENGINE / 'janitor/janitor.sh').read_text())
        kust = (ENGINE / 'kustomization.yaml').read_text()
        block = kust.split('name: ci-reconciler', 1)[1].split('- name:', 1)[0]
        self.assertIn('dep-reason.sh=watch/dep-reason.sh', block)


if __name__ == '__main__':
    unittest.main()
