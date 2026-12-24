"""Properties of the Run Record's edges: how the service starts on a
database it may not make roles in, how github.sh reports a refused
installation token, and how the Pull Lane router says why a sealed token
failed.

Each property names the bug it would have caught (tests/bugs.tsv); the ledger runs
it on the code from just before that bug's fix and expects it to fail."""
import json
import importlib.util
import re
import shlex
import sys
import tempfile
import types
import unittest
from pathlib import Path

from hypothesis import given, settings, strategies as st

import props
import test_github_props

# --- the Run Record's migrator against a model of Postgres -------------------


class InsufficientPrivilege(Exception):
    pass


class UndefinedObject(Exception):
    pass


class Database:
    """What the read-role SQL touches: whether run_record_reader exists,
    whether the service's user may create roles, the migrations already
    recorded, and whether the role may read the tables."""

    def __init__(self, can_create_roles):
        self.can_create_roles = can_create_roles
        self.role = False
        self.granted = False
        self.migrations = set()

    def run(self, sql):
        """Runs one .sql file: DO blocks and plain statements, in order. Only
        what concerns run_record_reader is modelled; the rest succeeds."""
        sql = re.sub(r'--[^\n]*', '', sql)
        pos = 0
        for m in re.finditer(r'DO \$\$(.*?)\$\$;?', sql, re.S):
            self._plain(sql[pos:m.start()])
            self._block(m.group(1))
            pos = m.end()
        self._plain(sql[pos:])

    def _grants(self, stmt):
        if re.search(r'\bREVOKE\b[^;]*\bFROM run_record_reader\b', stmt):
            self.granted = False
        if re.search(r'\bGRANT SELECT\b[^;]*\bTO run_record_reader\b', stmt):
            self.granted = True

    def _plain(self, text):
        for stmt in text.split(';'):
            if re.search(r'\b(GRANT|REVOKE)\b[^;]*\brun_record_reader\b', stmt):
                if not self.role:
                    raise UndefinedObject('role "run_record_reader" does not exist')
                self._grants(stmt)

    def _block(self, body):
        if 'CREATE ROLE run_record_reader' in body and not self.role:
            if self.can_create_roles:
                self.role = True
            elif not re.search(r'EXCEPTION\s+WHEN\s+insufficient_privilege', body):
                raise InsufficientPrivilege('permission denied to create role')
        if re.search(r'\b(GRANT|REVOKE)\b[^;]*\brun_record_reader\b', body):
            guarded = re.search(r"IF EXISTS \(SELECT FROM pg_roles WHERE rolname = 'run_record_reader'\)", body)
            if not self.role:
                if guarded:
                    return
                raise UndefinedObject('role "run_record_reader" does not exist')
            for stmt in body.split(';'):
                self._grants(stmt)


class Connection:
    """psycopg's connection as migrate() uses it: one transaction, rolled
    back when the block raises."""

    def __init__(self, db):
        self.db = db
        self.saved = (db.role, db.granted, set(db.migrations))

    def __enter__(self):
        return self

    def __exit__(self, kind, *_):
        if kind is not None:
            self.db.role, self.db.granted, self.db.migrations = self.saved
        return False

    def execute(self, sql, params=None):
        if 'pg_advisory_xact_lock' in sql or sql.startswith('CREATE TABLE IF NOT EXISTS schema_migrations'):
            return []
        if sql.startswith('SELECT name FROM schema_migrations'):
            return [(n,) for n in self.db.migrations]
        if sql.startswith('INSERT INTO schema_migrations'):
            self.db.migrations.add(params[0])
            return []
        self.db.run(sql)
        return []


