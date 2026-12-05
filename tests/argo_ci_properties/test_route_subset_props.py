"""Properties of the direct route's split of one commit (docs/direct-route.md,
"Checks only the cluster runs"): the pull host runs the Checks it can, posts
"<name>: needs the cluster" on the rest, and the cluster runs only those.

Driven through the real route_gate and route_subset of scripts.yaml, poll
after poll, over generated commits: which Checks a commit has, which of them
only the cluster can run, which of those the change touches, and in what order
the pull host's posts land between the cluster's polls.

Spec #1243, ticket #1249: before it, a Check that needed the cluster made the
cluster take the whole commit over and run all 35 platform Checks a second time
(a Double Run of every Check pull-host-1 had already run)."""
import json
import re
import tempfile
import unittest
from pathlib import Path

from hypothesis import example, given, strategies as st

import props

BAK = 'pull-host-1[bot]'
CI = 'ci[bot]'
NOW = 1795924800  # 2026-11-29T01:20:00Z
NEEDS = 'pull-host-1: needs the cluster'
LIB = None


def lib():
    global LIB
    if LIB is None:
        src = props.configmap('scripts.yaml', 'github.sh')
        LIB = ''.join(props.function(src, f) for f in ('route_gate', 'route_subset', 'route_lost'))
    return LIB


