"""The VM and Sandbox Lanes' download and time (repo-ci-vm.yaml): source
hands a VM or sandbox pod a token it revokes before the Check, not a
codeload link that expires while the pod waits to start, and a VM slow to
start leaves the Check less time, never the pod's deadline first (17 Oct
2026: media's link expired, then its retry was killed by the
deadline; a sandbox check's link expired while its pod waited 42 minutes
for CPU)."""
import hashlib
import io
import os
import json
import re
from pathlib import Path
import subprocess
import tarfile
import tempfile
import time
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'


class Loader(yaml.SafeLoader):
    pass


Loader.add_constructor('tag:yaml.org,2002:value', Loader.construct_yaml_str)


def github_sh():
    return yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']['github.sh']


def template(name):
    doc = yaml.load((ENGINE / 'repo-ci-vm.yaml').read_text(), Loader=Loader)
    return next(t for t in doc['spec']['templates'] if t['name'] == name)


def write_phases(tmp):
    """The real phases.sh the scripts source, its /tmp/ aside like the script's."""
    scripts = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']
    (tmp / 'scripts' / 'phases.sh').write_text(scripts['phases.sh'].replace('/tmp/', f'{tmp}/'))


def tool(tmp, name, body):
    (tmp / name).write_text('#!/bin/sh\n' + body)
    (tmp / name).chmod(0o755)


def timeout_minutes(header, *default):
    with tempfile.TemporaryDirectory() as tmp:
        check = Path(tmp) / 'check.sh'
        check.write_text(f'# argo-ci lane: vm\n{header}\nexit 0\n')
        return subprocess.run(['sh', '-c', github_sh() + '\ntimeout_minutes "$@"', 'sh', str(check), *default],
                              capture_output=True, text=True)


class TimeoutTests(unittest.TestCase):
    def test_header_sets_minutes_and_none_is_35(self):
        self.assertEqual(timeout_minutes('# argo-ci timeout: 60').stdout, '60\n')
        self.assertEqual(timeout_minutes('').stdout, '35\n')
        self.assertEqual(timeout_minutes('', '40').stdout, '40\n')
        self.assertEqual(timeout_minutes('# argo-ci timeout: 75', '40').stdout, '75\n')

    def test_anything_but_1_to_90_is_refused(self):
        for bad in ['0', '91', '1h', '-5', '05', '']:
            with self.subTest(bad=bad):
                r = timeout_minutes(f'# argo-ci timeout: {bad}' if bad else '# argo-ci timeout:')
                self.assertNotEqual(r.returncode, 0)
                self.assertIn('argo-ci timeout must be minutes, 1 to 90', r.stderr)


