"""Verbs (#462): an agent's `/argo-ci <verb> ...` PR comment becomes a
Workflow only through ci-verbs' parse(), which must let through nothing but a
listed app, a listed namespace, a listed helm release, a known kind, or a
name of the right shape (ADR 0025). The verb templates check the same lists
again before they touch the cluster.

parse() is cut from the real CronWorkflow (components/verbs/verbs.yaml) and
run with the lists in a temp folder, as tests/test_ci_verbs_parse.py does.
Before #462 there were no verbs: every line is refused, so the acceptance
property fails there on an assertion.

INV-V1: "only a listed app or namespace gets through". Refuted 5 Dec 2026,
fixed after: the lists were read with `grep -Fxq "$value" <list>`, so a
value that starts with `-` was read by grep as options: `-eargo-ci` is the
pattern argo-ci (a listed line, so it matched) and `-vex` matches any listed
line but x. parse() accepted `/argo-ci get pods -eargo-ci`, and the
verb-get, verb-logs and verb-restart templates' own guard (the same grep)
accepted it too. RBAC (the Overlay's Roles) still bounded what could be
reached, but the "one run of a verb on a target at a time" lock keys on the
value as typed, so `-vex/../../<ns>/deployments/<dep>` (curl squashes the
`..`) restarted the listed Deployment under another target, beside a run
already restarting it. The fix reads every list with `grep -Fxq -e`;
OptionLikeValueProperties holds parse() and each template guard to it.
"""
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path

from hypothesis import example, given, settings, strategies as st

import props

LABEL = st.from_regex(r'\A[a-z][a-z0-9-]{0,10}[a-z0-9]\Z')


def verbs_file():
    try:
        return props.engine('components/verbs/verbs.yaml')
    except FileNotFoundError:
        return None  # before #462: no verbs


def parse_source():
    f = verbs_file()
    if f is None:
        return None
    src = props.docs(f)[0]['spec']['workflowSpec']['templates'][0]['script']['source']
    return src[src.index('word='):src.index('# reply REPO')]


def template_source(name):
    for d in props.docs(props.engine('components/verbs/templates.yaml')):
        if d.get('metadata', {}).get('name') == name:
            for t in d['spec']['templates']:
                if 'script' in t:
                    return t['script']['source']
    raise KeyError(name)


def template_guard(src, var, listname):
    """The template's list check for $VAR: the grep line and the lines its
    trailing backslashes continue (its `|| { say ...; exit 1; }`), as one
    command, run as shipped."""
    lines = src.splitlines()
    i = next(i for i, l in enumerate(lines)
             if 'grep' in l and f'"${var}"' in l and f'/verbs-config/{listname}' in l)
    out = [lines[i]]
    while out[-1].rstrip().endswith('\\'):
        i += 1
        out.append(lines[i])
    return '\n'.join(out)


def lists(d, restart, read, releases):
    Path(d, 'restart-apps').write_text(''.join(a + '\n' for a in restart))
    Path(d, 'read-namespaces').write_text(''.join(n + '\n' for n in read))
    Path(d, 'helm-releases').write_text(''.join(f'{r} ns https://x {r} 1.0.0 a/values.yaml\n' for r in releases))


def parse(line, restart=(), read=(), releases=(), shell=None):
    """(verb, args as a list of {name, value}, target), or None when parse
    refuses the line."""
    src = parse_source()
    if src is None:
        return None
    with tempfile.TemporaryDirectory() as d:
        lists(d, restart, read, releases)
        script = src.replace('/verbs-config', d) + \
            '\nwhy=; if parse "$LINE"; then echo "$verb"; echo "$args"; echo "$target"; else echo "NO $why"; fi\n'
        # stdin is empty: the poller's own loop feeds parse the rest of its
        # asks, which only makes a `-v...` value match more lines.
        r = props.sh(script, env={'PATH': '/usr/bin:/bin', 'LINE': line}, shell=shell)
    out = r.stdout.splitlines()
    assert out, r.stderr
    if out[0].startswith('NO'):
        return None
    return out[0], json.loads(out[1]), out[2]


