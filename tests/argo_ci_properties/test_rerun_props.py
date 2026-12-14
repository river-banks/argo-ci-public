"""Properties of re-running a commit: ci-rerun (rerun.yaml) honours a
trusted /argo-ci rerun and never drops one silently; repo-ci's finish says
why CI broke so a broken run can be re-run; and no GitHub call or status
step can hang a run slot.

ci-rerun is run whole, against the fake cluster and fake GitHub of
tests/test_ci_terminal_rerun.py (its run_fixture), on the rerun.yaml under
props.ROOT. The finish step is cut from wherever it lives (repo-ci.yaml's
github template, later ci-report.yaml's) and run with the real github.sh,
its network calls stood in for.

Each property names the bug it would have caught (tests/bugs.tsv); the ledger runs
it on the code from just before that bug's fix and expects it to fail."""
import json
import os
import re
import shlex
import sys
import tempfile
import unittest
from pathlib import Path

from hypothesis import example, given, settings, strategies as st

import props

# The ci-rerun harness: tests/test_ci_terminal_rerun.py.
sys.path.insert(0, str(props.HERE.parent))
import test_ci_terminal_rerun as R  # noqa: E402
import test_github_props as G  # noqa: E402


# --- ci-rerun ---------------------------------------------------------------

def run_rerun(state, priority='1'):
    """One ci-rerun poll of the fixture STATE (test_ci_terminal_rerun's
    shape), on props.ROOT's rerun.yaml. Returns the final state, with
    posted_statuses and pr_comments."""
    manifest = props.engine('rerun.yaml').read_text()
    # The image's package install: the tools are here already. The harness
    # drops today's `timeout 60 apk add`; older trees had no timeout.
    manifest = re.sub(r'^(\s*)(timeout \d+ )?apk add [^\n]*$', r'\1:', manifest, flags=re.M)
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / 'rerun.yaml'
        path.write_text(manifest)
        old = {k: os.environ.get(k) for k in ('RERUN_MANIFEST', 'REPOS')}
        # REPOS: the repo list before watched_repos (github.sh) read it.
        os.environ.update(RERUN_MANIFEST=str(path), REPOS=R.REPO)
        try:
            return R.TerminalRerunTests('run_fixture').run_fixture(state, priority=priority)
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


comment_ids = st.integers(100, 999999)
trusted = st.sampled_from(['OWNER', 'MEMBER', 'COLLABORATOR'])
asks = st.sampled_from(['/argo-ci rerun', '/argo-ci rerun please', 'CI broke?\n/argo-ci rerun',
                        '  /argo-ci rerun\nthanks', 'flaky clone\n\n/argo-ci rerun now'])
# What a pending argo-ci/all says while its run is going, or was when the
# run's exit handler died: never one of ci-rerun's own "Re-run" marks.
pending_words = st.sampled_from(['Running checks', 'Waiting for the other argo-ci checks', 'Waiting for a VM',
                                 'Waiting for the Sandbox Lane (vm run started)', 'Picked up'])


@st.composite
def asked(draw, words=pending_words):
    """A failed run's commit, its argo-ci/all still pending and linked to
    the run with its uid, and one trusted /argo-ci rerun newer than it."""
    state = R.fixture()
    run = state['workflow']
    uid = str(draw(st.uuids()))
    run['metadata']['uid'] = uid
    run['metadata']['resourceVersion'] = str(draw(st.integers(1, 10 ** 7)))
    run['status']['phase'] = draw(st.sampled_from(['Failed', 'Error']))
    cid = draw(comment_ids)
    state['statuses'][0].update(description=draw(words), target_url=R.URL + '?uid=' + uid)
    state['comments'] = [{'id': cid, 'created_at': '2026-10-16T04:00:00Z', 'user': {'login': 'maintainer'},
                          'author_association': draw(trusted), 'body': draw(asks)}]
    return state


def writes(result):
    return [x for x in result['requests'] if x['method'] != 'GET']


