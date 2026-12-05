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

from hypothesis import given, settings, strategies as st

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


def finish(run, statuses, failures):
    """repo-ci's finish for a run whose phase is RUN, with STATUSES (this
    run's) on the commit and Argo's FAILURES list. Returns the posts,
    [(context, state, description)], in order."""
    t = finish_template()
    scripts = props.docs(props.engine('scripts.yaml'))[0]['data']
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'ci-scripts').mkdir()
        for k, v in scripts.items():
            (tmp / 'ci-scripts' / k).write_text(v + (FAKE_GITHUB if k == 'github.sh' else ''))
        src = t['script']['source']
        src = re.sub(r'^(\s*)(timeout \d+ )?apk add [^\n]*$', r'\1:', src, flags=re.M)
        src = src.replace('/tmp/', shlex.quote(str(tmp)) + '/')
        src = src.replace('/ci-scripts/', shlex.quote(str(tmp / 'ci-scripts')) + '/')
        # Kustomize vars the Overlay fills.
        src = re.sub(r'\$\(([A-Z_]+)\)', 'platform', src)
        target = R.URL + '?uid=' + R.UID
        st_file = tmp / 'statuses.json'
        st_file.write_text(json.dumps([dict(s, target_url=target, id=i) for i, s in enumerate(statuses, 1)]))
        env = {e['name']: '' for e in t['script'].get('env', [])}
        env.update(PATH=os.environ['PATH'], HOME=str(tmp), REPO=R.REPO, SHA=R.SHA, REF='pull/100',
                   ACTION='finish', RUN=run, FAILURES=json.dumps(failures), TARGET_URL=target,
                   CHECKS='[]', LABELS='{}', ANNOTATIONS='{}', FAKE_ST=str(st_file),
                   FAKE_POSTS=str(tmp / 'posts'))
        r = props.sh(src, env=env)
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


if __name__ == '__main__':
    unittest.main()