def values(args):
    return {a['name']: a['value'] for a in args}


@st.composite
def config(draw):
    read = draw(st.lists(LABEL, min_size=1, max_size=3, unique=True))
    apps = draw(st.lists(st.tuples(LABEL, LABEL).map('/'.join), min_size=1, max_size=3, unique=True))
    releases = draw(st.lists(LABEL, min_size=1, max_size=2, unique=True))
    return read, apps, releases


class AcceptProperties(unittest.TestCase):
    """#462: a well-formed ask naming what the Overlay lists becomes exactly
    that verb with exactly those values."""

    @settings(report_multiple_bugs=False)  # explicit examples failing differently: one report
    @example(cfg=(['argo-ci'], ['ns/app'], ['web']), pick=0, name='pod-1', lines=50,
             sha='a' * 40, shell=props.shells()[0])
    @given(cfg=config(), pick=st.integers(0, 2), name=LABEL, lines=st.integers(1, 200),
           sha=st.from_regex(r'\A[0-9a-f]{40}\Z'), shell=st.sampled_from(props.shells()))
    def test_a_listed_app_namespace_or_release_is_accepted_with_exactly_its_values(self, cfg, pick, name, lines, sha, shell):
        read, apps, releases = cfg
        ns, app, rel = read[pick % len(read)], apps[pick % len(apps)], releases[pick % len(releases)]
        kw = dict(restart=apps, read=read, releases=releases, shell=shell)
        cases = [
            (f'/argo-ci restart {app}', 'restart', {'app': app}),
            (f'/argo-ci get pods {ns} {name}', 'get', {'kind': 'pods', 'namespace': ns, 'name': name}),
            (f'/argo-ci get events {ns}', 'get', {'kind': 'events', 'namespace': ns, 'name': ''}),
            (f'/argo-ci logs {ns} {name} {lines}', 'logs',
             {'namespace': ns, 'pod': name, 'container': '', 'lines': str(lines)}),
            (f'/argo-ci diff {rel} {sha}', 'diff', {'release': rel, 'ref': sha}),
            (f'/argo-ci stop-run ci-{name}-{sha[:12]}', 'stop-run', {'run': f'ci-{name}-{sha[:12]}'}),
        ]
        for line, verb, want in cases:
            got = parse(line, **kw)
            self.assertIsNotNone(got, line)
            self.assertEqual((got[0], values(got[1])), (verb, want), line)


# Words an ask can carry: listed, unlisted, odd shapes, and grep options.
def any_word(cfg):
    read, apps, releases = cfg
    listed = read + apps + releases
    return st.one_of(
        st.sampled_from(listed), LABEL, st.tuples(LABEL, LABEL).map('/'.join),
        st.sampled_from(['pods', 'secrets', 'configmaps', 'events', 'workflows', '0', '201', '50', '*', '..',
                         'a' * 40, 'ci-x-0123456789ab', 'kube-system', 'ns/../kube-system', 'A_B', ';rm', '$(id)']),
        st.text(st.characters(min_codepoint=33, max_codepoint=126, blacklist_characters='-'), min_size=1, max_size=12))


def option_word(cfg):
    read, apps, releases = cfg
    return st.tuples(st.sampled_from(['-e', '-ve', '-xe', '-ie']), st.sampled_from(read + apps + ['x'])).map(''.join)


KINDS = {'pods', 'events', 'deployments', 'statefulsets', 'daemonsets', 'workflows', 'applications'}
ARITY = {'stop-run': (1, 1), 'restart': (1, 1), 'get': (2, 3), 'logs': (2, 4), 'diff': (1, 2), 'apply': (1, 2)}