class RerunProperties(unittest.TestCase):
    """ci-rerun: a trusted /argo-ci rerun on a commit CI is done with."""

    def assert_rerun(self, state, result):
        run = state['workflow']['metadata']
        cid = state['comments'][0]['id']
        w = writes(result)
        self.assertEqual([x['method'] for x in w], ['DELETE', 'POST'], (state['statuses'], result['posted_statuses']))
        self.assertEqual(w[0]['data'], {'preconditions': {'uid': run['uid'], 'resourceVersion': run['resourceVersion']}})
        created = w[1]['data']
        self.assertEqual(created['metadata']['name'], R.NAME)
        params = {p['name']: p['value'] for p in created['spec']['arguments']['parameters']}
        self.assertEqual((params['repo'], params['sha'], params['ref']), (R.REPO, R.SHA, 'pull/100'))
        self.assertEqual(result['posted_statuses'], [{'repo': R.REPO, 'sha': R.SHA, 'state': 'pending',
                                                      'context': 'argo-ci/all',
                                                      'description': f'Re-run asked in comment {cid}'}])

    @settings(max_examples=6)
    @given(asked())
    def test_a_failed_run_left_pending_is_rerun_on_a_trusted_comment(self, state):
        # #193 (9ee84ae1): a run whose exit handler died left argo-ci/all
        # pending though the run had Failed; ci-rerun took pending for a
        # live run and dropped every /argo-ci rerun on it, so the commit
        # stayed pending for good.
        self.assert_rerun(state, run_rerun(state))

    @settings(max_examples=6)
    @given(asked(words=st.sampled_from(['Queued', 'Running checks', 'Waiting for the other argo-ci checks'])),
           st.sampled_from(['bare', 'uid']),
           st.text('abcdefghijklmnopqrstuvwxyz0123456789/', min_size=1, max_size=6))
    def test_a_status_linked_to_the_run_with_or_without_its_uid_is_that_run(self, state, link, other):
        # #321 (63b69379): the poller links "Queued" to the run before it
        # has a uid. When the exit handler then died, the status stayed
        # linked without the uid, and ci-rerun read the failed run as
        # someone else's and kept it as live. A link to the run's name,
        # with its uid or with none, is that run; a link to any other run
        # name is not.
        uid = state['workflow']['metadata']['uid']
        state['statuses'][0]['target_url'] = R.URL if link == 'bare' else R.URL + '?uid=' + uid
        self.assert_rerun(state, run_rerun(state))
        state['statuses'][0]['target_url'] = R.URL + other
        result = run_rerun(state)
        self.assertEqual(writes(result), [])
        self.assertEqual(result['posted_statuses'], [])

    @settings(max_examples=6)
    @given(asked(), st.sampled_from(['gone', 'live']))
    def test_a_trusted_comment_is_answered_or_rerun_never_dropped(self, state, case):
        # #726 (d8f4e4f0): a /argo-ci rerun on a commit whose argo-ci/all
        # was pending did nothing and said nothing. When the run had been
        # deleted with its status still pending, the commit stayed pending
        # for good; when it was still going, the ask went unanswered. Every
        # trusted comment now gets its re-run or one answer on the PR,
        # keyed on its id, and only one however often ci-rerun polls.
        cid = state['comments'][0]['id']
        if case == 'gone':
            state['workflow'] = None
        else:
            run = state['workflow']
            run['metadata']['labels']['workflows.argoproj.io/completed'] = 'false'
            run['status']['phase'] = 'Running'
            run['spec']['priority'] = 1
        result = run_rerun(state)
        marker = f'<!-- argo-ci-rerun:{cid} -->'
        answers = [c for c in result.get('pr_comments', []) if c['body'].splitlines()[:1] == [marker]]
        rerun = [s for s in result['posted_statuses'] if s['description'] == f'Re-run asked in comment {cid}']
        self.assertTrue(rerun or len(answers) == 1, (case, result['posted_statuses'], result.get('pr_comments')))
        self.assertLessEqual(len(answers), 1)
        if case == 'live':
            self.assertEqual(writes(result), [])
            # The answer is on the PR now: the next poll says nothing more.
            state['comments'].append({'id': cid + 1, 'created_at': '2026-10-16T04:01:00Z',
                                      'user': {'login': 'ci-bot[bot]'}, 'author_association': 'NONE',
                                      'body': answers[0]['body']})
            self.assertNotIn('pr_comments', run_rerun(state))