def migrator():
    """ROOT's run-record/service/migrate.py, loaded with a stand-in psycopg."""
    path = props.ROOT / 'run-record/service/migrate.py'
    fake = types.ModuleType('psycopg')
    old = sys.modules.get('psycopg')
    sys.modules['psycopg'] = fake
    try:
        spec = importlib.util.spec_from_file_location('run_record_migrate', path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    finally:
        if old is None:
            sys.modules.pop('psycopg', None)
        else:
            sys.modules['psycopg'] = old
    return mod


class ReadRoleProperties(unittest.TestCase):
    """The Run Record starts on any database, whoever made the read role."""

    @settings(max_examples=25)
    @given(st.integers(1, 5), st.booleans(), st.data())
    def test_the_service_always_starts_and_the_role_can_read_from_the_first_start_it_exists(self, starts, can_create, data):
        # 770 b0e735a3: the service's user may not create roles, so the read
        # role's CREATE ROLE failed every start and the Run Record crash-looped
        # (holding up argo-ci's whole Argo CD sync); and sql/ ran only once,
        # so grants to a role the Install made later would never land.
        install_at = data.draw(st.one_of(st.none(), st.integers(0, starts - 1)), label='Install makes the role before start')
        migrate = migrator()
        db = Database(can_create)
        migrate.psycopg.connect = lambda url: Connection(db)
        for i in range(starts):
            if i == install_at:
                db.role = True
            try:
                migrate.migrate('postgresql://run-record')
            except Exception as e:  # noqa: BLE001 - a crash on start is the bug
                self.fail(f'start {i + 1} of {starts} crashed (may create roles: {can_create}, '
                          f'role made by the Install before start {install_at}): {e!r}')
            if db.role:
                self.assertTrue(db.granted, f'after start {i + 1} run_record_reader exists but may not read the tables '
                                            f'(Install made it before start {install_at})')


# --- github.sh's install_token on a refusal ---------------------------------

message_text = st.text(st.characters(min_codepoint=32, max_codepoint=126, exclude_characters='"\\'),
                       min_size=1, max_size=40).filter(lambda m: m.strip())
refusals = st.sampled_from([400, 401, 403, 404, 422, 422, 429, 500, 502, 503])


def install_token(code, body):
    scripts = props.docs(props.engine('scripts.yaml'))[0]['data']
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'curl').write_text(test_github_props.FAKE_CURL)
        (tmp / 'curl').chmod(0o755)
        (tmp / 'c1').write_text(str(code))
        (tmp / 'h1').write_text('')
        (tmp / 'b1').write_text(body)
        (tmp / 'last').write_text('1')
        script = scripts['github.sh'] + '\ninstall_token jwt 4242 \'{"permissions":{"metadata":"read"}}\'\n'
        return props.sh(script, env={'PATH': f'{tmp}:/usr/bin:/bin', 'STATE': str(tmp), 'HOME': str(tmp),
                                      'TMPDIR': str(tmp)})


class InstallTokenProperties(unittest.TestCase):

    @settings(max_examples=20)
    @given(refusals, message_text)
    def test_a_refused_installation_token_logs_githubs_own_reason_and_prints_no_token(self, code, message):
        # 600 d337ebcf: curl -f hid GitHub's body, so a refused token (a 422:
        # the installation lacks a permission asked for) left only
        # 'curl: (22) ... 422' in ci-estate's log, never GitHub's reason.
        r = install_token(code, '{"message":"%s","documentation_url":"https://docs.github.test"}' % message)
        self.assertEqual(r.stdout, '', f'HTTP {code} printed a token')
        self.assertIn(str(code), r.stderr)
        self.assertIn(message, r.stderr, f'HTTP {code}: GitHub said {message!r}, the log says {r.stderr!r}')


# --- the Pull Lane router's sealed token ------------------------------------

_router_spec = importlib.util.spec_from_file_location('router_harness_sealed', props.HERE.parent / 'test_ci_pull_router_record.py')
router = importlib.util.module_from_spec(_router_spec)
_router_spec.loader.exec_module(router)
_ROUTER = props.docs(props.engine('components/pull-lane/router.yaml'))[0]
_ROUTE_SOURCE = next(t for t in _ROUTER['spec']['templates'] if t['name'] == 'route')['script']['source']


class _Scripts(dict):
    # Older Engines had no record.sh, dep-reason.sh or check-result.sh, which
    # the harness writes out; their routers never sourced them.
    def __missing__(self, key):
        return ''


router.SCRIPTS = _Scripts(props.docs(props.engine('scripts.yaml'))[0]['data'])
_GITHUB_STUB = router.GITHUB_STUB

lines = st.lists(st.text(st.characters(min_codepoint=33, max_codepoint=126), min_size=1, max_size=30),
                 min_size=1, max_size=3)
sealed_repos = st.sampled_from(['*', 'octo-org/octo-repo', 'other/repo octo-org/octo-repo'])
bad_keys = st.one_of(
    st.sampled_from(['not a key', '-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----']),
    st.text(st.characters(min_codepoint=33, max_codepoint=126), min_size=1, max_size=60))


def route_sealed(pubkey, repos, token_error=None):
    """Runs the route step for a repo whose token is sealed to PUBKEY.
    TOKEN_ERROR: lines repo_token prints on stderr before it fails."""
    stub = _GITHUB_STUB
    if token_error is not None:
        stub += 'repo_token() { printf "%%s\\n" %s >&2; return 1; }\n' % ' '.join(shlex.quote(l) for l in token_error)
    router.GITHUB_STUB = stub
    # Older routers installed their tools with apk; there is none here.
    router.SOURCE = (f'apk() {{ :; }}\nexport SEALED_PUBKEY={shlex.quote(pubkey)}\n'
                     f'export SEALED_REPOS={shlex.quote(repos)}\n' + _ROUTE_SOURCE)
    rx = router.Receiver()
    try:
        r, out = router.route(rx, {'result': router.agent_result(exit_code=0, log='log\n')})
    finally:
        rx.close()
        router.GITHUB_STUB = _GITHUB_STUB
    return r, out


