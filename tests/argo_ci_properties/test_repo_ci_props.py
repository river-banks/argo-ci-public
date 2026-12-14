"""repo-ci's own steps, as rules: the list of Checks to run (the find
step's /tmp/checks.json) and the clone. Each test names the bug it would
have caught."""
import json
import os
import re
import tempfile
import unittest

from hypothesis import given, strategies as st

import props


def add_item_command():
    """repo-ci's jq call that adds one Check to /tmp/checks.json: from its
    `jq -c` line to the `>/tmp/checks.next` line, as the Engine has it."""
    lines = props.engine('repo-ci.yaml').read_text().splitlines()
    end = next(i for i, l in enumerate(lines) if '{services: $services}' in l)
    start = max(i for i in range(end) if lines[i].lstrip().startswith('jq -c '))
    stop = next(i for i in range(end, len(lines)) if '>/tmp/checks.next' in lines[i])
    return '\n'.join(lines[start:stop + 1])


def item_for(services, lane='sandbox'):
    """The item repo-ci adds for a Check with these Services."""
    with tempfile.TemporaryDirectory() as t:
        os.makedirs(f'{t}/words')
        with open(f'{t}/words/c', 'w') as f:
            f.write('{}')
        with open(f'{t}/checks.json', 'w') as f:
            f.write('[]')
        cmd = add_item_command().replace('/tmp/', t + '/')
        r = props.sh('moment_of() { :; }\n' + cmd, env={
            'PATH': '/usr/bin:/bin', 'name': 'c', 'file': 'c.sh', 'lane': lane, 'image': 'img',
            'fetch': '', 'svc': json.dumps(services), 'ring': '1', 'runon': '', 'path': 'c.sh'})
        assert r.returncode == 0, r.stderr
        with open(f'{t}/checks.next') as f:
            return json.load(f)[-1]


def argo_text(value):
    """What Argo writes for {{item.services}}: a list as its JSON; a string
    as its JSON text with the quotes still escaped (Item.String), so a
    string holding JSON with quotes in it no longer parses."""
    if isinstance(value, str):
        return json.dumps(value)[1:-1]
    return json.dumps(value)


NAME = st.text(alphabet='abcdefghijklmnopqrstuvwxyz0123456789-', min_size=1, max_size=12)
SERVICE = st.fixed_dictionaries({'name': NAME, 'image': NAME},
                                optional={'args': st.lists(NAME, max_size=3),
                                          'env': st.lists(st.fixed_dictionaries({'name': NAME, 'value': NAME}),
                                                          max_size=2)})


class ServicesProperties(unittest.TestCase):
    # #254: repo-ci put a Sandbox Check's Services into its item as a JSON
    # string (--arg), so Argo filled {{item.services}} with escaped quotes and
    # run-sandbox's podSpecPatch did not parse: every Sandbox Check with a
    # Service failed before its pod was made. "[]" has no quotes, so Checks
    # with none passed.
    @given(st.lists(SERVICE, max_size=3))
    def test_argo_reads_back_the_exact_services_list_a_sandbox_check_has(self, services):
        text = argo_text(item_for(services)['services'])
        try:
            got = json.loads(text)
        except ValueError:
            self.fail(f'podSpecPatch gets {text!r}, which is not JSON')
        self.assertEqual(got, services)


MOVED_PAST = '[ -n "$head" ] && [ "$head" != "$SHA" ]; then'


def clone_template():
    t = props.template('repo-ci.yaml', 'clone')
    assert MOVED_PAST in t['script']['source'], 'the moved-past test left clone; update this test'
    return t


def moved_past_exit(head, sha):
    """clone's exit code when the PR's head is `head` and the run's commit
    `sha`, from its own moved-past branch (None: it went on)."""
    src = clone_template()['script']['source'].splitlines()
    start = next(i for i, l in enumerate(src) if MOVED_PAST in l)
    indent = len(src[start]) - len(src[start].lstrip())
    end = next(i for i in range(start + 1, len(src))
               if src[i].strip() == 'fi' and len(src[i]) - len(src[i].lstrip()) == indent)
    block = '\n'.join(src[start:end + 1])
    r = props.sh('for _ in 1; do\n' + block + '\ndone\necho went-on\n',
                 env={'PATH': '/usr/bin:/bin', 'head': head, 'SHA': sha, 'REF': 'pull/7', 'n': '7'})
    return None if 'went-on' in r.stdout else r.returncode