def source(lane, app=True, fetch='', k8s='201', header='# argo-ci timeout: 50\n'):
    """source's script, GitHub and the Kubernetes API faked: K8S is the
    API's answer to the Secret's create. Returns the result, its outputs,
    and the Secret's body as posted (or None)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'bin').mkdir()
        (tmp / 'checks').mkdir()
        (tmp / 'checks' / 'o.r.c.sh').write_text(f'# argo-ci lane: {lane}\n{header}')
        (tmp / 'app').mkdir()
        if app:
            (tmp / 'app' / 'app-id').write_text('1')
            (tmp / 'app' / 'private-key').write_text('k')
        (tmp / 'sa').mkdir()
        for f, v in [('token', 'sa-token'), ('ca.crt', 'ca'), ('namespace', 'argo-ci')]:
            (tmp / 'sa' / f).write_text(v)
        tool(tmp / 'bin', 'curl', f'''echo "curl $*" >>"$STATE/log"
case " $* " in
  *" DELETE "*) printf 204 ;;
  *"/secrets "*) cat >"$STATE/secret.json"; [ {k8s} = 201 ] ;;
esac
''')
        lib = github_sh() + '''
repo_token() { echo "read-$1"; }
archive_url() { echo "https://codeload.github.com/$1/tar.gz/$2?token=link"; }
'''
        script = (template('source')['script']['source']
                  .replace('/tmp/', f'{tmp}/')
                  .replace('apk add', ': apk add')
                  .replace('. /ci-scripts/github.sh', lib)
                  .replace('/ci-checks/', f'{tmp}/checks/')
                  .replace('/github-app/', f'{tmp}/app/')
                  .replace('/var/run/secrets/kubernetes.io/serviceaccount', f'{tmp}/sa'))
        env = {'PATH': f'{tmp}/bin:/usr/bin:/bin', 'STATE': str(tmp), 'REPO': 'o/r', 'TESTED': 'abc',
               'FETCH': fetch, 'FILE': 'o.r.c.sh', 'LANE': lane, 'POD': 'run-vm-1', 'RUN': 'run',
               'RUN_UID': 'uid-1'}
        r = subprocess.run(['sh', '-c', script], capture_output=True, text=True, env=env)
        out = {f: (tmp / f).read_text() for f in ['urls', 'secret', 'minted', 'timeout', 'deadline']
               if (tmp / f).exists()}
        body = json.loads((tmp / 'secret.json').read_text()) if (tmp / 'secret.json').exists() else None
        log = (tmp / 'log').read_text() if (tmp / 'log').exists() else ''
        self_check = not (tmp / 'lines').exists()
        return r, out, body, log, self_check


LINK = 'src https://codeload.github.com/o/r/tar.gz/abc?token=link\n'


class SourceTests(unittest.TestCase):
    def test_vm_tokens_go_in_a_secret_owned_by_the_run_not_the_run(self):
        r, out, body, log, tidy = source('vm', fetch='o/lib@v1:lib')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(out['urls'], '')
        self.assertEqual(out['secret'], 'run-vm-1-src\n')
        self.assertEqual(body['metadata']['name'], 'run-vm-1-src')
        self.assertEqual(body['metadata']['ownerReferences'],
                         [{'apiVersion': 'argoproj.io/v1alpha1', 'kind': 'Workflow', 'name': 'run', 'uid': 'uid-1'}])
        self.assertEqual(body['stringData']['urls'],
                         'src https://api.github.com/repos/o/r/tarball/abc read-o/r\n'
                         'lib https://api.github.com/repos/o/lib/tarball/v1 read-o/lib\n')
        self.assertNotIn('read-o', log, 'a token on a command line')
        self.assertTrue(tidy)
        self.assertEqual((out['timeout'], out['deadline']), ('3000\n', '3900\n'))
        self.assertLessEqual(abs(int(out['minted']) - time.time()), 5)

    def test_no_secret_means_links_and_the_tokens_revoked(self):
        r, out, _, log, tidy = source('vm', k8s='403')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(out['urls'], LINK)
        self.assertIn("couldn't make Secret run-vm-1-src", r.stderr)
        self.assertIn('-X DELETE -H Authorization: Bearer read-o/r', log)
        self.assertTrue(tidy)

    def test_sandbox_time_is_its_header_or_40_minutes_plus_5_for_the_pod(self):
        for header, want in [('# argo-ci timeout: 75\n', ('4500\n', '4800\n')), ('', ('2400\n', '2700\n'))]:
            with self.subTest(header=header):
                r, out, _, _, _ = source('sandbox', header=header)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual((out['timeout'], out['deadline']), want)

    def test_every_lane_hands_source_the_check_file(self):
        # Without it the header is never read and every check gets the default.
        doc = yaml.load((ENGINE / 'repo-ci-vm.yaml').read_text(), Loader=Loader)
        calls = [step for t in doc['spec']['templates'] for group in t.get('steps') or []
                 for step in group if step.get('template') == 'source']
        # The VM Lane's, the Sandbox Lane's, a publishing VM Check's and its
        # release mode's (release-source).
        self.assertEqual(len(calls), 4)
        for step in calls:
            args = {p['name']: p['value'] for p in step['arguments']['parameters']}
            self.assertEqual(args.get('file'), '{{inputs.parameters.file}}')
        self.assertNotIn('value', next(p for p in template('source')['inputs']['parameters'] if p['name'] == 'file'))

    def test_sandbox_tokens_go_in_a_secret_too(self):
        r, out, body, _, _ = source('sandbox')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(out['urls'], '')
        self.assertEqual(body['stringData']['urls'],
                         'src https://api.github.com/repos/o/r/tarball/abc read-o/r\n')

    def test_stopgap_token_gets_links(self):
        for lane in ['vm', 'sandbox']:
            with self.subTest(lane=lane):
                r, out, body, _, _ = source(lane, app=False)
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(out['urls'], LINK)
                self.assertIsNone(body)


def tarball():
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as t:
        data = b'hello\n'
        info = tarfile.TarInfo('o-r-abc/README')
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


TOKENS = ('src https://api.github.com/repos/o/r/tarball/abc read-o/r\n'
          'lib https://api.github.com/repos/o/lib/tarball/v1 read-o/lib\n')


REVOKE_CURL_SHA = 'e955f211202ded2536164588331acfc987dc4b7857efa3577717b1ffeab22029'


def curl_body(revoke, fail_download):
    return f'''#!/bin/sh
echo "curl $*" >>"$STATE/log"
case " $* " in
  *" DELETE "*) printf {revoke} ;;
  *"{fail_download or 'never'}"*) exit 22 ;;
  *) cat "$STATE/src.tgz" ;;
esac
'''


def curl_archive(body):
    """The static curl's .tar.xz as GitHub serves it, with BODY as its curl."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:xz') as t:
        for name, data in [('curl', body.encode()), ('trurl', b'')]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def run_vm(started_ago, revoke='204', fail_download='', urls='', source=TOKENS, timeout=2100, deadline=3000,
           uptime=10 ** 7, apk_fails=False, fail_link=False, path_curl=True, revoke_curl='ok'):
    """run-vm's script, its tools faked: source made the tokens STARTED_AGO
    seconds ago; the kernel booted UPTIME seconds ago (by default long
    before, so not a VM's; None: unreadable); DELETE answers REVOKE; a download whose URL
    contains FAIL_DOWNLOAD fails; APK_FAILS: apk add fails; FAIL_LINK: every
    link (URLS) download fails. PATH_CURL: a curl on PATH before apk add
    (the image has none). REVOKE_CURL: ok, its static curl downloads and
    passes its sha256; bad, it downloads but fails it; down, it never
    downloads."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'bin').mkdir()
        (tmp / 'src.tgz').write_bytes(tarball())
        archive = curl_archive(curl_body(revoke, fail_download))
        (tmp / 'curl.tar.xz').write_bytes(archive + (b'x' if revoke_curl == 'bad' else b''))
        sha = hashlib.sha256(archive).hexdigest()
        (tmp / 'checks').mkdir()
        (tmp / 'checks' / 'c.sh').write_text('echo "check ran in $PWD"; cat README\n')
        tool(tmp / 'bin', 'docker', 'exit 0\n')
        tool(tmp / 'bin', 'wget', 'echo "wget $*" >>"$STATE/log"; out=/dev/stdout\n'
                                  'case "$*" in *static-curl*)\n'
                                  + ('  exit 1 ;;\n' if revoke_curl == 'down' else
                                     '  cat "$STATE/curl.tar.xz" >"$2"; exit 0 ;;\n') +
                                  'esac\n'
                                  + ('exit 1\n' if fail_link else '') +
                                  '[ "$1" = -qO ] && out=$2\ncat "$STATE/src.tgz" >"$out"\n')
        tool(tmp / 'bin', 'timeout', 'echo "timeout $3" >>"$STATE/log"; shift 3; exec "$@"\n')
        tool(tmp / 'bin', 'sleep', 'exit 0\n')
        # apk add puts curl on PATH, as Alpine's does.
        (tmp / 'apk-curl').write_text(curl_body(revoke, fail_download))
        (tmp / 'apk-curl').chmod(0o755)
        tool(tmp / 'bin', 'apk', 'echo apk >>"$STATE/log"\n' + ('exit 1\n' if apk_fails else '')
             + 'cp "$STATE/apk-curl" "$STATE/bin/curl"\n')
        if path_curl:
            (tmp / 'bin' / 'curl').write_text(curl_body(revoke, fail_download))
            (tmp / 'bin' / 'curl').chmod(0o755)
        (tmp / 'scripts').mkdir()
        (tmp / 'scripts' / 'check-result.sh').write_text('exit 0\n')
        write_phases(tmp)
        if uptime is not None:
            (tmp / 'uptime').write_text(f'{uptime}.42 7.00\n')
        # /ci/ aside first: /ci/tmp/ isn't this /tmp/.
        script = (template('run-vm')['container']['args'][0]
                  .replace('/ci/', '@CI@')
                  .replace('/tmp/', f'{tmp}/')
                  .replace('@CI@', f'{tmp}/ci/')
                  .replace('$(VM_PREPARE)', '')
                  .replace('/proc/uptime', f'{tmp}/uptime')
                  .replace('/ci-checks/', f'{tmp}/checks/')
                  .replace('/ci-scripts/', f'{tmp}/scripts/')
                  .replace(REVOKE_CURL_SHA, sha))
        # The host's own tools, but never its curl: PATH_CURL off means none.
        (tmp / 'host').mkdir()
        for d in ['/usr/bin', '/bin']:
            for name in os.listdir(d):
                if name != 'curl' and not (tmp / 'host' / name).exists():
                    (tmp / 'host' / name).symlink_to(Path(d) / name)
        env = {'PATH': f'{tmp}/bin:{tmp}/host', 'STATE': str(tmp), 'CHECK_FILE': 'c.sh',
               'URLS': urls, 'SOURCE': source, 'CI_REGISTRY': '',
               'CHECK_TIMEOUT': str(timeout), 'DEADLINE': str(deadline),
               'MINTED': str(int(time.time()) - started_ago), 'RUN_CREATED': str(int(time.time()) - started_ago)}
        r = subprocess.run(['bash', '-c', script], capture_output=True, text=True, env=env)
        log = (tmp / 'log').read_text() if (tmp / 'log').exists() else ''
        rc = (tmp / 'rc').read_text() if (tmp / 'rc').exists() else None
        if (tmp / 'source').exists():
            raise AssertionError('token lines left on disk')
        return r, log.splitlines(), rc


def deletes(log):
    return [line for line in log if '-X DELETE' in line]


class RunVmTests(unittest.TestCase):
    def test_downloads_with_each_token_then_revokes_them_all_before_the_check(self):
        r, log, rc = run_vm(30)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('hello', r.stdout)
        self.assertTrue(log[0].startswith('wget ') and 'static-curl' in log[0], log)
        self.assertEqual(log[1], 'apk')
        self.assertIn('Authorization: Bearer read-o/r', log[2])
        self.assertIn('https://api.github.com/repos/o/r/tarball/abc', log[2])
        self.assertIn('Authorization: Bearer read-o/lib', log[3])
        self.assertEqual(len(deletes(log)), 2)
        self.assertTrue(all('https://api.github.com/installation/token' in d for d in deletes(log)))
        self.assertEqual(log[6], 'timeout 2100')
        self.assertEqual(rc, '0\n')

    def test_links_go_first_before_packages(self):
        r, log, rc = run_vm(30, urls=LINK, source='')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(log[0].startswith('wget -qO ') and 'https://codeload.github.com/o/r/' in log[0], log)
        self.assertEqual(log[1], 'apk')
        self.assertEqual(deletes(log), [])
        self.assertEqual(rc, '0\n')

    def test_links_go_first_then_the_static_curl_then_packages(self):
        # Backup review of #6 (P3): links last about five minutes, so revoke's
        # curl (three tries, each cut short by -T) waits until they are in.
        r, log, rc = run_vm(30, urls=LINK)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(log[0].startswith('wget -qO ') and 'https://codeload.github.com/o/r/' in log[0], log)
        self.assertTrue(log[1].startswith('wget ') and 'static-curl' in log[1], log)
        self.assertIn(' -T 20 ', log[1])
        self.assertEqual(log[2], 'apk')
        self.assertEqual(len(deletes(log)), 2)
        self.assertEqual(rc, '0\n')

    def test_a_failed_download_still_revokes_every_token_and_stops(self):
        r, log, rc = run_vm(30, fail_download='/repos/o/r/')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("couldn't download", r.stderr)
        self.assertEqual(len(deletes(log)), 2)
        self.assertFalse(any(line.startswith('timeout') for line in log))
        self.assertIsNone(rc)

    def test_a_token_it_cant_revoke_stops_the_attempt_before_the_check(self):
        r, log, rc = run_vm(30, revoke='500')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("couldn't revoke the token for", r.stderr)
        self.assertFalse(any(line.startswith('timeout') for line in log))
        self.assertIsNone(rc)

    def test_a_failed_apk_add_still_revokes_every_token(self):
        # INV-K2: set -e stops the script at apk add, before any download.
        r, log, rc = run_vm(30, apk_fails=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(deletes(log)), 2)
        self.assertTrue(all('https://api.github.com/installation/token' in d for d in deletes(log)))
        self.assertEqual(len([line for line in log if 'Authorization' in line]), 2, 'a download ran')
        self.assertFalse(any(line.startswith('timeout') for line in log))
        self.assertIsNone(rc)

    def test_a_failed_link_download_revokes_with_the_static_curl_not_apk(self):
        # Backup review of #9 (P3): the link loop exits before the static curl
        # is fetched, and the image has no curl; revoke fetches it itself
        # rather than depend on the package mirror (#47).
        r, log, rc = run_vm(30, urls=LINK, fail_link=True, path_curl=False, apk_fails=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('could not download ', r.stderr)
        self.assertNotIn('apk', log)
        self.assertTrue(any('static-curl' in line for line in log), log)
        self.assertEqual(len(deletes(log)), 2, r.stderr)
        self.assertIsNone(rc)

    def test_a_failed_link_download_still_revokes_every_token(self):
        # INV-K2: the link loop exits after its fifth try, before apk add.
        r, log, rc = run_vm(30, urls=LINK, fail_link=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('could not download ', r.stderr)
        self.assertNotIn('apk', log)
        self.assertEqual(len(deletes(log)), 2)
        self.assertFalse(any(line.startswith('timeout') for line in log))
        self.assertIsNone(rc)

    def test_a_token_it_cant_revoke_on_the_way_out_says_so(self):
        r, log, _ = run_vm(30, apk_fails=True, revoke='500')
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(deletes(log)), 2)
        self.assertIn("couldn't revoke the token for", r.stderr)

    def test_each_token_is_revoked_once(self):
        _, log, _ = run_vm(30)
        self.assertEqual(len(deletes(log)), 2)
        _, log, _ = run_vm(30, fail_download='/repos/o/r/')
        self.assertEqual(len(deletes(log)), 2)

    def test_401_is_already_revoked(self):
        r, _, rc = run_vm(30, revoke='401')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(rc, '0\n')

    def test_no_mirror_and_no_curl_still_revokes_every_token(self):
        # #47: the image has no curl and every apk add fails (the mirror is
        # down), so revoke's own apk add curl can't help; its static curl,
        # fetched before apk add, still sends every DELETE.
        r, log, rc = run_vm(30, apk_fails=True, path_curl=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("couldn't install curl", r.stderr)
        self.assertEqual(len(deletes(log)), 2)
        self.assertTrue(all('https://api.github.com/installation/token' in d for d in deletes(log)))
        self.assertFalse(any(line.startswith('timeout') for line in log))
        self.assertIsNone(rc)

    def test_no_curl_on_path_revokes_with_the_static_curl_on_the_normal_path(self):
        r, log, rc = run_vm(30, path_curl=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(deletes(log)), 2)
        self.assertEqual(rc, '0\n')

    def test_links_alone_fetch_no_static_curl(self):
        _, log, _ = run_vm(30, urls=LINK, source='')
        self.assertFalse(any('static-curl' in line for line in log))

    def test_a_static_curl_that_fails_its_sha256_stops_the_attempt_and_revokes(self):
        r, log, rc = run_vm(30, revoke_curl='bad')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("revoke's curl failed its sha256", r.stderr)
        self.assertFalse(any('Authorization' in line and 'DELETE' not in line for line in log), 'a download ran')
        self.assertEqual(len(deletes(log)), 2)
        self.assertIsNone(rc)

    def test_a_static_curl_that_never_downloads_falls_back_to_apk(self):
        r, log, rc = run_vm(30, revoke_curl='down', path_curl=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("couldn't download revoke's curl", r.stderr)
        self.assertEqual(len(deletes(log)), 2)
        self.assertEqual(rc, '0\n')

    def test_the_static_curl_is_pinned_and_fetched_after_the_links_before_packages(self):
        script = template('run-vm')['container']['args'][0]
        self.assertIn(f'{REVOKE_CURL_SHA}  /tmp/revoke/curl.tar.xz', script)
        self.assertIn('https://github.com/stunnel/static-curl/releases/download/8.21.0/'
                      'curl-linux-x86_64-musl-8.21.0.tar.xz', script)
        # Defined before revoke (which may need it first), called after the links.
        call = script.index('fetch_rcurl || [ $? -ne 2 ] || exit 1')
        self.assertLess(script.index('wget -qO /ci/tmp/source.tgz'), call)
        self.assertLess(call, script.index('apk add --no-cache -q bash'))
        self.assertIn('wget -qO /tmp/revoke/curl.tar.xz -T 20 ', script)

    def test_a_slow_vm_leaves_the_check_less_time_not_the_deadline(self):
        # Started 15 minutes late: 3000 - 900 - 120 seconds are left.
        r, log, _ = run_vm(900)
        self.assertEqual(r.returncode, 0, r.stderr)
        left = int(next(line for line in log if line.startswith('timeout')).split()[1])
        self.assertTrue(1975 <= left <= 1980, left)
        self.assertIn(f'the check gets {left // 60} of its 35 minutes', r.stdout)

    def test_time_waiting_for_a_node_isnt_taken_from_the_check(self):
        # Pending 20 minutes, then the VM up for 2: the whole 35 minutes.
        r, log, _ = run_vm(1200, uptime=120)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('timeout 2100', log)
        # Pending 33 minutes, the VM 15 minutes slow: 3000 - 900 - 120 left.
        r, log, _ = run_vm(2900, uptime=900)
        self.assertEqual(r.returncode, 0, r.stderr)
        left = int(next(line for line in log if line.startswith('timeout')).split()[1])
        self.assertTrue(1975 <= left <= 1980, left)

    def test_an_unreadable_uptime_counts_from_the_tokens(self):
        r, log, _ = run_vm(900, uptime=None)
        self.assertEqual(r.returncode, 0, r.stderr)
        left = int(next(line for line in log if line.startswith('timeout')).split()[1])
        self.assertTrue(1975 <= left <= 1980, left)

    def test_no_time_left_is_an_attempt_that_couldnt_run(self):
        r, log, rc = run_vm(2900)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('no time left to run the check', r.stderr)
        self.assertIsNone(rc)


def run_sandbox_source(revoke='204', fail_download='', urls='', source=TOKENS, want_downloaded=False):
    """run-sandbox's source init container, curl faked: DELETE answers
    REVOKE; a download whose URL contains FAIL_DOWNLOAD fails."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'bin').mkdir()
        (tmp / 'src.tgz').write_bytes(tarball())
        tool(tmp / 'bin', 'curl', f'''echo "curl $*" >>"$STATE/log"
out=
while [ $# -gt 0 ]; do [ "$1" = -o ] && out=$2; shift; done
case "$(tail -n1 "$STATE/log")" in
  *" DELETE "*) printf {revoke} ;;
  *"{fail_download or 'never'}"*) exit 22 ;;
  *) cp "$STATE/src.tgz" "$out" ;;
esac
''')
        init = next(c for c in template('run-sandbox')['initContainers'] if c['name'] == 'source')
        # /ci/ aside first, so neither the temp path put in below (which may
        # hold /ci/ itself) is rewritten again, nor /ci/tmp/source.tgz taken
        # for /tmp/source (the token lines).
        script = re.sub(r'(?<=[ <>])/tmp/source', f'{tmp}/source',
                        init['args'][0].replace('/ci/', '@CI@')).replace('@CI@', f'{tmp}/ci/')
        env = {'PATH': f'{tmp}/bin:/usr/bin:/bin', 'STATE': str(tmp), 'URLS': urls, 'SOURCE': source}
        r = subprocess.run(['sh', '-c', script], capture_output=True, text=True, env=env)
        log = (tmp / 'log').read_text() if (tmp / 'log').exists() else ''
        got = (tmp / 'ci' / 'src' / 'README').read_text() if (tmp / 'ci' / 'src' / 'README').exists() else None
        if want_downloaded:
            marks = {n: (tmp / 'ci' / 'tmp' / n).read_text().strip() for n in ('started', 'downloaded')
                     if (tmp / 'ci' / 'tmp' / n).exists()}
            return r, marks
        return r, log.splitlines(), got, (tmp / 'source').exists()