class SealedTokenProperties(unittest.TestCase):
    """A sealed token that fails falls back under its own code, with why."""

    @settings(max_examples=10)
    @given(lines, sealed_repos)
    def test_no_token_to_seal_falls_back_as_no_seal_token_with_the_token_calls_reason(self, error, repos):
        # 566 fb6271f2: every route fell back as no-link since the sealed
        # config arrived: the token, the seal and the download links all
        # shared one code, and the reason was thrown away.
        r, out = route_sealed('-----BEGIN PUBLIC KEY-----\nAAAA\n-----END PUBLIC KEY-----', repos, token_error=error)
        self.assertEqual(out.get('fallback', '').strip(), 'no-seal-token', r.stdout + r.stderr)
        for line in error:
            self.assertIn(line, out.get('why', ''), f'repo_token said {error!r}\n{r.stdout}')

    @settings(max_examples=10)
    @given(bad_keys, sealed_repos)
    def test_a_token_that_cannot_be_sealed_falls_back_as_seal_failed_with_a_reason(self, key, repos):
        # 566 fb6271f2: the same, for a host public key the token cannot be
        # sealed with.
        r, out = route_sealed(key, repos)
        self.assertEqual(out.get('fallback', '').strip(), 'seal-failed', r.stdout + r.stderr)
        self.assertNotEqual(out.get('why', '').strip(), '', f'no reason kept for key {key!r}\n{r.stdout}')

DENIED = 'admission webhook "policy.kyverno.svc" denied the request: no'


def reason(code, body=''):
    """dep-reason.sh's reason for a curl call: CODE 'fail' is a refused
    connection (curl exit 7), else the HTTP status with BODY its message."""
    if code == 'fail':
        return 'other'
    if 200 <= code < 400:
        return 'ok'
    if 400 <= code < 500 and any(m in body for m in ('admission webhook', 'denied the request', 'denied request',
                                                    'ValidatingAdmissionPolicy')):
        return 'admission_denied'
    return {401: 'unauthorized_401', 403: 'forbidden_403', 404: 'not_found_404'}.get(
        code, 'server_5xx' if 500 <= code < 600 else 'other')




class RouterDependencyProperties(unittest.TestCase):

    @settings(max_examples=20)
    @given(st.sampled_from([201, 201, 201, 400, 401, 403, 404, 409, 422, 500, 503, 'fail']),
           st.sampled_from(['', 'workflows is forbidden', DENIED, 'denied request by ValidatingAdmissionPolicy x']),
           st.sampled_from([200, 200, 200, 401, 403, 404, 409, 500, 503]))
    def test_the_router_says_what_the_kubernetes_api_answered_its_first_failure_sticking(self, make, message, get):
        # #768 (ce5296e5): a route whose Job the Kubernetes API refused (RBAC,
        # an admission policy, a 5xx, no connection) fell back with nothing
        # that said the API was the cause or why, so a broken API read as a
        # quiet host. Now the router's deps output names kubernetes-api with
        # dep-reason.sh's reason for the first call that failed (the Job's
        # create, else a later read), or ok when every call worked. A read
        # answered 404 or another 4xx (the Job gone or changed) proves the
        # API is there: ok. reason() is dep-reason.sh's header table, the
        # spec the router's calls are held to.
        rx = router.Receiver()
        try:
            router.SOURCE = 'apk() { :; }\n' + _ROUTE_SOURCE
            r, out = router.route(rx, {'make': make, 'make_message': message, 'get': get,
                                       'result': router.agent_result(exit_code=0, log='log\n')})
        finally:
            rx.close()
        self.assertIn('deps', out, f'the router wrote no deps output\n{r.stderr[-1500:]}')
        made = make == 'fail' or not 200 <= make < 300
        read = 'ok' if get in (404, 409) else reason(get)
        want = reason(make, message) if made else read
        self.assertEqual(json.loads(out['deps']), {'kubernetes-api': want},
                         f'make {make} {message!r}, get {get}\n{r.stdout[-1500:]}')


# --- what the github step tells the Run Record against what it posts ----------

_events_spec = importlib.util.spec_from_file_location('record_events_harness', props.HERE.parent / 'test_ci_record_events.py')
record_events = importlib.util.module_from_spec(_events_spec)
_events_spec.loader.exec_module(record_events)
record_events.SCRIPTS = _Scripts(props.docs(props.engine('scripts.yaml'))[0]['data'])


