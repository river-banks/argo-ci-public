"""Properties of github-poller's find step, run for real (poller_world): what
it starts, what it holds, and what it posts, over worlds hypothesis draws.

Each property names the bug it would have caught (tests/bugs.tsv); the ledger runs
it on the code from just before that bug's fix and expects it to fail."""
import json
import os
import shutil
import threading
import time
import unittest

from hypothesis import HealthCheck, example, given, settings, strategies as st

import poller_world as W

REPO = 'acme/app'
BOT = W.fakes.APP_SLUG + '[bot]'
PULLHOST1_LOGIN = 'argo-ci-pull-host-1[bot]'
SLOW = settings(max_examples=8, deadline=None, report_multiple_bugs=False,
                suppress_health_check=[HealthCheck.too_slow])


def tearDownModule():
    W.down()


def heads():
    return {'pull/7': W.sha(REPO, 'pr'), 'main': W.sha(REPO, 'main')}


MOSTLY_TRUE = st.sampled_from([True, True, True, False])


# What a head's statuses show when the poll reads them: nothing yet, a read
# that fails, or CI's own final argo-ci/all.
STATES = st.sampled_from(['fresh', 'unreadable', 'final'])


class StartBoundProperties(unittest.TestCase):
    """ci-limits run-starts-per-hour bounds the runs one repo starts in an
    hour; over it a head waits for a later poll (#1069)."""

    @SLOW
    @given(cap=st.integers(1, 3), extra=st.integers(-1, 2), priority=st.booleans(),
           pr_state=STATES, main_state=STATES)
    @example(cap=2, extra=0, priority=True, pr_state='fresh', main_state='fresh')
    def test_ci_priority_always_starts_and_a_held_head_shows_queued_once_on_a_good_read(
            self, cap, extra, priority, pr_state, main_state):
        # #1116 (f76a6bc0): over the bound a head was held with nothing
        # posted, the ci-priority PR among them: on 29 Nov 2026 27 heads of
        # one repo waited 90 minutes with no status, the self-heal PR that
        # fixed CI one of them. Now a ci-priority PR starts over the bound,
        # and a held head gets one linkless "Queued", but only on a statuses
        # read that worked and with no argo-ci/all yet (a "Queued" over a
        # final would run a finished commit again).
        W.world([REPO])
        made = max(0, cap + extra)
        W.start_bound(cap, REPO, made=[f'old-{i}' for i in range(made)])
        if priority:
            W.gh.repos[REPO].pulls[0]['labels'] = ['ci-priority']
        state = {'pull/7': pr_state, 'main': main_state}
        for ref, x in heads().items():
            if state[ref] == 'unreadable':
                W.gh.fail_code[f'/repos/{REPO}/commits/{x}/statuses'] = (502, 'Server Error')
            elif state[ref] == 'final':
                W.gh.status(REPO, x, 'argo-ci/all', 'failure', 'Failed', BOT, 'https://argo.example/workflows/x')
        started, log = W.poll()
        mine = {s['sha'] for s in started if s['repo'] == REPO}
        room = max(0, cap - made)
        if priority and pr_state == 'fresh':
            self.assertIn(heads()['pull/7'], mine, log)
        plain = mine - ({heads()['pull/7']} if priority else set())
        self.assertLessEqual(len(plain), room, log)
        for ref, x in heads().items():
            if x in mine:
                continue
            got = [(s, d, u) for h, s, d, u in W.posted(REPO) if h == x]
            want = [('pending', 'Queued', '')] if state[ref] == 'fresh' else []
            self.assertEqual(got, want, f'{ref} ({state[ref]}) held:\n{log}')
        # Once: the next poll posts no second linkless "Queued" on a head
        # it held (one it can start now gets its run link, as any start).
        held = set(heads().values()) - mine
        W.gh.posted.clear()
        _, log = W.poll()
        self.assertEqual([h for h, s_, d, u in W.posted(REPO) if h in held and (d, u) == ('Queued', '')], [], log)