class RunSandboxTests(unittest.TestCase):
    def test_the_secret_reaches_only_the_download_container(self):
        t = template('run-sandbox')
        init = next(c for c in t['initContainers'] if c['name'] == 'source')
        src = next(e for e in init['env'] if e['name'] == 'SOURCE')
        self.assertEqual(src['valueFrom']['secretKeyRef'],
                         {'name': '{{inputs.parameters.secret}}', 'key': 'urls', 'optional': True})
        self.assertNotIn('SOURCE', [e['name'] for e in t['container'].get('env', [])])
        self.assertIs(t['automountServiceAccountToken'], False)

    def test_downloads_with_each_token_then_revokes_them_all(self):
        r, log, got, left = run_sandbox_source()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(got, 'hello\n')
        self.assertIn('Authorization: Bearer read-o/r', log[0])
        self.assertIn('https://api.github.com/repos/o/r/tarball/abc', log[0])
        self.assertIn('Authorization: Bearer read-o/lib', log[1])
        self.assertEqual(len(deletes(log)), 2)
        self.assertTrue(all('https://api.github.com/installation/token' in d for d in deletes(log)))
        self.assertFalse(left, 'token lines left on disk')

    def test_links_still_work(self):
        r, log, got, _ = run_sandbox_source(urls=LINK, source='')
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(got, 'hello\n')
        self.assertIn('https://codeload.github.com/o/r/', log[0])
        self.assertEqual(deletes(log), [])

    def test_a_failed_download_still_revokes_every_token_and_stops(self):
        r, log, _, _ = run_sandbox_source(fail_download='/repos/o/r/')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("couldn't download", r.stderr)
        self.assertEqual(len(deletes(log)), 2)

    def test_a_token_it_cant_revoke_stops_the_attempt(self):
        r, _, _, _ = run_sandbox_source(revoke='500')
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("couldn't revoke the token for", r.stderr)

    def test_401_is_already_revoked(self):
        r, _, _, _ = run_sandbox_source(revoke='401')
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_a_failed_link_download_still_revokes_every_token(self):
        # INV-K2: set -e stops the container in the link loop, before the
        # token downloads.
        r, log, _, left = run_sandbox_source(urls=LINK, fail_download='codeload.github.com')
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len([line for line in log if 'Authorization' in line and '-X DELETE' not in line]), 0)
        self.assertEqual(len(deletes(log)), 2)
        self.assertTrue(all('https://api.github.com/installation/token' in d for d in deletes(log)))
        self.assertFalse(left, 'token lines left on disk')

    def test_a_token_it_cant_revoke_on_the_way_out_says_so(self):
        r, log, _, _ = run_sandbox_source(urls=LINK, fail_download='codeload.github.com', revoke='500')
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(len(deletes(log)), 2)
        self.assertIn("couldn't revoke the token for", r.stderr)

    def test_each_token_is_revoked_once(self):
        for kw in [{}, {'fail_download': '/repos/o/r/'}, {'revoke': '500'}]:
            with self.subTest(**kw):
                _, log, _, _ = run_sandbox_source(**kw)
                self.assertEqual(len(deletes(log)), 2)

    def test_downloads_retry_any_error(self):
        _, log, _, _ = run_sandbox_source()
        self.assertIn('--retry 4 --retry-all-errors', log[0])