def _github_template():
    # The github step moved from repo-ci.yaml to ci-report.yaml.
    for name in ('ci-report.yaml', 'repo-ci.yaml'):
        try:
            return props.template(name, 'github')
        except (FileNotFoundError, KeyError):
            continue
    raise KeyError('no github template in ci-report.yaml or repo-ci.yaml')

_words = st.text(st.characters(min_codepoint=32, max_codepoint=126, blacklist_characters='{}\\'), max_size=40)
report_rc = st.one_of(st.just('0'), st.integers(1, 255).map(str), st.sampled_from(['', 'x', '1a', '-1']))
report_why = st.one_of(st.just(''), _words,
                       st.text('0123456789abcdef', min_size=7, max_size=40).map(lambda h: 'superseded by ' + h),
                       _words.map(lambda w: 'Did not run: ' + w))


def entry_for(state, description):
    """The Entry a Check's Status means: (type, report_only, reason_code)."""
    if state == 'error':
        if description.startswith('superseded by '):
            return 'stopped', None, 'newer_commit'
        return 'broke', False, None
    if state == 'failure':
        return 'failed', False, None
    if description.startswith('Report only, not enforced: Failed'):
        return 'failed', True, None
    if description.startswith('Report only, not enforced: '):
        return 'broke', False, None
    if description.startswith('Flaky (quarantined)'):
        return 'failed', True, None
    return 'passed', None, None


class EntrySaysItsStatusProperties(unittest.TestCase):
    """Whatever a Check's report posts to GitHub, the Run Record is told the
    same result, once."""

    @settings(max_examples=40)
    @given(report_rc, report_why, st.sampled_from(['enforce', 'report']), st.booleans(),
           st.one_of(st.just(''), st.integers(1, 3600).map(str)),
           st.sampled_from(['pull/7', 'pull/7/head', 'heads/main', 'main']), st.sampled_from(['1', '1', '0', '']))
    def test_every_reported_status_is_one_entry_with_the_same_result(self, rc, why, ring_mode, flaky, started, ref,
                                                                       send):
        # 6608de43 (#645): the Engine had the sender (record.sh) but no step
        # called it, so the Run Record never heard a Check's result while
        # GitHub showed its Status: no Entry said anything. Now each Status the report
        # posts is sent as an event from the code that posts it: exactly one
        # result for the Check (after at most one Running, when its pod's
        # start is known), whose type is the Status's real meaning: a pass
        # is passed; a failure is failed, report_only when a soft Ring or the
        # Flaky list turned it into a success; a Check that never ran is
        # broke, or stopped for a newer commit when the stale gate said so.
        # Only a pull request has an Entry, and with sending off no call is
        # made at all.
        record_events.GITHUB = _github_template()
        rx = record_events.Receiver()
        try:
            r, lines, _ = record_events.run_github(
                rx.url, 'report', send=send, ref=ref, ring_mode=ring_mode, flaky='1' if flaky else '', check='lint',
                rc=rc, why=why, started=str(record_events.CREATED + int(started)) if started else '')
            got = record_events.events(rx)
        finally:
            rx.close()
        self.assertEqual(r.returncode, 0, r.stderr[-1500:])
        mine = [l.split('|', 2) for l in lines if l.split('|', 2)[1:2] == ['argo-ci/lint']]
        self.assertTrue(mine, f'no Status for the Check\n{r.stdout[-1500:]}')
        if send != '1':
            self.assertEqual(rx.requests, [], 'record-send is off, yet the Run Record was called')
            return
        if not ref.startswith('pull/'):
            self.assertEqual(got, [], f'a branch commit has no Entry, yet {got!r} was sent')
            return
        state, _, description = mine[-1]
        want_type, want_ro, want_code = entry_for(state, description)
        results = [e for e in got if e.get('check') == 'lint' and e.get('type') != 'running']
        running = [e for e in got if e.get('check') == 'lint' and e.get('type') == 'running']
        self.assertEqual(len(results), 1, f'Status {state} {description!r}: want one result event, got {got!r}')
        [e] = results
        self.assertEqual(e['type'], want_type, f'Status {state} {description!r}, Entry {e!r}')
        if want_ro is not None:
            self.assertIs(e.get('report_only'), want_ro, f'Status {state} {description!r}, Entry {e!r}')
        if want_code is not None:
            self.assertEqual(e.get('reason_code'), want_code, f'Status {state} {description!r}, Entry {e!r}')
        self.assertEqual((e.get('head'), str(e.get('pr'))), (record_events.SHA, '7'), repr(e))
        self.assertLessEqual(len(running), 1, repr(got))
        if running:
            self.assertLess(got.index(running[0]), got.index(e), f'Running came after the result: {got!r}')


if __name__ == '__main__':
    unittest.main()
