"""Status reporting's health (#476, ticket #486): the Run's exit handler (the
ci-report `github` template, action finish) records what GitHub and the token
mint answered as its `deps` output, and a refused post changes nothing else.
"""
import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'
SCRIPTS = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']
REPORT = yaml.safe_load((ENGINE / 'ci-report.yaml').read_text())
GITHUB = next(t for t in REPORT['spec']['templates'] if t['name'] == 'github')

CURL = r'''#!/usr/bin/env python3
import os, sys
a = sys.argv[1:]
code, body = os.environ['FAKE_CODE'], os.environ.get('FAKE_BODY', '{}')
if '-D' in a:
    open(a[a.index('-D') + 1], 'w').write('HTTP/2 %s\r\n' % code)
if '-o' in a:
    open(a[a.index('-o') + 1], 'w').write(body)
print(code, end='')
'''


def post_status(code, body='{}'):
    """Runs the real gh_api against a fake GitHub that answers CODE."""
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        (d / 'bin').mkdir()
        (d / 'github.sh').write_text(SCRIPTS['github.sh'])
        (d / 'dep-reason.sh').write_text(SCRIPTS['dep-reason.sh'])
        curl = d / 'bin/curl'
        curl.write_text(CURL)
        curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
        script = f'''
. {d}/dep-reason.sh
. {d}/github.sh
TOKEN=t
gh_api POST /repos/o/r/statuses/abc '{{"state":"success"}}' >/dev/null 2>&1; echo "post exit $?"
dep_dump
'''
        env = dict(os.environ, PATH=f'{d}/bin:' + os.environ['PATH'], DEP_NOTES=str(d / 'notes'),
                   FAKE_CODE=str(code), FAKE_BODY=body)
        out = subprocess.run(['sh', '-c', script], env=env, text=True, capture_output=True, check=True).stdout.splitlines()
        return out[0], json.loads(out[1])


def mint(body, perms_file):
    """Runs the real install_token against a fake GitHub that answers 201 BODY."""
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        (d / 'bin').mkdir()
        (d / 'github.sh').write_text(SCRIPTS['github.sh'])
        curl = d / 'bin/curl'
        curl.write_text(CURL)
        curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
        script = f'. {d}/github.sh\n_IT_PERMS="$1" install_token jwt 11 \'{{}}\''
        env = dict(os.environ, PATH=f'{d}/bin:' + os.environ['PATH'], FAKE_CODE='201', FAKE_BODY=body)
        return subprocess.run(['sh', '-c', script, 'sh', perms_file], env=env, text=True,
                              capture_output=True, check=True).stdout


class TokenPermissions(unittest.TestCase):
    """A whole-App token's permissions are kept, so post_check_run can leave
    out a call the App may not make instead of drawing a 403 that marks
    GitHub down for status reporting (ArgoCIDependencyDown, 24 Nov 2026)."""

    def test_the_permissions_github_gave_are_kept(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'o_r'
            token = mint('{"token":"ghs_x","permissions":{"statuses":"write","contents":"read"}}', str(f))
            self.assertEqual(token.strip(), 'ghs_x')
            self.assertEqual(json.loads(f.read_text()), {'statuses': 'write', 'contents': 'read'})
            self.assertEqual([p.name for p in Path(d).iterdir()], ['o_r'])  # no temporary file left

    def test_an_answer_without_permissions_keeps_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'o_r'
            self.assertEqual(mint('{"token":"ghs_x"}', str(f)).strip(), 'ghs_x')
            self.assertFalse(f.exists())  # not known, so post_check_run still tries

    def test_only_a_whole_token_is_kept(self):
        token_for = SCRIPTS['github.sh'].split('token_for() {', 1)[1].split('\n    }\n', 1)[0]
        self.assertIn('if [ -z "${2:-}" ]; then _IT_PERMS=$(gh_perms_file "$1"); else _IT_PERMS=; fi', token_for)


class StatusReportingDeps(unittest.TestCase):
    def test_a_403_posting_a_status_is_forbidden_403(self):
        exit_line, deps = post_status(403, '{"message":"Resource not accessible by integration"}')
        self.assertEqual(deps, {'github-api': 'forbidden_403'})
        self.assertEqual(exit_line, 'post exit 22')  # the failure itself is unchanged

    def test_a_post_that_worked_is_ok(self):
        self.assertEqual(post_status(201)[1], {'github-api': 'ok'})

    def test_the_finish_step_writes_deps_on_the_way_out(self):
        source = GITHUB['script']['source']
        self.assertIn('. /ci-scripts/dep-reason.sh', source)
        # Sourced before github.sh, which only notes calls once it is there.
        self.assertLess(source.index('dep-reason.sh'), source.index('/ci-scripts/github.sh'))
        self.assertIn("trap 'dep_dump >/tmp/deps' EXIT", source)
        # The Check-run trap that replaces it must still write them.
        self.assertIn("post_check_run \"$REPO\" \"$PR\" \"$SHA\" || true; dep_dump >/tmp/deps' EXIT", source)

    def test_the_step_declares_deps_as_an_output(self):
        out = {p['name']: p for p in GITHUB['outputs']['parameters']}
        # A pod that died before writing it gets "none", not JSON, so ci-watch
        # skips it and keeps the last answer (F8, INV-W1).
        self.assertEqual(out['deps']['valueFrom'], {'path': '/tmp/deps', 'default': 'none'})


if __name__ == '__main__':
    unittest.main()