def run_sandbox_check(started_ago, downloaded_ago=None, want_phases=False):
    """run-sandbox's check container, its tools faked: the download
    container started STARTED_AGO seconds ago and, when DOWNLOADED_AGO is
    given, ended its downloads that long ago."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'bin').mkdir()
        (tmp / 'ci' / 'src').mkdir(parents=True)
        (tmp / 'ci' / 'tmp').mkdir()
        (tmp / 'ci' / 'tmp' / 'started').write_text(f'{int(time.time()) - started_ago}\n')
        if downloaded_ago is not None:
            (tmp / 'ci' / 'tmp' / 'downloaded').write_text(f'{int(time.time()) - downloaded_ago}\n')
        (tmp / 'checks').mkdir()
        (tmp / 'checks' / 'c.sh').write_text('echo check ran\n')
        (tmp / 'scripts').mkdir()
        (tmp / 'scripts' / 'check-result.sh').write_text('exit 0\n')
        write_phases(tmp)
        tool(tmp / 'bin', 'timeout', 'echo "timeout $3" >>"$STATE/log"; shift 3; exec "$@"\n')
        c = template('run-sandbox')['container']
        env = {e['name']: e['value'] for e in c['env'] if 'value' in e}
        # /tmp/ alone first: the other paths below are under it.
        script = (c['args'][0]
                  .replace('/ci/', '@CI@')
                  .replace('/tmp/', f'{tmp}/')
                  .replace('@CI@', f'{tmp}/ci/')
                  .replace('/ci-checks/', f'{tmp}/checks/')
                  .replace('/ci-scripts/', f'{tmp}/scripts/'))
        env.update({'PATH': f'{tmp}/bin:/usr/bin:/bin', 'STATE': str(tmp), 'CHECK_FILE': 'c.sh',
                    'CHECK_TIMEOUT': '2400', 'DEADLINE': '2700',
                    'RUN_CREATED': str(int(time.time()) - started_ago)})
        r = subprocess.run(['sh', '-c', script], capture_output=True, text=True, env=env)
        log = (tmp / 'log').read_text() if (tmp / 'log').exists() else ''
        if want_phases:
            return r, {p.name[len('phase-'):]: p.read_text().strip() for p in tmp.glob('phase-*')}
        return r, log.splitlines()


class SandboxTimeTests(unittest.TestCase):
    def test_deadline_matches_the_pod(self):
        t = template('run-sandbox')
        env = {e['name']: e['value'] for e in t['container']['env'] if 'value' in e}
        self.assertEqual(env['DEADLINE'], t['activeDeadlineSeconds'])
        self.assertEqual(env['DEADLINE'], '{{inputs.parameters.deadline}}')

    def test_a_prompt_start_gets_about_the_full_time(self):
        # 10 seconds in: 2700 - 10 - 300 seconds are left, of 2400.
        r, log = run_sandbox_check(10)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(2385 <= int(log[0].split()[1]) <= 2390, log)

    def test_a_slow_download_leaves_the_check_less_time_not_the_deadline(self):
        # 20 minutes in: 2700 - 1200 - 300 seconds are left.
        r, log = run_sandbox_check(1200)
        self.assertEqual(r.returncode, 0, r.stderr)
        left = int(log[0].split()[1])
        self.assertTrue(1195 <= left <= 1200, left)
        self.assertIn(f'the check gets {left // 60} of its 40 minutes', r.stdout)

    def test_no_time_left_is_an_attempt_that_couldnt_run(self):
        r, log = run_sandbox_check(2600)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn('no time left to run the check', r.stderr)
        self.assertEqual(log, [])



class SandboxDownloadPullTests(unittest.TestCase):
    """CI speed 18 (#834): the Sandbox Lane's startup, split into the
    source's download and the pull of the check's image (with the
    Services' start), for ci_phase_seconds phase download and pull."""

    def test_the_download_container_marks_when_its_downloads_ended(self):
        r, marks = run_sandbox_source(want_downloaded=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(marks), ['downloaded', 'started'])
        self.assertLessEqual(int(marks['started']), int(marks['downloaded']))

    def test_a_failed_download_marks_no_end(self):
        r, marks = run_sandbox_source(fail_download='repos', want_downloaded=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn('downloaded', marks)

    def test_startup_splits_into_download_and_pull(self):
        # Started 100 s ago, downloads done 70 s ago: 30 s download, 70 s pull.
        r, phases = run_sandbox_check(100, downloaded_ago=70, want_phases=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(99 <= int(phases['startup']) <= 101, phases)
        self.assertEqual(phases['download'], '30')
        self.assertTrue(69 <= int(phases['pull']) <= 71, phases)

    def test_no_end_mark_gives_startup_alone(self):
        r, phases = run_sandbox_check(100, want_phases=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn('download', phases)
        self.assertNotIn('pull', phases)

    def test_both_are_outputs_and_ci_phase_seconds_on_the_sandbox_lane(self):
        t = template('run-sandbox')
        outs = {o['name']: o['valueFrom']['path'] for o in t['outputs']['parameters']}
        metrics = {m['labels'][3]['value']: m for m in t['metrics']['prometheus']
                   if m['name'] == 'ci_phase_seconds'}
        for phase in ('download', 'pull'):
            self.assertEqual(outs[f'phase_{phase}'], f'/tmp/phase-{phase}')
            self.assertEqual(metrics[phase]['labels'][2], {'key': 'lane', 'value': 'sandbox'})
            self.assertEqual(metrics[phase]['histogram']['value'], f'{{{{outputs.parameters.phase_{phase}}}}}')


if __name__ == '__main__':
    unittest.main()