# --- repo-ci's finish: why CI broke -----------------------------------------

def finish_template():
    """The template whose finish action sums up a run: repo-ci.yaml's
    github, later ci-report.yaml's."""
    for name in ('ci-report.yaml', 'repo-ci.yaml'):
        try:
            t = props.template(name, 'github')
        except (FileNotFoundError, KeyError):
            continue
        if 'finish)' in t.get('script', {}).get('source', ''):
            return t
    raise KeyError('no github template with a finish action')


# github.sh's calls to GitHub stood in for: CI's statuses are a JSON file
# each post is added to (newest id last), and every post is logged.
FAKE_GITHUB = r'''
installation_token() { printf fixture; }
ci_login() { printf ci-bot; }
ci_statuses() { cat "$FAKE_ST"; }
set_status() {
  jq -c --arg s "$3" --arg c "$4" --arg d "$5" --arg u "${TARGET_URL:-}" \
    '. + [{id: (length + 1000), context: $c, state: $s, description: $d, target_url: $u}]' "$FAKE_ST" >"$FAKE_ST.n"
  mv "$FAKE_ST.n" "$FAKE_ST"
  printf '%s\t%s\t%s\n' "$4" "$3" "$5" >>"$FAKE_POSTS"
}
fast_status() { :; }
'''


def run_finish(tmp, run, statuses, failures, extra, **env_extra):
    """repo-ci's finish, in the temp folder TMP, for a run whose phase is
    RUN, with STATUSES (this run's) on the commit and Argo's FAILURES list.
    EXTRA is shell text added to the end of each script it names (the
    fakes); ENV_EXTRA is added to the step's env. Returns the result."""
    t = finish_template()
    scripts = props.docs(props.engine('scripts.yaml'))[0]['data']
    (tmp / 'ci-scripts').mkdir()
    for k, v in scripts.items():
        (tmp / 'ci-scripts' / k).write_text(v + extra.get(k, ''))
    src = t['script']['source']
    src = re.sub(r'^(\s*)(timeout \d+ )?apk add [^\n]*$', r'\1:', src, flags=re.M)
    src = src.replace('/tmp/', shlex.quote(str(tmp)) + '/')
    src = src.replace('/ci-scripts/', shlex.quote(str(tmp / 'ci-scripts')) + '/')
    # Kustomize vars the Overlay fills.
    src = re.sub(r'\$\(([A-Z_]+)\)', 'acme', src)
    target = R.URL + '?uid=' + R.UID
    st_file = tmp / 'statuses.json'
    st_file.write_text(json.dumps([dict(s, target_url=target, id=i) for i, s in enumerate(statuses, 1)]))
    env = {e['name']: '' for e in t['script'].get('env', [])}
    env.update(PATH=os.environ['PATH'], HOME=str(tmp), REPO=R.REPO, SHA=R.SHA, REF='pull/100',
               ACTION='finish', RUN=run, FAILURES=json.dumps(failures), TARGET_URL=target,
               CHECKS='[]', LABELS='{}', ANNOTATIONS='{}', FAKE_ST=str(st_file))
    env.update(env_extra)
    return props.sh(src, env=env)