def at(minutes_ago):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(NOW - 60 * minutes_ago, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


class Commit:
    """A commit's Statuses as GitHub keeps them: ids rising, newest last."""

    def __init__(self):
        self.sts = []

    def post(self, login, context, state, description, minutes_ago=0):
        self.sts.append({'id': len(self.sts) + 1, 'context': context, 'state': state,
                         'description': description, 'created_at': at(minutes_ago),
                         'creator': {'login': login}})

    def of(self, login):
        """LOGIN's Statuses newest first, as GitHub lists them (route_gate
        reads the pull host's newest argo-ci/all as the first one)."""
        return [s for s in reversed(self.sts) if s['creator']['login'] == login]

    def listed(self):
        return list(reversed(self.sts))


def poll(commit, owner='pull-host-1'):
    """What the cluster's poll decides for COMMIT: route_gate's verdict on it,
    and when that is "subset", the Checks route_subset hands the cluster."""
    with tempfile.TemporaryDirectory() as d:
        Path(d, 'bak').write_text(json.dumps(commit.of(BAK)))
        Path(d, 'cur').write_text(json.dumps(commit.of(CI)))
        Path(d, 'both').write_text(json.dumps(commit.listed()))
        r = props.sh(lib() + 'route_gate "$(cat "$1/cur")" "$2" "$1/mine" "$3" <"$1/bak"; echo @@; '
                     'route_subset "$4" <"$1/both"', d, owner, str(NOW), BAK)
    if r.returncode:
        raise AssertionError(r.stderr)
    # '@@' can't be a Check name (names are [A-Za-z0-9._-]), so a Check
    # called '---' can't split the output a second time.
    gate, subset = r.stdout.split('@@\n')
    return gate.strip(), [n for n in subset.split('\n') if n]


names = st.text('abcdefghijklmnopqrstuvwxyz0123456789-', min_size=1, max_size=10)


@st.composite
def commits(draw):
    """Checks of a commit: (name, cluster-only?, touched?), and the order the
    pull host's own Checks finish in, interleaved with the cluster's polls."""
    checks = draw(st.lists(st.tuples(names, st.booleans(), st.booleans()), min_size=1, max_size=8,
                           unique_by=lambda c: c[0]))
    own = [c[0] for c in checks if not c[1]]
    order = draw(st.permutations(own))
    polls = draw(st.lists(st.integers(0, len(own)), min_size=1, max_size=4))
    return checks, order, sorted(polls)


def claim(commit, minutes_ago=0):
    commit.post(BAK, 'argo-ci/all', 'pending', 'pull-host-1: claimed 01:19:00Z', minutes_ago)


def hand_over(commit, checks):
    """The pull host's claim pass: its own Checks queued, each touched
    cluster-only Check handed over, and the rest passed by paths."""
    for name, cluster, touched in checks:
        if cluster and touched:
            commit.post(BAK, f'argo-ci/{name}', 'pending', NEEDS)
        elif cluster:
            commit.post(BAK, f'argo-ci/{name}', 'success', 'Skipped: nothing changed under x/**')
        else:
            commit.post(BAK, f'argo-ci/{name}', 'pending', 'pull-host-1: queued')


def run_on_cluster(commit, offered):
    """The cluster's run of OFFERED: clone marks them pending (mark_pending),
    then each gets its result."""
    for n in offered:
        commit.post(CI, f'argo-ci/{n}', 'pending', 'Waiting to run in platform')
    for n in offered:
        commit.post(CI, f'argo-ci/{n}', 'success', 'Passed')


class SubsetProperties(unittest.TestCase):

    @given(commits())
    @example(([('---', True, True)], [], [0]))  # a Check named like the old separator
    def test_only_cluster_only_checks_reach_the_cluster_each_once_per_commit(self, case):
        checks, order, polls = case
        commit = Commit()
        claim(commit)
        hand_over(commit, checks)
        want = sorted(n for n, cluster, touched in checks if cluster and touched)
        offers = []
        done = 0
        for p in polls + [len(order)]:
            for n in order[done:p]:
                commit.post(BAK, f'argo-ci/{n}', 'success', 'pull-host-1: passed in 1m')
            done = max(done, p)
            gate, subset = poll(commit)
            ctx = json.dumps({'checks': checks, 'offers': offers, 'gate': gate, 'subset': subset})
            # A fresh claim is never taken over: the old "needs" takeover
            # re-ran every Check pull-host-1 had already run.
            self.assertIn(gate, {'subset', 'fresh'}, ctx)
            self.assertEqual(gate == 'subset', bool(subset), ctx)
            if subset:
                offers += subset
                run_on_cluster(commit, subset)
        ctx = json.dumps({'checks': checks, 'offers': offers})
        self.assertEqual(sorted(offers), want, ctx)                 # every one, and only those
        self.assertEqual(len(offers), len(set(offers)), ctx)        # each once per commit

    @given(commits())
    def test_a_rerun_on_the_pull_host_offers_its_cluster_checks_once_more(self, case):
        # A rerun someone asked for ("/argo-ci rerun") is not a Double Run:
        # the pull host's rerun claim hands the same Checks over again, and
        # the cluster runs them once more, once.
        checks, _, _ = case
        commit = Commit()
        claim(commit, 20)
        hand_over(commit, checks)
        first = poll(commit)[1]
        run_on_cluster(commit, first)
        commit.post(BAK, 'argo-ci/all', 'pending', 'pull-host-1: claimed 01:19:30Z, rerun 42')
        hand_over(commit, checks)
        again = poll(commit)[1]
        run_on_cluster(commit, again)
        self.assertEqual(again, first, json.dumps(checks))
        self.assertEqual(poll(commit), ('fresh', []), json.dumps(checks))

    @given(st.lists(st.tuples(st.text(min_size=1, max_size=12), st.sampled_from([BAK, CI]),
                              st.sampled_from(['pending', 'success', 'failure', 'error']),
                              st.sampled_from([NEEDS, 'cluster: needs the cluster', 'pull-host-1: queued',
                                               'Waiting to run in platform', 'pull-host-1: passed in 1m'])),
                    max_size=10))
    def test_only_a_pending_handover_from_the_pull_host_is_offered(self, posts):
        # Whatever lands on a commit, a Check goes to the cluster only while
        # its newest Status is the pull host's own pending hand-over, and
        # only under a name a run parameter can carry.
        commit = Commit()
        claim(commit)
        for ctx, login, state, desc in posts:
            commit.post(login, f'argo-ci/{ctx}', state, desc)
        _, subset = poll(commit)
        newest = {}
        for s in commit.sts:
            newest[s['context']] = s
        want = sorted({c[len('argo-ci/'):] for c, s in newest.items()
                       if c != 'argo-ci/all' and s['creator']['login'] == BAK and s['state'] == 'pending'
                       and s['description'].endswith(': needs the cluster')
                       and re.fullmatch(r'[A-Za-z0-9._-]+', c[len('argo-ci/'):])})
        self.assertEqual(subset, want, json.dumps(commit.sts))

    def test_a_stale_claim_is_still_taken_over_whole(self):
        # The pull host stopped renewing its claim: it will never sum the
        # commit up, so the cluster takes all of it, as before.
        commit = Commit()
        claim(commit, 31)
        commit.post(BAK, 'argo-ci/vault-compare', 'pending', NEEDS, 31)
        self.assertEqual(poll(commit)[0], 'stale')


def lost(commit):
    """route_lost's Checks on COMMIT at NOW."""
    with tempfile.TemporaryDirectory() as d:
        Path(d, 'both').write_text(json.dumps(commit.listed()))
        r = props.sh(lib() + 'route_lost "$2" "$3" <"$1/both"', d, BAK, str(NOW))
    if r.returncode:
        raise AssertionError(r.stderr)
    return [n for n in r.stdout.split('\n') if n]


class LostSubsetRun(unittest.TestCase):
    """Backup review of #1264: a subset run lost before its finish left its
    Checks on the cluster's pending, which nothing ended, while the pull
    host renewing its claim kept it from going stale."""

    @given(st.lists(st.tuples(st.sampled_from(['vault', 'windows', 'all', 'fast', 'setup', 'a b', 'grants-1of3', 'grants-3of3']),
                              st.sampled_from([BAK, CI]),
                              st.sampled_from(['pending', 'success', 'failure', 'error']),
                              st.integers(0, 20)),
                    max_size=10))
    def test_only_a_cluster_pending_10_minutes_old_is_lost(self, posts):
        commit = Commit()
        claim(commit)
        for ctx, login, state, ago in posts:
            commit.post(login, f'argo-ci/{ctx}', state, 'x', ago)
        newest = {}
        for s in commit.sts:
            newest[s['context']] = s
        want = sorted({re.sub(r'-[0-9]+of[0-9]+$', '', c[len('argo-ci/'):])
                       for c, s in newest.items()
                       if c not in ('argo-ci/all', 'argo-ci/fast', 'argo-ci/setup')
                       and s['creator']['login'] != BAK and s['state'] == 'pending'
                       and NOW - props_epoch(s['created_at']) >= 600
                       and re.fullmatch(r'[A-Za-z0-9._-]+', c[len('argo-ci/'):])})
        self.assertEqual(lost(commit), want, json.dumps(commit.sts))

    def test_a_handed_over_check_the_cluster_marked_and_lost_is_offered_again(self):
        commit = Commit()
        claim(commit, 12)
        commit.post(BAK, 'argo-ci/vault', 'pending', NEEDS, 12)
        commit.post(CI, 'argo-ci/vault', 'pending', 'Waiting to run in platform', 11)
        claim(commit)                    # renewed: never stale
        self.assertEqual(poll(commit), ('fresh', []))
        self.assertEqual(lost(commit), ['vault'])

    def test_a_lost_sharded_check_is_offered_again_by_its_own_name(self):
        # Backup review of b929c03: shard contexts are not Checks; offering
        # them made clone fail each with "the cluster has no Check".
        commit = Commit()
        claim(commit, 12)
        commit.post(BAK, 'argo-ci/openbao-e2e-grants', 'pending', NEEDS, 12)
        commit.post(CI, 'argo-ci/openbao-e2e-grants', 'pending', 'Waiting for a VM', 11)
        for i in (1, 2, 3):
            commit.post(CI, f'argo-ci/openbao-e2e-grants-{i}of3', 'pending', 'Waiting for a VM', 11)
        claim(commit)
        self.assertEqual(lost(commit), ['openbao-e2e-grants'])


def props_epoch(t):
    from datetime import datetime, timezone
    return int(datetime.strptime(t, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp())


if __name__ == '__main__':
    unittest.main()