@st.composite
def asks(draw, options=False):
    """An ask shaped like a real one: a verb with about the right number of
    words, each listed, unlisted, odd, or (with OPTIONS) a grep option."""
    cfg = draw(config())
    read, apps, releases = cfg
    w = st.one_of(any_word(cfg), option_word(cfg)) if options else any_word(cfg)
    verb = draw(st.sampled_from(sorted(ARITY)))
    lo, hi = ARITY[verb]
    first = {'stop-run': st.one_of(st.from_regex(r'\Aci-[a-z0-9-]{1,8}-[0-9a-f]{12}(-vm)?\Z'), w),
             'restart': st.one_of(st.sampled_from(apps), st.tuples(LABEL, LABEL).map('/'.join), w),
             'get': st.one_of(st.sampled_from(sorted(KINDS)), w),
             'logs': st.one_of(st.sampled_from(read), LABEL, w),
             'diff': st.one_of(st.sampled_from(releases), LABEL, w),
             'apply': st.one_of(st.sampled_from(releases), LABEL, w)}[verb]
    rest = {'get': [st.one_of(st.sampled_from(read), LABEL, w), st.one_of(LABEL, w)],
            'logs': [st.one_of(LABEL, w), st.one_of(LABEL, st.integers(0, 250).map(str), w),
                     st.one_of(st.integers(0, 250).map(str), w)],
            'diff': [st.one_of(st.from_regex(r'\A[0-9a-f]{40}\Z'), w)],
            'apply': [st.one_of(st.from_regex(r'\A[0-9a-f]{40}\Z'), w)]}.get(verb, [])
    n = draw(st.one_of(st.integers(lo, hi), st.integers(max(lo - 1, 1), hi + 1)))
    words = [draw(first)] + [draw(rest[i] if i < len(rest) else w) for i in range(n - 1)]
    return cfg, '/argo-ci ' + verb + ' ' + ' '.join(words)


RUN_NAME = re.compile(r'^ci-[a-z0-9-]+-[0-9a-f]{12}(-vm)?$')
K8S_NAME = re.compile(r'^[a-z0-9]([a-z0-9.-]{0,251}[a-z0-9])?$')


def bounded(cfg, got):
    """The rule every accepted ask must keep (raises AssertionError if not)."""
    read, apps, releases = cfg
    verb, args, _ = got
    v = values(args)
    if verb == 'stop-run':
        assert RUN_NAME.match(v['run']), v
    elif verb == 'restart':
        assert v['app'] in apps, f'restart of unlisted {v["app"]!r}'
    elif verb == 'get':
        assert v['kind'] in KINDS, v
        assert v['namespace'] in read, f'get in unlisted namespace {v["namespace"]!r}'
        assert v['name'] == '' or K8S_NAME.match(v['name']), v
    elif verb == 'logs':
        assert v['namespace'] in read, f'logs in unlisted namespace {v["namespace"]!r}'
        assert K8S_NAME.match(v['pod']), v
        assert re.match(r'^[a-z0-9.-]{0,63}$', v['container']), v
        assert 1 <= int(v['lines']) <= 200, v
    elif verb in ('diff', 'apply'):
        assert v['release'] in releases, v
        assert v['ref'] == '' or re.match(r'^[0-9a-f]{40}$', v['ref']), v
    else:
        raise AssertionError(f'unknown verb {verb}')