def finish(run, statuses, failures):
    """repo-ci's finish (run_finish) with FAKE_GITHUB. Returns the posts,
    [(context, state, description)], in order."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        r = run_finish(tmp, run, statuses, failures, {'github.sh': FAKE_GITHUB}, FAKE_POSTS=str(tmp / 'posts'))
        posts = (tmp / 'posts').read_text().splitlines() if (tmp / 'posts').exists() else []
        return [tuple(p.split('\t', 2)) for p in posts], r


checks = st.lists(st.sampled_from(['lint', 'unit', 'build', 'helm', 'e2e', 'docs', 'vm-lane']),
                  unique=True, max_size=4)
step_names = st.sampled_from(['clone', 'checks', 'pick', 'vm-run', 'report', 'build-image'])
stamps = st.one_of(st.just(''), st.integers(0, 59).map(lambda m: f'2026-10-14T12:{m:02d}:00Z'))
messages = st.sampled_from(['pod deleted', 'OOMKilled (exit code 137)', 'Error (exit code 1)',
                            'failed to pull image', 'context deadline exceeded'])
stops = st.sampled_from(["Stopped with strategy 'Stop'", "Stopped with strategy 'Terminate'",
                         'Error (exit code 143)'])


@st.composite
def failed_steps(draw):
    """workflow.failures for a run that broke: real steps that failed, a
    group step whose child failed, and maybe a step stopped on purpose."""
    out = [{'displayName': draw(step_names), 'templateName': 't', 'phase': 'Failed',
            'message': draw(messages), 'finishedAt': draw(stamps)} for _ in range(draw(st.integers(0, 3)))]
    if draw(st.booleans()):
        out.append({'displayName': 'main', 'templateName': 'main', 'phase': 'Failed',
                    'message': 'child "x" failed', 'finishedAt': '2026-10-14T11:00:00Z'})
    if draw(st.integers(0, 3)) == 0:
        out.insert(draw(st.integers(0, len(out))), {'displayName': draw(step_names), 'phase': 'Failed',
                                                    'message': draw(stops), 'finishedAt': draw(stamps)})
    return out


class FinishProperties(unittest.TestCase):
    """The finish step of a run that did not succeed."""

    @settings(max_examples=15)
    @given(st.sampled_from(['Failed', 'Error']), checks,
           st.lists(st.sampled_from(['success', 'pending', 'error']), min_size=4, max_size=4),
           failed_steps())
    def test_a_run_that_broke_with_no_check_failed_says_why_as_an_error(self, run, names, states, failures):
        # #133 (cfc58f3e): a run that broke before its checks could give a
        # result (the clone, a pod, the cluster) was summed as a "failure"
        # saying only "CI itself failed: see the run", the same red as a
        # failed check: nothing told an agent without an Argo login why,
        # and nothing could tell it apart to re-run it. When no check
        # failed, argo-ci/all is an "error" that names the first real step
        # that failed ("CI broke at <step>: <message>", what ci-rerun
        # retries once), or says the run was stopped on purpose; no check
        # of the run is left pending.
        statuses = [{'context': 'argo-ci/' + n, 'state': s, 'description': 'x'} for n, s in zip(names, states)]
        posts, r = finish(run, statuses, failures)
        alls = [p for p in posts if p[0] == 'argo-ci/all']
        self.assertTrue(alls, r.stderr)
        _, state, desc = alls[-1]
        self.assertEqual(state, 'error', (desc, failures))
        if any(re.search('Stopped with strategy|exit code 143', f['message']) for f in failures):
            self.assertTrue(desc.startswith('Stopped before it finished'), desc)
        else:
            real = [f for f in failures if 'child' not in f['message']]
            if real:
                first = sorted(real, key=lambda f: f['finishedAt'] or '~')[0]
                self.assertTrue(desc.startswith(f"CI broke at {first['displayName']}: {first['message']}"),
                                (desc, failures))
            else:
                self.assertTrue(desc.startswith('CI broke'), desc)
        closed = {p[0] for p in posts}
        for s in statuses:
            if s['state'] == 'pending':
                self.assertIn(s['context'], closed, posts)

# Every call the finish step makes to GitHub stood in for: each one takes the
# next answer in $FAKE_ANSWERS (the last again once they run out), notes it as
# gh_api and the token mint do (github.sh's dep_seen), and logs it.
FAKE_GITHUB_DEPS = r'''
_fk_next() {
  _fk_n=$(($(cat "$FAKE_N" 2>/dev/null || echo 0) + 1)); echo "$_fk_n" >"$FAKE_N"
  sed -n "${_fk_n}p" "$FAKE_ANSWERS" | grep . || tail -n 1 "$FAKE_ANSWERS"
}
# _fk_note DEPENDENCY ANSWER: logs the call and notes it as github.sh does.
_fk_note() {
  printf '%s %s\n' "$1" "$2" >>"$FAKE_LOG"
  ! command -v dep_seen >/dev/null 2>&1 || dep_seen "$1" "$2"
}
_fk_call() {
  _fk_r=$(_fk_next)
  _fk_note github-api "$_fk_r"
  [ "$_fk_r" = ok ]
}
installation_token() {
  _fk_note github-token-mint "$FAKE_MINT"
  [ "$FAKE_MINT" = ok ] && printf fixture
}
ci_login() { printf ci-bot; }
ci_statuses() { _fk_call && cat "$FAKE_ST"; }
set_status() {
  _fk_call || return 1
  jq -c --arg s "$3" --arg c "$4" --arg d "$5" --arg u "${TARGET_URL:-}" \
    '. + [{id: (length + 1000), context: $c, state: $s, description: $d, target_url: $u}]' "$FAKE_ST" >"$FAKE_ST.n"
  mv "$FAKE_ST.n" "$FAKE_ST"
}
gh_api() { _fk_call && printf '{}'; }
gh_pages() { _fk_call && printf '[]'; }
fast_status() { :; }
'''

# record.sh's calls: no Run Record events here, and `Argo CI`'s check run,
# which the exit trap posts, is one more GitHub call, answered $FAKE_CHECK_RUN.
FAKE_RECORD_DEPS = r'''
record_event() { return 0; }
post_check_run() { _fk_note github-api "$FAKE_CHECK_RUN"; }
'''


def stuck_first_failure(log):
    """dep-reason.sh's rule for a run's notes: a dependency reads as its
    first failure, else ok."""
    out = {}
    for dep, why in log:
        if out.get(dep, 'ok') == 'ok':
            out[dep] = why
    return out


def finish_deps(run, statuses, failures, mint, answers, ref, record_send, check_run):
    """repo-ci's finish (run_finish) with every GitHub call answered from
    ANSWERS, the token mint by MINT and the check run by CHECK_RUN. Returns
    (its deps output or None, the calls it made as [(dependency, answer)],
    the step's result)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'answers').write_text(''.join(a + '\n' for a in answers))
        r = run_finish(tmp, run, statuses, failures, {'github.sh': FAKE_GITHUB_DEPS, 'record.sh': FAKE_RECORD_DEPS},
                       REF=ref, RECORD_SEND=record_send, RECORD_URL='http://record.invalid',
                       RUN_CREATED='1790000000', FAKE_ANSWERS=str(tmp / 'answers'), FAKE_N=str(tmp / 'n'),
                       FAKE_LOG=str(tmp / 'log'), FAKE_MINT=mint, FAKE_CHECK_RUN=check_run,
                       DEP_NOTES=str(tmp / 'notes'))
        log = [tuple(line.split(' ', 1)) for line in (tmp / 'log').read_text().splitlines()] \
            if (tmp / 'log').exists() else []
        deps = json.loads((tmp / 'deps').read_text()) if (tmp / 'deps').exists() else None
        return deps, log, r

REASONS = ['timeout', 'dns', 'tls', 'unauthorized_401', 'forbidden_403', 'not_found_404',
           'admission_denied', 'server_5xx', 'other']

an_answer = st.one_of(st.just('ok'), st.just('ok'), st.just('ok'), st.sampled_from(REASONS))


# --- GitHub calls and the status step can't hang ----------------------------

LOGGING_CURL = G.FAKE_CURL.replace('#!/bin/sh\n', '#!/bin/sh\nprintf \'%s\\n\' "$@" --END-- >>"$STATE/args"\n', 1)


def gh_api_args(answers, method, path, body):
    """The arguments of each curl gh_api ran, against ANSWERS."""
    scripts = props.docs(props.engine('scripts.yaml'))[0]['data']
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'curl').write_text(LOGGING_CURL)
        (tmp / 'curl').chmod(0o755)
        for i, (code, headers, text) in enumerate(answers, 1):
            (tmp / f'c{i}').write_text(str(code))
            (tmp / f'h{i}').write_text(''.join(f'{k}: {v}\r\n' for k, v in headers.items()))
            (tmp / f'b{i}').write_text(text)
        (tmp / 'last').write_text(str(len(answers)))
        script = (scripts.get('dep-reason.sh', '') + '\nDEP_NOTES=$STATE/notes\n' + scripts['github.sh']
                  + '\nsleep() { :; }\nTOKEN=t\nAPI=https://api.github.test\ngh_api "$@"\n')
        props.sh(script, method, path, *([body] if body else []),
                 env={'PATH': f'{tmp}:/usr/bin:/bin', 'STATE': str(tmp), 'HOME': str(tmp)})
        text = (tmp / 'args').read_text() if (tmp / 'args').exists() else ''
        return [c.strip('\n').split('\n') for c in text.split('--END--\n') if c.strip('\n')]