class DirectRouteGraceProperties(unittest.TestCase):
    """With pull-host-1's direct route on (direct-route-login), the cluster leaves a
    new head to pull-host-1 for direct-route-grace-seconds from its first sighting
    (ci-first-seen), then claims it and runs it itself."""

    @SLOW
    @given(grace=st.integers(30, 900), waited=st.integers(0, 1200))
    @example(grace=60, waited=200)
    def test_an_unclaimed_head_is_claimed_and_made_by_find_once_the_overlays_grace_is_out(self, grace, waited):
        # #1267 (a62ce5c2): a head pull-host-1 left waited 8 to 12 minutes for any
        # run: a fixed 300 s grace whatever the Overlay said (often two
        # polls), then a run made only by the start step after the whole
        # find step ended. Now the deadline is the Overlay's grace, and find
        # makes the run itself.
        # Clear of the clock moving between the sighting and the check: the
        # rest of the first poll and the start of the second (a few seconds
        # here; more on a busy host).
        if abs(waited - grace) < 45:
            waited = grace + 45 if waited >= grace or grace < 45 else grace - 45
        W.world([REPO])
        W.PULLHOST1.update(login=PULLHOST1_LOGIN, grace=str(grace))
        W.kube.configmaps[(W.NS, 'ci-first-seen')] = {}
        started, log = W.poll()
        self.assertEqual(started, [], f'started before any grace:\n{log}')
        cm = W.kube.configmaps[(W.NS, 'ci-first-seen')]
        self.assertEqual(set(cm), set(heads().values()), log)
        for k in cm:
            cm[k] = str(int(cm[k]) - waited)
        started, log = W.poll()
        got = {s['sha']: s for s in started if s['repo'] == REPO}
        if waited < grace:
            self.assertEqual(got, {}, f'claimed {waited} s into a {grace} s grace:\n{log}')
            return
        self.assertEqual(set(got), set(heads().values()), f'not claimed {waited} s into a {grace} s grace:\n{log}')
        for x, item in got.items():
            self.assertEqual(item.get('made'), '1', f'find left {x[:12]} to the start step:\n{log}')
            self.assertIn((W.NS, item['name']), W.kube.workflows, log)
            self.assertTrue(any(d.startswith('cluster: claimed ') for h, _, d, _ in W.posted(REPO) if h == x), log)


class StartedOnceProperties(unittest.TestCase):

    @settings(SLOW, max_examples=4)
    @given(phases=st.lists(st.sampled_from(['Pending', 'Running', 'Succeeded', None]), min_size=6, max_size=6))
    @example(phases=['Pending', 'Running', 'Succeeded', None, 'Running', 'Pending'])
    def test_a_poll_offers_exactly_the_heads_with_no_run(self, phases):
        # #125 (1f108c20): on 14 Oct 2026 every poll offered every queued
        # commit again, 14 start pods at once that failed with AlreadyExists
        # and filled the pod quota, so the runs themselves could not go on.
        W.world()
        all_ = [(r, W.sha(r, kind)) for r in W.REPOS for kind in ('pr', 'main')]
        free = set()
        for (repo, commit), phase in zip(all_, phases):
            if phase:
                W.add_run(repo, commit, W.run_name(repo, commit), phase)
                if phase == 'Succeeded':
                    W.gh.status(repo, commit, 'argo-ci/all', 'success', 'Passed', BOT)
            else:
                free.add(commit)
        started, log = W.poll()
        self.assertEqual({s['sha'] for s in started}, free, log)