class BoundProperties(unittest.TestCase):
    """INV-V1's part that holds: with no word that starts with `-`, every
    accepted ask names only listed apps, namespaces and releases, known
    kinds, and names, runs, shas and line counts of the right shape."""

    @example(ask=((['argo-ci', 'argocd'], ['ns/app'], ['web']), '/argo-ci restart ns/app'), shell=props.shells()[0])
    @example(ask=((['argo-ci', 'argocd'], ['ns/app'], ['web']), '/argo-ci stop-run ci-x-0123456789ab'), shell=props.shells()[0])
    @example(ask=((['argo-ci', 'argocd'], ['ns/app'], ['web']), '/argo-ci diff web aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'), shell=props.shells()[0])
    @example(ask=((['argo-ci', 'argocd'], ['ns/app'], ['web']), '/argo-ci logs argocd pod-1 main 200'), shell=props.shells()[0])
    @example(ask=((['argo-ci', 'argocd'], ['ns/app'], ['web']), '/argo-ci get pods argo-ci'), shell=props.shells()[0])
    @example(ask=((['argo-ci', 'argocd'], ['ns/app'], ['web']), '/argo-ci get pods kube-system'), shell=props.shells()[0])
    @example(ask=((['argo-ci', 'argocd'], ['ns/app'], ['web']), '/argo-ci logs kube-system pod-1'), shell=props.shells()[0])
    @example(ask=((['argo-ci', 'argocd'], ['ns/app'], ['web']), '/argo-ci restart kube-system/coredns'), shell=props.shells()[0])
    @example(ask=((['argo-ci', 'argocd'], ['ns/app'], ['web']), '/argo-ci apply other'), shell=props.shells()[0])
    @given(ask=asks(), shell=st.sampled_from(props.shells()))
    def test_an_accepted_ask_names_only_listed_things_and_well_formed_values(self, ask, shell):
        (read, apps, releases), line = ask
        got = parse(line, restart=apps, read=read, releases=releases, shell=shell)
        if got is not None:
            bounded((read, apps, releases), got)


class OptionLikeValueProperties(unittest.TestCase):
    """INV-V1 (module docstring): a value that grep could read as options
    passes neither the parse() list check nor the template guard."""

    def test_parse_refuses_an_unlisted_namespace_or_app_that_looks_like_a_grep_option(self):
        read, apps, releases = ['argo-ci', 'argocd'], ['argo-workflows/controller'], ['web']
        cases = [('/argo-ci get pods -eargo-ci', 'namespace', read),
                 ('/argo-ci logs -vekube-system pod-1', 'namespace', read),
                 ('/argo-ci restart -eargo-workflows/controller', 'app', apps)]
        for shell in props.shells():
            for line, field, listed in cases:
                got = parse(line, restart=apps, read=read, releases=releases, shell=shell)
                if got is not None:
                    self.assertIn(values(got[1])[field], listed, (shell, line))

    @example(ask=((['argo-ci', 'argocd'], ['ns/app'], ['web']), '/argo-ci get pods -eargo-ci'))
    @example(ask=((['argo-ci', 'argocd'], ['ns/app'], ['web']), '/argo-ci diff web'))
    @given(ask=asks(options=True))
    def test_an_ask_with_option_like_values_still_names_only_listed_things(self, ask):
        (read, apps, releases), line = ask
        got = parse(line, restart=apps, read=read, releases=releases)
        if got is not None:
            bounded((read, apps, releases), got)

    def test_the_template_guards_refuse_an_option_like_namespace_or_app(self):
        guards = {'verb-get': ('NAMESPACE', 'read-namespaces', '-eargo-ci'),
                  'verb-logs': ('NAMESPACE', 'read-namespaces', '-vekube-system'),
                  'verb-restart': ('APP', 'restart-apps', '-eargo-workflows/controller')}
        for tpl, (var, listname, value) in guards.items():
            guard = template_guard(template_source(tpl), var, listname)
            for shell in props.shells():
                with tempfile.TemporaryDirectory() as d:
                    lists(d, ['argo-workflows/controller'], ['argo-ci', 'argocd'], ['web'])
                    script = 'say() { :; }\n( ' + guard.replace('/verbs-config', d) + '\n) && echo ACCEPTED || echo REFUSED'
                    r = props.sh(script, env={'PATH': '/usr/bin:/bin', var: value}, shell=shell)
                self.assertEqual(r.stdout.strip(), 'REFUSED', (tpl, shell, value, r.stderr))


if __name__ == '__main__':
    unittest.main()