class HangProperties(unittest.TestCase):

    @settings(max_examples=20)
    @given(st.lists(G.any_answer, min_size=1, max_size=3), st.sampled_from(['GET', 'POST', 'PATCH', 'DELETE']),
           st.sampled_from(['/repos/o/r/statuses/abc', '/repos/o/r/pulls?state=open', '/app']),
           st.sampled_from(['', '{"state":"pending"}']))
    def test_every_github_call_gives_up_within_a_minute_and_the_status_step_has_a_deadline(
            self, answers, method, path, body):
        # #149 (8efa9f8b): curl had no time limit, and on-exit runs past
        # the run's own deadline, so a stalled connection to GitHub held a
        # re-run's status step, and its repo-ci slot, for almost six hours.
        # Every curl gh_api runs has a connect limit and a total limit of
        # at most a minute, and the step that posts a run's statuses has a
        # deadline of its own.
        calls = gh_api_args(answers, method, path, body)
        self.assertTrue(calls)
        for args in calls:
            for flag in ('--connect-timeout', '--max-time'):
                self.assertIn(flag, args, args)
            limit = args[args.index('--max-time') + 1]
            self.assertTrue(limit.isdigit() and 0 < int(limit) <= 60, args)
        deadline = finish_template().get('activeDeadlineSeconds')
        self.assertIsNotNone(deadline, 'the status step has no deadline')
        self.assertLessEqual(int(deadline), 600)