class SlowGitHubProperties(unittest.TestCase):
    """The find step prints what to start as it ends, so a poll killed at its
    deadline starts nothing at all, however much it has read."""

    @settings(SLOW, max_examples=1)  # and the example: about 10 s each
    @given(repos=st.integers(8, 12), seconds=st.integers(3, 8))
    @example(repos=12, seconds=6)
    def test_a_poll_ends_and_starts_something_before_its_deadline_however_slow_github_is(self, repos, seconds):
        # #442 (8e45320b): on 29 Oct 2026 every poll ran into its deadline
        # before it printed its list, so no run started.
        W.world([f'acme/r{i}' for i in range(repos)])
        # The time the poll would have taken: each request ends SECONDS after
        # the last answer before it, so requests side by side cost it once.
        began, took, lock = int(time.time()), [0], threading.Lock()
        clock, date = W.P.box.root / 'clock', W.P.box.bin / 'date'

        def answer(method, path):
            sent = took[0]
            time.sleep(0.05)
            with lock:
                took[0] = max(took[0], sent + seconds)
                new = clock.with_name('clock.new')
                new.write_text(f'{began + took[0]}\n')
                os.replace(new, clock)

        clock.write_text(f'{began}\n')
        date.write_text(f'#!/bin/sh\n[ "$*" = +%s ] && exec cat {clock}\nexec {shutil.which("date")} "$@"\n')
        date.chmod(0o755)
        self.addCleanup(date.unlink, missing_ok=True)
        W.gh.on_request = answer
        started, log = W.poll()
        self.assertLess(took[0], W.find_template()[1]['activeDeadlineSeconds'],
                        f'{repos} repos, {seconds} s a request: killed before it printed its list')
        self.assertTrue(started, log)