def argo_retries(code):
    """Whether Argo tries clone again after it ended with `code`, by its
    retryStrategy (limit, and an expression of the one form the Engine uses)."""
    rs = clone_template().get('retryStrategy') or {}
    if int(rs.get('limit', 0)) < 1:
        return False
    expr = rs.get('expression')
    if expr is None:
        return code != 0
    m = re.fullmatch(r'asInt\(lastRetry\.exitCode\) != (\d+)', expr.strip())
    assert m, f'unexpected retry expression {expr!r}; update this test'
    return code != 0 and code != int(m.group(1))


SHA = st.text(alphabet='0123456789abcdef', min_size=40, max_size=40)


class CloneProperties(unittest.TestCase):
    # 92bb4525 (#837): clone exited 1 when the PR had moved past the run's
    # commit, and its retryStrategy retried every failure, so each superseded
    # run held its slot for a second try that found the same new head (the
    # poller starts the new commit on its own). Now that exit is one the
    # retryStrategy leaves alone.
    @given(SHA, SHA)
    def test_a_clone_that_finds_the_pr_moved_past_is_never_tried_again(self, head, sha):
        code = moved_past_exit(head, sha)
        if head == sha:
            self.assertIsNone(code)
        else:
            self.assertNotEqual(code, 0)
            self.assertFalse(argo_retries(code), f'clone exit {code} is retried')


def service_containers(lines):
    """repo-ci's services() on a check file with these header lines: the
    containers' JSON list, or None when it refuses the file."""
    fn = props.function(props.engine('repo-ci.yaml').read_text(), 'services')
    with tempfile.TemporaryDirectory() as t:
        with open(f'{t}/check.sh', 'w') as f:
            f.write('#!/bin/sh\n' + ''.join(l + '\n' for l in lines) + 'true\n')
        script = ('pinned() { case "$1" in *:*@sha256:*) return 0 ;; esac; return 1; }\n'
                  'mirror() { printf %s "$1"; }\n' + fn.replace('/tmp/', t + '/') + 'services\n')
        r = props.sh(script, env={'PATH': '/usr/bin:/bin', 'path': f'{t}/check.sh', 'file': 'check.sh'})
        return json.loads(r.stdout) if r.returncode == 0 else None


@st.composite
def service_headers(draw):
    names = draw(st.lists(NAME.filter(lambda n: n[0].isalpha()), min_size=1, max_size=3, unique=True))
    lines = []
    for n in names:
        lines.append(f'# argo-ci service: {n} postgres:17.2@sha256:{"a" * 64} {draw(st.integers(1, 65535))}')
        if draw(st.booleans()):
            lines.append(f'# argo-ci service-env: {n} POSTGRES_PASSWORD=x')
        if draw(st.integers(0, 3)):  # most Services give a command, some don't
            lines.append(f'# argo-ci service-command: {n} ' + ' '.join(draw(st.lists(NAME, min_size=1, max_size=3))))
    return draw(st.permutations(lines))


class ServiceCommandProperties(unittest.TestCase):
    # #259: a Service container had no command, so Argo read the image's
    # entrypoint from the registry while it built the pod; on 17 Oct 2026 the
    # Harbor proxy answered NOT_FOUND for postgres:17.2's config and
    # a Service check errored before it ran. Every Service repo-ci
    # hands Argo now carries its command; a check that gives none is refused.
    @given(service_headers())
    def test_no_service_reaches_argo_without_a_command(self, lines):
        containers = service_containers(lines)
        named = {l.split()[3] for l in lines if l.startswith('# argo-ci service: ')}
        given_cmd = {l.split()[3] for l in lines if l.startswith('# argo-ci service-command: ')}
        if named == given_cmd:
            self.assertIsNotNone(containers, 'a check whose every Service has a command is refused')
        for c in containers or []:
            self.assertTrue(c.get('command'), f'{c["name"]} has no command: Argo asks the registry')


if __name__ == '__main__':
    unittest.main()