CURL = re.compile(r'(?:^|[\s;|&(])curl\s')

APK = re.compile(r'(?:^|[\s;|&({])(timeout \d+ )?apk add\b')


def helper_commands():
    """Every curl and apk add line (continuations joined) in ci-rerun's and
    ci-janitor's scripts, as (file, line)."""
    out = []
    for name in ('rerun.yaml', 'janitor/janitor.sh'):
        text = re.sub(r'\\\n\s*', ' ', props.engine(name).read_text())
        for line in text.splitlines():
            code = line.split(' #', 1)[0] if not line.lstrip().startswith('#') else ''
            if CURL.search(code) or APK.search(code):
                out.append((name, code.strip()))
    return out

MAX_TIME = re.compile(r'--max-time "?(\d+|\$\{\w+:-(\d+)\}|\$1)"?(?=\s|$)')


def curl_args(text):
    """A curl's own arguments, from TEXT (what follows `curl `): up to the
    next curl, or the end of its command: `;`, `|` or `&` outside quotes and
    parentheses, or the `)` that closes one it sits in (`x=$(curl ...)`).
    Quotes and any `(...)` inside its own arguments (a header built with
    `$(...)`, `$((...))`) are part of them, so a later command's limit can't
    stand in for this one's, nor one's own be cut off."""
    text = CURL.split(text, maxsplit=1)[0]
    depth, quote = 0, ''
    for i, ch in enumerate(text):
        if quote == "'":
            quote = '' if ch == "'" else quote
        elif ch in '"\'':
            quote = '' if quote == ch else (quote or ch)
        elif ch == '(' and not quote:
            depth += 1
        elif ch == ')' and not quote:
            if not depth:
                return text[:i]
            depth -= 1
        elif ch in ';|&' and not quote and not depth:
            return text[:i]
    return text