class KeptSubsetRunProperties(unittest.TestCase):
    """A head whose Checks pull-host-1 split with the cluster keeps the
    cluster's run of its share: the page its Check Statuses link to."""

    @SLOW
    @given(pull_only=st.booleans(), claim=st.sampled_from(['fresh', 'stale', 'stalled', 'subset']), late=st.integers(1, 60))
    @example(pull_only=True, claim='stale', late=1)
    @example(pull_only=True, claim='stalled', late=5)
    @example(pull_only=True, claim='subset', late=1)
    @example(pull_only=False, claim='stale', late=1)
    def test_the_kept_run_goes_only_when_another_run_will_take_its_place(self, pull_only, claim, late):
        # #9 (88ee46d8): on a repo only the pull host runs (pull-only) the
        # kept run was deleted on a stale or stalled claim too, though no
        # takeover run may start there, so its logs were lost for nothing.
        W.world([REPO])
        W.PULLHOST1.update(login=PULLHOST1_LOGIN, pull_only=REPO if pull_only else '')
        head = heads()['pull/7']
        name = W.run_name(REPO, head)

        def post(login, minutes, context, state, desc):
            W.gh.status(REPO, head, context, state, desc, login)
            newest = max(W.gh.repos[REPO].statuses[head], key=lambda x: x['id'])
            newest['created_at'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 60 * minutes))

        ago = {'fresh': 5, 'subset': 5, 'stale': 31 + late, 'stalled': 91 + late}[claim]
        post(PULLHOST1_LOGIN, ago, 'argo-ci/all', 'pending', 'pull-host-1: claimed 08:00:00Z')
        post(PULLHOST1_LOGIN, ago, 'argo-ci/vault', 'pending', 'pull-host-1: needs the cluster')
        post(BOT, ago, 'argo-ci/vault', 'success', 'Passed')
        if claim == 'stalled':
            post(PULLHOST1_LOGIN, ago, 'argo-ci/all', 'pending', 'pull-host-1: claimed 08:01:00Z')
            post(PULLHOST1_LOGIN, 1, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:34:00Z')
        elif claim == 'subset':
            post(PULLHOST1_LOGIN, 1, 'argo-ci/all', 'pending', 'pull-host-1: claimed 09:50:00Z, rerun 42')
            post(PULLHOST1_LOGIN, 1, 'argo-ci/vault', 'pending', 'pull-host-1: needs the cluster')
        W.add_run(REPO, head, name, 'Succeeded', **{'argo-ci/subset': '1'})
        _, log = W.poll()
        replaced = claim == 'subset' or claim != 'fresh' and not pull_only
        self.assertEqual((W.NS, name) in W.kube.deleted, replaced, log)


class TakenOverRerunProperties(unittest.TestCase):
    """ci-rerun's re-runs on its own, on a repo with the direct route on."""

    STOPS = {
        'made way': ('Stopped before it finished (newer commit, or cleared as hung)', {'argo-ci/preempted': '1'}),
        'broke': ('CI broke at clone: pod deleted', {}),
        'hung': ('Did not finish. Stopped: hung: its VM check made no progress for 20 minutes',
                 {'argo-ci/vm-stalled': '1', 'argo-ci/janitor-stopped': '1'})}

    @SLOW
    @given(stop=st.sampled_from(sorted(STOPS)), taken=MOSTLY_TRUE, pull_only=st.booleans(), on_vm=st.booleans())
    @example(stop='made way', taken=True, pull_only=False, on_vm=True)
    @example(stop='broke', taken=True, pull_only=False, on_vm=True)
    @example(stop='hung', taken=True, pull_only=False, on_vm=True)
    @example(stop='made way', taken=False, pull_only=False, on_vm=True)
    @example(stop='made way', taken=True, pull_only=True, on_vm=True)
    def test_a_stopped_or_broken_run_is_rerun_once_by_whoever_owns_the_commit(self, stop, taken, pull_only, on_vm):
        # #46: every re-run on its own was left to the pull host on a repo of
        # the direct route, though the cluster's takeover fences the pull host
        # off: on 24 Dec 2026 a taken-over head whose run was stopped for an
        # Urgent run stayed red until someone commented /argo-ci rerun.
        W.world([REPO])
        W.PULLHOST1.update(login=PULLHOST1_LOGIN, repos=REPO, pull_only=REPO if pull_only else '')
        W.gh.repos[REPO].pulls[0]['updated_at'] = '2026-01-01T00:00:00Z'
        head = heads()['pull/7']
        name = W.run_name(REPO, head)
        why, marks = self.STOPS[stop]
        W.gh.status(REPO, head, 'argo-ci/all', 'pending', 'pull-host-1: claimed 13:40:00Z', PULLHOST1_LOGIN)
        if taken:
            W.gh.status(REPO, head, 'argo-ci/all', 'pending', 'cluster: took over from pull-host-1 14:17:10Z', BOT)
        W.gh.status(REPO, head, 'argo-ci/all', 'error', why, BOT if taken else PULLHOST1_LOGIN)
        W.add_run(REPO, head, name, 'Failed', {} if on_vm else marks)
        W.add_run(REPO, head, name + '-vm', 'Failed', marks if on_vm else {})
        log = W.rerun() + W.rerun()   # the second sweep finds it going
        again = [name] if taken and not pull_only else []
        self.assertEqual([w['metadata']['name'] for _, w in W.kube.created], again, log)
        self.assertEqual(len(W.posted(REPO)), len(again), log)


OLD = W.sha(REPO, 'an older head')   # not a head now: only the closing touches it
PARENT = W.run_name(REPO, OLD)
VM = PARENT + '-vm'
WHY = 'Stopped before it finished (stopped for an Urgent run)'
MARK = {'argo-ci/preempted': '1792083600', 'argo-ci/close-statuses': '1792083991'}
# Who a Status links to: the parent, the vm run, or a newer run of the vm
# run's name (a re-run made since).
LINKS = {'parent': W.link(PARENT, 'uid-' + PARENT), 'vm': W.link(VM, 'uid-' + VM),
         'lost': W.link(VM, 'lost-vm-uid'), 'newer': W.link(VM, 'a-newer-run')}


def drawn_checks(first):
    """Each Check's link and state, drawn so most worlds have something to
    close (a pending Status linked to FIRST, the run that acts; hypothesis
    starts from the first choices) beside others that must be left."""
    links = [first, first] + [k for k in ('vm', 'lost', 'parent', 'newer') if k != first]
    return st.lists(st.tuples(st.sampled_from(links), st.sampled_from(['pending', 'pending', 'success', 'failure'])),
                    min_size=1, max_size=5)


MOSTLY = MOSTLY_TRUE
ALL = st.sampled_from([('pending', 'Checks done; the rest is left to the vm run'),
                       ('pending', 'Re-run asked in comment 123'), ('success', 'Passed')])


def statuses_on_old(checks, all_):
    """CI's Statuses on OLD: one per Check (argo-ci/c<i>, linked as drawn),
    then argo-ci/all on the parent. Returns {context: (state, link key)}."""
    got = {}
    for i, (to, state) in enumerate(checks):
        W.gh.status(REPO, OLD, f'argo-ci/c{i}', state, 'Running' if state == 'pending' else 'Done', BOT, LINKS[to])
        got[f'argo-ci/c{i}'] = (state, to)
    W.gh.status(REPO, OLD, 'argo-ci/all', all_[0], all_[1], BOT, LINKS['parent'])
    return got


def closing(test, marked, acts, closes, all_, log):
    """What reached GitHub on OLD is the closing the oracle says, and only
    once: each Check in CLOSES and argo-ci/all (while pending and not a
    re-run's) as error, and the marked run marked statuses-closed; or,
    when it must not act yet, nothing."""
    got = sorted((c, st_, d) for r, x, b in W.gh.posted if x == OLD
                 for c, st_, d in [(b['context'], b['state'], b.get('description', ''))])
    want = sorted([(c, 'error', 'Did not finish. ' + WHY) for c in closes]
                  + ([('argo-ci/all', 'error', WHY)] if acts and all_[0] == 'pending'
                     and not all_[1].startswith('Re-run') else []))
    test.assertEqual(got, want if acts else [], log)
    marks = [(n, ((b or {}).get('metadata') or {}).get('annotations') or {}) for _, n, b in W.kube.patched]
    test.assertEqual([n for n, a in marks if 'argo-ci/statuses-closed' in a], [marked] if acts else [], log)
    if not acts:
        return
    # Done once: the next poll, with the mark in place, posts nothing more.
    W.apply_patches()
    W.gh.posted.clear()
    _, log2 = W.poll()
    test.assertEqual([b['context'] for _, x, b in W.gh.posted if x == OLD], [], log2)


class TerminatedRunProperties(unittest.TestCase):
    """ci-janitor terminates a run it stopped for an Urgent run that never
    ended, marking it argo-ci/close-statuses: Terminate runs no exit handler,
    so the poll closes what the run left pending, once it has ended and the
    commit's other run (its parent or vm run) has ended or gone."""

    @SLOW
    @given(ended=MOSTLY, parent=st.sampled_from(['Succeeded', 'Succeeded', 'gone', 'Running']),
           closed=MOSTLY.map(lambda b: not b), checks=drawn_checks('vm'), all_=ALL)
    @example(ended=True, parent='Succeeded', closed=False, checks=[('vm', 'pending'), ('parent', 'success')],
             all_=('pending', 'Checks done; the rest is left to the vm run'))
    def test_a_terminated_vm_runs_pending_statuses_are_closed_once_after_it_and_its_parent_end(
            self, ended, parent, closed, checks, all_):
        # #1117 (549f63e0): a vm run stopped for an Urgent run and then
        # terminated skipped its exit handler, so argo-ci/all and its
        # Checks stayed pending for good and /argo-ci rerun only said
        # "still going" (12b637a, #1103).
        W.world([REPO])
        drawn = statuses_on_old(checks, all_)
        if parent != 'gone':
            W.add_run(REPO, OLD, PARENT, parent)
        W.add_run(REPO, OLD, VM, 'Failed' if ended else 'Running',
                  {**MARK, **({'argo-ci/statuses-closed': '1792084000'} if closed else {})}, **{'argo-ci/parent': PARENT})
        _, log = W.poll()
        acts = ended and not closed and parent != 'Running'
        closes = [c for c, (state, to) in drawn.items() if acts and state == 'pending' and to == 'vm']
        closing(self, VM, acts, closes, all_, log)


class LostVmRunProperties(unittest.TestCase):
    """ci-janitor deletes a preempted vm run that never ended, and marks its
    parent first (argo-ci/close-statuses, and argo-ci/vm-lost: the vm run's
    uid): the poll closes the parent's pending Statuses and those linked to
    the lost vm run, once the vm run is gone or has ended."""

    @SLOW
    @given(vm=st.sampled_from(['gone', 'gone', 'Failed', 'Running']), closed=MOSTLY.map(lambda b: not b),
           checks=drawn_checks('lost'), all_=ALL)
    @example(vm='gone', closed=False, checks=[('lost', 'pending'), ('parent', 'pending'), ('newer', 'pending')],
             all_=('pending', 'Checks done; the rest is left to the vm run'))
    def test_a_parent_whose_vm_run_was_deleted_has_its_own_and_the_lost_runs_statuses_closed_once(
            self, vm, closed, checks, all_):
        # #1125 (c9a7ad61): rule 1b deleted such a vm run, taking its
        # argo-ci/preempted and argo-ci/close-statuses with it: its commit's
        # Statuses stayed pending and /argo-ci rerun said "still running"
        # until the parent's 2 hour ttl (8d5255f).
        W.world([REPO])
        drawn = statuses_on_old(checks, all_)
        W.add_run(REPO, OLD, PARENT, 'Succeeded',
                  {**MARK, 'argo-ci/vm-lost': 'lost-vm-uid',
                   **({'argo-ci/statuses-closed': '1792084000'} if closed else {})})
        if vm != 'gone':
            W.add_run(REPO, OLD, VM, vm, **{'argo-ci/parent': PARENT})
        _, log = W.poll()
        acts = not closed and vm != 'Running'
        closes = [c for c, (state, to) in drawn.items() if acts and state == 'pending' and to in ('parent', 'lost')]
        closing(self, PARENT, acts, closes, all_, log)



REASON = {401: 'unauthorized_401', 403: 'forbidden_403', 404: 'not_found_404', 500: 'server_5xx', 502: 'server_5xx'}


class DependencyProperties(unittest.TestCase):
    """The find step's `deps` output: what each dependency it called answered
    (health signals #476, through dep-reason.sh)."""

    def deps(self):
        """One find step, whatever it does next (a refused token mint may end
        it), and its deps output (None: it wrote none)."""
        spec, t = W.find_template()
        try:
            _, log = W.poll()
        except RuntimeError as e:
            log = str(e)
        out = [o for o in t.get('outputs', {}).get('parameters', []) if o['name'] == 'deps']
        path = W.P.box.path(out[0]['valueFrom']['path']) if out else None
        if path is None or not path.exists():
            return None, log
        return json.loads(path.read_text()), log

    @SLOW
    # api twice: the case with other repos' calls working beside the failure.
    @given(fail=st.sampled_from(['none', 'mint', 'api', 'api']), code=st.sampled_from(sorted(REASON)),
           repo=st.sampled_from(W.REPOS))
    @example(fail='api', code=404, repo='acme/app')
    def test_a_poll_says_which_dependency_failed_and_why_and_the_others_read_ok(self, fail, code, repo):
        # #751 (612efeec): a poller run whose GitHub calls failed (an
        # expired CI App key, a 5xx, a repo the App lost) left nothing that
        # said which dependency it could not reach or why, so a stalled CI
        # read the same as a quiet one. Now the find step notes every call:
        # the dependency that failed reads as its reason (401
        # unauthorized_401, 5xx server_5xx, ...), even when later calls to
        # it worked (one repo's pulls failing among others that answer), and
        # the dependencies that answered read ok.
        W.world()
        if fail == 'mint':
            W.gh.fail_code.update({f'/app/installations/{i}/access_tokens': (code, 'no') for i in W.gh.installations})
        elif fail == 'api':
            W.gh.fail_code[f'/repos/{repo}/pulls'] = (code, 'no')
        deps, log = self.deps()
        self.assertIsNotNone(deps, f'the find step said nothing about its dependencies:\n{log[-2000:]}')
        if fail == 'none':
            self.assertEqual(deps, {'kubernetes-api': 'ok', 'github-token-mint': 'ok', 'github-api': 'ok'}, log)
        elif fail == 'mint':
            self.assertEqual((deps.get('github-token-mint'), deps.get('kubernetes-api')), (REASON[code], 'ok'),
                             f'{deps}\n{log[-2000:]}')
        else:
            # A 404 is about that repo alone: since #787 it shows GitHub is up.
            said = {REASON[code], 'ok'} if code == 404 else {REASON[code]}
            self.assertIn(deps.get('github-api'), said, f'{repo} pulls {code}: {deps}\n{log[-2000:]}')
            self.assertEqual((deps.get('github-token-mint'), deps.get('kubernetes-api')), ('ok', 'ok'), log)


if __name__ == '__main__':
    unittest.main()