def call_arg(arg):
    """A shell function's first argument as written at a call site, with
    the `)` of a `$(fn N)` around it and any quotes taken off."""
    return arg.strip(')"\'')


def max_time_bounds(name, cmd, limit):
    """The seconds a matched --max-time can be: a literal, a ${VAR:-N}
    default, or for "$1" the first argument at every call of the shell
    function the curl sits in (each must be a literal)."""
    if limit.group(2):
        return [int(limit.group(2))]
    if limit.group(1).isdigit():
        return [int(limit.group(1))]
    lines = re.sub(r'\\\n\s*', ' ', props.engine(name).read_text()).splitlines()
    at = next(i for i, ln in enumerate(lines) if ln.split(' #', 1)[0].strip() == cmd)
    fn = next(re.match(r"\s*(\w+)\(\)", ln).group(1) for ln in reversed(lines[:at])
              if re.match(r"\s*\w+\(\) *\{", ln))
    calls = [re.search(rf'(?:^|[\s$(]){fn}\s+(\S+)', ln) for ln in lines
             if not ln.lstrip().startswith('#') and not re.match(rf"\s*{fn}\(\)", ln)]
    args = [call_arg(c.group(1)) for c in calls if c]
    assert args and all(a.isdigit() for a in args), f'{name}: {fn} called with {args}'
    return [int(a) for a in args]




class StatusReportingDependencyProperties(unittest.TestCase):
    """The deps output of a run's exit handler (the github template's
    finish): status reporting's health, which ci-watch publishes as
    argo_ci_dependency_up{component="status-reporting"}."""

    @settings(max_examples=20)
    # Every post landed; only the exit trap's check run was refused.
    @example(run='Succeeded', names=['lint'], states=['success'] * 4, failures=[], mint='ok', answers=['ok'],
             ref='pull/100', record_send='1', check_run='forbidden_403')
    @given(run=st.sampled_from(['Succeeded', 'Failed', 'Error']), names=checks,
           states=st.lists(st.sampled_from(['success', 'pending', 'failure']), min_size=4, max_size=4),
           failures=st.one_of(st.just([]), failed_steps()), mint=an_answer,
           answers=st.lists(an_answer, min_size=1, max_size=6), ref=st.sampled_from(['pull/100', 'heads/main']),
           record_send=st.sampled_from(['1', '']), check_run=an_answer)
    def test_the_exit_handler_says_what_github_and_the_token_mint_answered_however_it_ends(
            self, run, names, states, failures, mint, answers, ref, record_send, check_run):
        # #768 (ce5296e5): the Run's exit handler, which posts every
        # Status, left nothing that said GitHub or the token mint refused
        # it (an expired CI App key, a 403 for a permission the App lacks,
        # a 5xx), so statuses that never landed read the same as a quiet
        # CI. Now its deps output names each dependency it called, with
        # the first failure sticking, however the step ends: after its
        # last post, on a refused token or an unreadable Statuses read
        # (the step fails), and on a pull request with the Run Record on,
        # after the exit trap's `Argo CI` check run, whose answer counts.
        statuses = [{'context': 'argo-ci/' + n, 'state': s, 'description': 'x'} for n, s in zip(names, states)]
        deps, log, r = finish_deps(run, statuses, failures, mint, answers, ref, record_send, check_run)
        self.assertTrue(log, f'the finish step made no call:\n{r.stderr[-2000:]}')
        self.assertIsNotNone(deps, f'the exit handler wrote no deps; it called {log}\n{r.stderr[-2000:]}')
        self.assertEqual(deps, stuck_first_failure(log), f'calls {log} (exit {r.returncode})')



class CurlScanExamples(unittest.TestCase):
    """The scan the time-box rule below reads helpers with."""

    def max_time_match(self, line):
        return MAX_TIME.search(curl_args(line[CURL.search(line).end():]))

    def test_a_command_substitution_in_its_own_arguments_is_read_through(self):
        self.assertTrue(self.max_time_match('curl -sf -H "Authorization: Bearer $(cat /t)" --max-time 10 https://a'))

    def test_a_later_calls_limit_never_counts(self):
        self.assertFalse(self.max_time_match('x=$(curl -sf https://a); curl --max-time 5 https://b'))
        self.assertFalse(self.max_time_match('curl -sf https://a | curl --max-time 5 https://b'))
        self.assertFalse(self.max_time_match('curl -sf https://a; y=1 --max-time 5'))

    def test_and_and_a_background_amp_end_its_arguments(self):
        self.assertFalse(self.max_time_match('curl -sf https://a && echo --max-time 5'))
        self.assertFalse(self.max_time_match('curl -sf https://a & sleep --max-time 5'))

    def test_quotes_and_arithmetic_in_its_own_arguments_are_read_through(self):
        for line in ('curl -d "a)" --max-time 10 https://a', "curl -d 'a;b' --max-time 10 https://a",
                     'curl -d "x|y" --max-time 10 https://a', 'curl -H "N: $((1+2))" --max-time 10 https://a',
                     'curl -H "$( (cat /t) )" --max-time 10 https://a', 'curl -H "X: ${A:-(b)}" --max-time 10 https://a'):
            self.assertTrue(self.max_time_match(line), line)

    def test_a_quoted_open_paren_never_hides_the_end_of_its_command(self):
        self.assertFalse(self.max_time_match("curl -d '$(' https://a; y --max-time 5"))

    def test_its_own_limit_inside_a_substitution_counts(self):
        self.assertTrue(self.max_time_match('x=$(curl -sf --max-time 9 https://a)'))

    def test_a_call_sites_argument_loses_its_paren_and_quotes(self):
        self.assertEqual([call_arg(a) for a in ('30)', '"30"', '"30")', '30)"', "'30')", '30')], ['30'] * 6)



class HelperTimeBoxProperties(unittest.TestCase):
    # #493: ci-rerun failed 3 times in 40 minutes, each try running to its
    # 240 s deadline with no output: apk add (no timeout of its own) or the
    # first Kubernetes call hung on a connection that never answered. Every
    # curl ci-rerun and ci-janitor make gives up within a minute, and every
    # apk add runs under `timeout`.
    def test_every_helper_curl_and_apk_add_is_time_boxed(self):
        cmds = helper_commands()
        self.assertTrue(any('curl' in c for _, c in cmds))
        for name, cmd in cmds:
            calls = re.sub(r'apk add[^;|&}]*|command -v curl', '', cmd)
            for m in CURL.finditer(calls):
                rest = curl_args(calls[m.end():])
                limit = MAX_TIME.search(rest)
                self.assertTrue(limit, f'{name}: curl with no time limit: {cmd}')
                for secs in max_time_bounds(name, cmd, limit):
                    self.assertLessEqual(secs, 60, f'{name}: {cmd}')
            for m in APK.finditer(cmd):
                self.assertTrue(m.group(1), f'{name}: apk add with no timeout: {cmd}')

if __name__ == '__main__':
    unittest.main()
