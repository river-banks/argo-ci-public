"""Property tests for the invariants Argo CI's shell rules assume
(platform docs/argo-ci-invariants/README.md, the INV-* names below).

Each rule is cut out of github.sh (engine/scripts.yaml) and fed many
generated inputs, from a fixed seed so a failure is the same on every run,
plus every input of a small exhaustive set. A property failing prints the
input that broke it. Only sh and jq are needed: no GitHub, token or network.
Every generated case of one rule runs in one sh process, so the file runs in
seconds, not minutes."""
import itertools
import json
import random
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'
GITHUB_SH = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']['github.sh']
JANITOR = yaml.safe_load((ENGINE / 'janitor.yaml').read_text())
SEED = 20261129
CASES = 400


def func(name):
    start = GITHUB_SH.index(f'{name}() {{')
    return GITHUB_SH[start:GITHUB_SH.index('\n}\n', start) + 3]


def batch(funcs, call, cases):
    """Runs CALL (shell, given each case's fields as $1..$n) once per case in
    one sh, and returns each case's stdout and exit status. Fields are split
    on \\034, which is not whitespace, so an empty field stays a field."""
    script = '\n'.join(func(f) for f in funcs) + r'''
while IFS= read -r line; do
  set -f
  old=$IFS; IFS=$(printf '\034'); set -- $line; IFS=$old
  set +f
  out=$( ''' + call + r''' ) && rc=0 || rc=$?
  printf '%s\036%s\037' "$out" "$rc"
done
'''
    lines = '\n'.join('\034'.join(c) for c in cases) + '\n'
    got = subprocess.run(['sh', '-c', script], input=lines, capture_output=True, text=True, check=True).stdout
    out = []
    for rec in got.split('\037')[:-1]:
        text, rc = rec.split('\036')
        out.append((text, int(rc)))
    assert len(out) == len(cases), (len(out), len(cases))
    return out


# ---------------------------------------------------------------------------
# The pull host's rule, ported line for line from ci-pull-agent
# internal/jobsource/github/github.go (claimOf and owner, at 84ac8ff), so the
# cluster's route_owner can be checked against it. docs/direct-route.md says
# both sides read the owner the same way; INV-D0 is that they do.

def claim_of(st):
    if st['context'] != 'argo-ci/all':
        return None
    name, sep, rest = (st.get('description') or '').partition(': ')
    if not sep or not name:
        return None
    if rest.startswith('claimed'):
        return name, False
    if rest.startswith('took over'):
        return name, True
    return None


def pull_host_owner(sts):
    frm = 0
    for st in sts:
        c = claim_of(st)
        if c and c[1] and st['id'] > frm:
            frm = st['id']
    name, best = '', 0
    for st in sts:
        c = claim_of(st)
        if not c or st['id'] < frm:
            continue
        if name == '' or st['id'] < best:
            name, best = c[0], st['id']
    return name


NAMES = ['cluster', 'pull-host-1', 'a:b', 'x: y', 'CI broke at clone']
RESTS = ['claimed 01:02:03Z', 'took over from pull-host-1 01:00:00Z', 'Queued', 'claimedX', 'took over',
         'needs the cluster', 'passed in 1m']
PLAIN = ['Queued', 'Queued again: its run was lost', 'All 3 checks passed', 'Not passed: a', '',
         'Re-run asked in comment 12', 'Did not finish. Stopped before it finished (newer commit, or cleared as hung)']


def description(rnd):
    if rnd.random() < 0.25:
        return rnd.choice(PLAIN)
    return rnd.choice(NAMES) + rnd.choice([': ', ': ', ':', ': : ']) + rnd.choice(RESTS)


def epoch(ts):
    """A GitHub time as epoch seconds, read as UTC as jq's fromdate reads it."""
    from datetime import datetime, timezone
    return datetime.strptime(ts, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()


def statuses(rnd, n_max=6, logins=('ci[bot]', 'pull-host-1[bot]')):
    ids = rnd.sample(range(1, 40), rnd.randint(0, n_max))
    out = [{'id': i, 'context': rnd.choice(['argo-ci/all'] * 3 + ['argo-ci/a', 'argo-ci/b']),
            'state': rnd.choice(['pending', 'pending', 'success', 'failure', 'error']),
            'description': description(rnd), 'creator': {'login': rnd.choice(logins)},
            'created_at': '2026-11-29T00:00:00Z'} for i in ids]
    return sorted(out, key=lambda s: -s['id'])   # GitHub lists newest first


def owner_of(list_of_sts):
    return [o for o, _ in batch(['route_owner'], 'printf "%s" "$1" | route_owner',
                                [[json.dumps(s)] for s in list_of_sts])]


class RouteOwnerTests(unittest.TestCase):
    """route_owner: who owns a commit under the direct route."""

    def setUp(self):
        self.rnd = random.Random(SEED)

    def test_inv_d0_the_cluster_and_the_pull_host_name_the_same_owner(self):
        cases = [statuses(self.rnd) for _ in range(CASES)]
        for sts, got in zip(cases, owner_of(cases)):
            self.assertEqual(got, pull_host_owner(sts), json.dumps(sts))

    def test_a_name_is_everything_before_the_first_colon_space(self):
        # Finding F1: the pull host cuts the name at the first ": ", so
        # "x: y: took over ..." is no claim to it; the cluster's old regex
        # read it as a takeover by "x: y".
        sts = [{'id': 3, 'context': 'argo-ci/all', 'state': 'pending', 'creator': {'login': 'ci[bot]'},
                'description': 'x: y: took over from pull-host-1 01:00:00Z'}]
        self.assertEqual(owner_of([sts]), [''])

    def test_inv_d1_a_later_claim_never_takes_a_commit_without_a_takeover(self):
        cases, after = [], []
        for _ in range(CASES):
            sts = statuses(self.rnd)
            top = max([s['id'] for s in sts], default=0)
            later = {'id': top + 1, 'context': 'argo-ci/all', 'state': 'pending', 'creator': {'login': 'x'},
                     'description': self.rnd.choice(['pull-host-1', 'cluster']) + ': claimed 02:00:00Z'}
            cases.append(sts)
            after.append([later] + sts)
        for sts, before, now in zip(cases, owner_of(cases), owner_of(after)):
            if before:
                self.assertEqual(now, before, json.dumps(sts))

    def test_inv_d2_a_takeover_makes_its_poster_the_owner(self):
        cases = []
        for _ in range(CASES):
            sts = statuses(self.rnd)
            top = max([s['id'] for s in sts], default=0)
            cases.append([{'id': top + 1, 'context': 'argo-ci/all', 'state': 'pending', 'creator': {'login': 'x'},
                           'description': 'cluster: took over from pull-host-1 02:00:00Z'}] + sts)
        self.assertEqual(set(owner_of(cases)), {'cluster'})


class RouteGateTests(unittest.TestCase):
    """route_gate: what the cluster does with a commit the pull host posted on."""

    def gate(self, cases):
        return [o for o, _ in batch(['route_gate'],
                                    'printf "%s" "$1" | route_gate "$2" "$3" /tmp/route-gate-mine.$$ "$4"', cases)]

    def held_commit(self, rnd):
        """A commit the pull host claimed 16 to 79 minutes ago and still refreshes,
        with a few Check posts, and at times a final or a takeover, in between."""
        first, last = rnd.randint(16, 79), rnd.randint(0, 14)
        posts = [(m, 'argo-ci/all', 'pending', 'pull-host-1: claimed', 'pull-host-1[bot]')
                 for m in {*range(first, last, -5), last}]
        for _ in range(rnd.randint(0, 3)):
            posts.append((rnd.randint(0, first), rnd.choice(['argo-ci/a', 'argo-ci/b']),
                          rnd.choice(['pending', 'success', 'failure']), 'x',
                          rnd.choice(['pull-host-1[bot]', 'ci[bot]'])))
        if rnd.random() < 0.3:
            state, desc = rnd.choice([('failure', 'Not passed: a'), ('pending', 'cluster: took over from pull-host-1')])
            posts.append((rnd.randint(last + 1, first), 'argo-ci/all', state, desc, 'ci[bot]'))
        posts.sort(key=lambda p: -p[0])   # oldest first, so a higher id is newer
        return [self.st(i, c, state, desc, m, login) for i, (m, c, state, desc, login) in enumerate(posts, 1)][::-1]

    def test_inv_d3_gate_rules(self):
        rnd = random.Random(SEED)
        now = self.NOW
        cases, meta = [], []
        drawn = [[dict(s, created_at=self.at(rnd.randint(1, 80)))
                  for s in statuses(rnd, 8, ('pull-host-1[bot]', 'ci[bot]'))] for _ in range(CASES)]
        # Drawn alone, almost no commit has a young claim on an old streak.
        for both in drawn + [self.held_commit(rnd) for _ in range(CASES // 2)]:   # ids unique, as GitHub's are
            bak = [s for s in both if s['creator']['login'] == 'pull-host-1[bot]']
            mine = [s for s in both if s['creator']['login'] == 'ci[bot]']
            if not bak:   # the poller calls route_gate only when the pull host has posted
                continue
            owner = rnd.choice(['cluster', 'pull-host-1', ''])
            cases.append([json.dumps(bak), json.dumps(mine), owner, str(now)])
            meta.append((bak, mine, owner))
        young = set()
        for (bak, mine, owner), got in zip(meta, self.gate(cases)):
            ctx = json.dumps({'bak': bak, 'mine': mine, 'owner': owner})
            self.assertIn(got, {'ours', 'done', 'stale', 'subset', 'fresh'}, ctx)
            if owner == 'cluster':
                self.assertEqual(got, 'ours', ctx)
                continue
            newest = {}
            for s in bak + mine:
                if s['context'] not in newest or s['id'] > newest[s['context']]['id']:
                    newest[s['context']] = s
            gate = newest.get('argo-ci/all')
            if gate is None or gate['state'] != 'pending':
                # INV-D3a: a final (or absent) argo-ci/all is never taken over.
                self.assertEqual(got, 'done', ctx)
            bak_all = [s for s in bak if s['context'] == 'argo-ci/all']
            if bak_all and got != 'done' and now - epoch(bak_all[0]['created_at']) < 900:
                # INV-D3b: while the pull host's newest claim is under 15 minutes old, the commit is
                # taken over exactly when its claim streak is 30 minutes old and no Check result,
                # the pull host's or CI's own, came for 15.
                frm = max([s['id'] for s in bak + mine if s['context'] == 'argo-ci/all' and (
                    s['state'] != 'pending' or ': took over from ' in (s['description'] or ''))] or [0])
                streak = [epoch(s['created_at']) for s in bak_all if s['state'] == 'pending' and s['id'] > frm]
                results = [epoch(s['created_at']) for s in bak + mine if s['context'] != 'argo-ci/all'
                           and s['state'] != 'pending' and s['id'] > frm]
                due = bool(streak) and now - min(streak) >= 1800 and now - max(results + [min(streak)]) >= 900
                self.assertEqual(got in ('stale', 'stalled'), due, ctx)
                young.add(due)
        self.assertEqual(young, {True, False}, 'no commit with a young claim was drawn on one side of the rule')

    NOW = 1795915200  # 2026-11-29T01:20:00Z, the now every gate test but INV-D5's passes

    def at(self, minutes_ago):
        from datetime import datetime, timezone
        return datetime.fromtimestamp(self.NOW - minutes_ago * 60, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')

    def st(self, i, context, state, desc, minutes_ago, login='pull-host-1[bot]'):
        return {'id': i, 'context': context, 'state': state, 'description': desc,
                'creator': {'login': login}, 'created_at': self.at(minutes_ago)}

    def one(self, bak, mine=(), owner='pull-host-1'):
        bak = sorted(bak, key=lambda s: -s['id'])
        return self.gate([[json.dumps(bak), json.dumps(sorted(mine, key=lambda s: -s['id'])), owner, str(self.NOW)]])[0]

    def test_a_queued_commit_kept_alive_by_refreshes_is_taken_over(self):
        # A pull host refreshed the claim every 5 minutes while the Checks sat queued on a
        # stalled lane; the last result landed 40 minutes ago.
        bak = [self.st(1, 'argo-ci/all', 'pending', 'pull-host-1: claimed 00:00:00Z', 45),
               self.st(2, 'argo-ci/a', 'success', 'nothing changed', 40)]
        bak += [self.st(3 + k, 'argo-ci/all', 'pending', 'pull-host-1: claimed', 40 - 5 * k) for k in range(8)]
        self.assertEqual(self.one(bak), 'stale')

    def test_a_long_commit_that_keeps_posting_results_is_left_alone(self):
        bak = [self.st(1, 'argo-ci/all', 'pending', 'pull-host-1: claimed', 45),
               self.st(2, 'argo-ci/a', 'success', 'passed', 10),
               self.st(3, 'argo-ci/all', 'pending', 'pull-host-1: claimed', 2)]
        self.assertEqual(self.one(bak), 'fresh')

    def test_a_pending_post_on_a_check_is_not_a_result(self):
        # Only a final state on a Check shows the lane moving; a pending post
        # (Waiting for its shards) can come from a commit that never starts.
        bak = [self.st(1, 'argo-ci/all', 'pending', 'pull-host-1: claimed', 45),
               self.st(2, 'argo-ci/a', 'success', 'passed', 40),
               self.st(3, 'argo-ci/b', 'pending', 'Waiting for its shards', 5),
               self.st(4, 'argo-ci/all', 'pending', 'pull-host-1: claimed', 2)]
        self.assertEqual(self.one(bak), 'stale')

    def test_a_refresh_that_says_a_run_is_going_is_progress(self):
        # #48: held 31 minutes, a 32 minute Check still running, no result for 16.
        def commit(tail, first=31, every=5):
            return [self.st(1, 'argo-ci/all', 'pending', 'pull-host-1: claimed 00:49:00Z', first),
                    self.st(2, 'argo-ci/a', 'success', 'pull-host-1: passed in 9m', 16)] + [
                    self.st(3 + k, 'argo-ci/all', 'pending', f'pull-host-1: claimed 01:0{k}:00Z{tail}', m)
                    for k, m in enumerate(range(15, 0, -every))]
        self.assertEqual(self.one(commit(', running 1')), 'fresh')
        self.assertEqual(self.one(commit(', running 12')), 'fresh')
        for tail in ('', ', running 0', ', running', ', running x', ', rerun 7'):
            self.assertEqual(self.one(commit(tail)), 'stale', tail)

    def test_a_run_going_long_ago_is_no_progress_now(self):
        bak = [self.st(1, 'argo-ci/all', 'pending', 'pull-host-1: claimed 00:00:00Z', 45),
               self.st(2, 'argo-ci/all', 'pending', 'pull-host-1: claimed 00:05:00Z, running 1', 16),
               self.st(3, 'argo-ci/all', 'pending', 'pull-host-1: claimed 01:18:00Z', 2)]
        self.assertEqual(self.one(bak), 'stale')

    def test_silent_stays_stale_whatever_the_last_refresh_said(self):
        self.assertEqual(self.one([self.st(1, 'argo-ci/all', 'pending', 'pull-host-1: claimed 01:04:00Z, running 2', 16)]), 'stale')

    def test_only_refreshes_that_say_a_run_is_going_are_never_stalled(self):
        beats = lambda tail: [self.st(1 + k, 'argo-ci/all', 'pending', f'pull-host-1: claimed 00:00:00Z{tail}', 100 - 5 * k)
                              for k in range(20)]
        self.assertEqual(self.one(beats(', running 1')), 'fresh')
        self.assertEqual(self.one(beats('')), 'stalled')

    def test_a_young_claim_is_left_alone(self):
        bak = [self.st(1, 'argo-ci/all', 'pending', 'pull-host-1: claimed', 20),
               self.st(2, 'argo-ci/all', 'pending', 'pull-host-1: claimed', 3)]
        self.assertEqual(self.one(bak), 'fresh')

    def test_a_rerun_after_a_final_counts_its_streak_from_the_final(self):
        bak = [self.st(1, 'argo-ci/all', 'pending', 'pull-host-1: claimed', 180),
               self.st(2, 'argo-ci/a', 'failure', 'failed', 170),
               self.st(3, 'argo-ci/all', 'failure', '1 of 1 failed', 170),
               self.st(4, 'argo-ci/all', 'pending', 'pull-host-1: claimed', 10),
               self.st(5, 'argo-ci/all', 'pending', 'pull-host-1: claimed', 4)]
        self.assertEqual(self.one(bak), 'fresh')

    def test_a_claim_with_no_refresh_for_15_minutes_is_stale(self):
        bak = [self.st(1, 'argo-ci/all', 'pending', 'pull-host-1: claimed', 16)]
        self.assertEqual(self.one(bak), 'stale')

    def test_inv_d5_stalled_rules(self):
        # INV-D5: stalled exactly when nothing before it applies and the
        # commit's newest posts are an unbroken run of the pull host's "<name>: claimed" refreshes
        # on argo-ci/all whose oldest is 90 minutes old; any post of CI's own breaks the run
        # Times spread over three hours, so every answer occurs.
        from datetime import datetime, timezone
        rnd = random.Random(SEED + 5)
        base = self.NOW - 4800  # 2026-11-29T00:00:00Z
        now = base + 3 * 3600
        ts = lambda s: datetime.strptime(s['created_at'], '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc).timestamp()
        cases, meta = [], []
        for _ in range(CASES):
            both = statuses(rnd, 8, ('pull-host-1[bot]', 'ci[bot]'))
            for s in both:
                if s['context'] == 'argo-ci/all' and rnd.random() < 0.5:
                    s['state'], s['description'] = 'pending', 'pull-host-1: claimed 00:00:00Z'
            stamps = sorted((rnd.randint(0, 3 * 3600) for _ in both), reverse=True)
            for s, t in zip(both, stamps):   # newest first, as GitHub lists them: a higher id is newer
                s['created_at'] = datetime.fromtimestamp(base + t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
            bak = [s for s in both if s['creator']['login'] == 'pull-host-1[bot]']
            # Half the commits have no post of CI's own, which would break most runs.
            keep = rnd.random() < 0.5
            mine = [s for s in both if s['creator']['login'] == 'ci[bot]' and keep]
            if not bak:   # the poller calls route_gate only when the pull host has posted
                continue
            owner = rnd.choice(['pull-host-1', ''])
            cases.append([json.dumps(bak), json.dumps(mine), owner, str(now)])
            meta.append(sorted(bak + mine, key=lambda s: s['id'], reverse=True))
        seen = set()
        for both, got in zip(meta, self.gate(cases)):
            seen.add(got)
            ctx = json.dumps(both)
            run = []   # the commit's newest posts while they are the pull host's claim refreshes
            for s in both:
                c = claim_of(s)
                if s['creator']['login'] != 'pull-host-1[bot]' or s['state'] != 'pending' or not c or c[1]:
                    break
                run.append(s)
            due = bool(run) and now - ts(run[-1]) >= 5400
            if got in ('stalled', 'fresh'):
                self.assertEqual(got == 'stalled', due, ctx)
        self.assertTrue({'stalled', 'fresh', 'stale', 'done'} <= seen, seen)


class RoutePutbackTests(unittest.TestCase):
    """route_putback: after a takeover, the cluster's results go back over the pull host's late posts."""

    def test_inv_d4_putback_rules(self):
        rnd = random.Random(SEED)
        cases, meta = [], []
        for _ in range(CASES):
            both = statuses(rnd, 6)
            if rnd.random() < 0.6:
                top = rnd.randint(1, 40)
                both.append({'id': top, 'context': 'argo-ci/all', 'state': 'pending', 'creator': {'login': 'ci[bot]'},
                             'description': 'cluster: took over from pull-host-1 01:00:00Z'})
            mine = [{'context': c, 'state': rnd.choice(['success', 'failure']), 'description': 'x', 'target_url': 'u'}
                    for c in ['argo-ci/a', 'argo-ci/b'] if rnd.random() < 0.8]
            cases.append([json.dumps(both), json.dumps(mine)])
            meta.append((both, mine))
        out = batch(['route_putback'], 'printf "%s" "$1" | route_putback "pull-host-1[bot]" "$2"', cases)
        for (both, mine), (got, rc) in zip(meta, out):
            ctx = json.dumps({'both': both, 'mine': mine})
            self.assertEqual(rc, 0, ctx)
            put = [json.loads(x) for x in got.split('\n') if x]
            tks = [s['id'] for s in both if s['creator']['login'] != 'pull-host-1[bot]' and s['context'] == 'argo-ci/all'
                   and s['description'].startswith('cluster: took over from')]
            if not tks:
                self.assertEqual(put, [], ctx)
                continue
            t = max(tks)
            newest = {}
            for s in both:
                if s['context'] not in newest or s['id'] > newest[s['context']]['id']:
                    newest[s['context']] = s
            want = [m for m in mine if m['context'] in newest and newest[m['context']]['creator']['login'] == 'pull-host-1[bot]'
                    and newest[m['context']]['id'] > t and m['context'] != 'argo-ci/all']
            self.assertEqual(sorted(json.dumps(p, sort_keys=True) for p in put),
                             sorted(json.dumps(w, sort_keys=True) for w in want), ctx)


class SummaryTests(unittest.TestCase):
    """sum_summary: argo-ci/all, the one Status that gates a merge."""

    LINK, PARENT = 'https://argo/run-1', 'https://argo/parent'
    DESCS = ['', 'passed', 'CI broke at clone: exit 1', 'Did not finish. CI broke at x: y',
             'Did not finish. Stopped before it finished (newer commit, or cleared as hung)', 'Stopped: quarantined:a']

    def summarise(self, cases):
        out = batch(['sum_summary'], 'printf "%s" "$4" | sum_summary "$1" "$2" "$3"', cases)
        return [tuple((o.split('\n') + [''])[:2]) for o, _ in out]

    def check(self, run, parent, sts, state, msg, raw=None):
        ctx = json.dumps({'run': run, 'parent': parent, 'statuses': sts, 'raw': raw, 'got': [state, msg]})
        self.assertIn(state, {'success', 'failure', 'error'}, ctx)
        self.assertLessEqual(len(msg), 140, ctx)
        self.assertTrue(msg, ctx)
        if raw is not None:
            # INV-S2: anything but one list of Statuses is CI broke (#275).
            self.assertEqual(state, 'error', ctx)
            return
        if state == 'success':
            # INV-S1: green only if the run succeeded and every Status passed.
            self.assertEqual(run, 'Succeeded', ctx)
            self.assertTrue(all(s['state'] == 'success' for s in sts), ctx)
        if state == 'failure':
            # INV-S3: red names a Status that did not pass.
            self.assertTrue(any(s['state'] != 'success' for s in sts), ctx)
        if state == 'error':
            # INV-S4: "CI broke" is never said over a Check that failed.
            self.assertFalse(any(s['state'] == 'failure' for s in sts), ctx)
        if any(s['state'] == 'failure' for s in sts):
            self.assertEqual(state, 'failure', ctx)

    def test_inv_s_every_small_commit(self):
        # Every list of up to two Statuses over these states, runs and links.
        one = [{'context': f'argo-ci/{c}', 'state': st, 'description': d, 'target_url': u}
               for c in ['setup', 'a'] for st in ['success', 'failure', 'error', 'pending']
               for d in self.DESCS[:4] for u in [self.LINK, self.PARENT]]
        lists = [[]] + [[x] for x in one] + [[x, y] for x, y in itertools.combinations(one, 2)
                                              if x['context'] != y['context']]
        cases = [(run, parent, s) for s in lists for run in ['Succeeded', 'Failed'] for parent in ['', self.PARENT]]
        got = self.summarise([[run, parent, 'CI broke: see the run', json.dumps(s)] for run, parent, s in cases])
        for (run, parent, s), (state, msg) in zip(cases, got):
            self.check(run, parent, s, state, msg)

    def test_inv_s_random_commits(self):
        rnd = random.Random(SEED)
        cases = []
        for _ in range(CASES):
            sts = [{'context': f'argo-ci/{c}', 'state': rnd.choice(['success'] * 3 + ['failure', 'error', 'pending']),
                    'description': rnd.choice(self.DESCS), 'target_url': rnd.choice([self.LINK, self.PARENT])}
                   for c in rnd.sample(['setup', 'a', 'b', 'c', 'd'], rnd.randint(0, 5))]
            cases.append((rnd.choice(['Succeeded', 'Failed', 'Error']), rnd.choice(['', self.PARENT]), sts))
        got = self.summarise([[r, p, 'CI broke at x: ' + 'y' * 200, json.dumps(s)] for r, p, s in cases])
        for (run, parent, s), (state, msg) in zip(cases, got):
            self.check(run, parent, s, state, msg)

    def test_inv_s2(self):
        # INV-S2 (#275): a read that is not one list of Statuses (empty, null,
        # an error body, a list of non-objects, two lists) is always CI broke,
        # never green.
        raws = ['', 'null', '{"message": "x"}', '[1]', '[] []',
                json.dumps([{'context': 'argo-ci/a', 'state': 'success'}]) * 2]
        cases = [(run, parent, raw) for raw in raws for run in ['Succeeded', 'Failed', 'Error']
                 for parent in ['', self.PARENT]]
        got = self.summarise([[run, parent, 'CI broke: see the run', raw] for run, parent, raw in cases])
        for (run, parent, raw), (state, msg) in zip(cases, got):
            self.check(run, parent, [], state, msg, raw=raw)

    def test_inv_s2_anything_but_a_list_is_ci_broke(self):
        raws = ['', '{"message": "Bad credentials"}', '[{"state": "success"}', '[] []', 'null', '"x"',
                '[1, 2]', '[[]]', '[{"context": "argo-ci/a", "state": "success"}] trailing']
        got = self.summarise([['Succeeded', '', 'CI broke: see the run', r] for r in raws])
        for raw, (state, msg) in zip(raws, got):
            self.check('Succeeded', '', None, state, msg, raw=raw)


class PriorityTests(unittest.TestCase):
    """run_priority and run_tier_spec: the Priority Tier a run starts in (ADR 0014)."""

    ENV = 'TIER_URGENT=10 TIER_CI_MAIN=5 TIER_NORMAL=1 FAST_LABEL=ci-priority FAST_PATHS=""'

    def test_inv_p1_tiers(self):
        refs = ['main', 'pull/7', 'pull/12/head', 'release/1']
        labels = [[], ['ci-priority'], ['other'], ['ci-priority', 'other'], ['CI-priority']]
        cases = [(r, l) for r in refs for l in labels]
        got = batch(['ci_repo', 'run_priority'], self.ENV + ' run_priority owner/repo "$1" abc "$2"',
                    [[r, json.dumps(l)] for r, l in cases])
        for (ref, labs), (out, rc) in zip(cases, got):
            ctx = f'{ref} {labs} -> {out}'
            self.assertEqual(rc, 0, ctx)
            if not ref.startswith('pull/'):
                # INV-P1a: a branch is never Urgent, whatever its labels.
                self.assertIn(out, {'5', '1'}, ctx)
            elif 'ci-priority' in labs:
                # INV-P1b: a PR with the Urgent label is Urgent.
                self.assertEqual(out, '10', ctx)
            else:
                self.assertEqual(out, '1', ctx)

    def test_inv_p2_urgent_pods_get_the_urgent_class_and_only_they_do(self):
        ps = list(range(-2, 15))
        got = batch(['run_tier_spec'], 'TIER_URGENT=10 run_tier_spec "$1"', [[str(p)] for p in ps])
        for p, (out, rc) in zip(ps, got):
            spec = json.loads(out)
            self.assertEqual(spec['priority'], p)
            self.assertEqual(spec['podPriorityClassName'], 'argo-ci-urgent' if p >= 10 else '', p)


class TimeoutTests(unittest.TestCase):
    """timeout_minutes: a Check's own time limit."""

    def test_inv_t1_only_whole_minutes_from_1_to_90(self):
        import tempfile
        values = ['1', '35', '90', '91', '0', '07', '-5', '1.5', 'abc', '', ' 45', '9999999999999999999']
        with tempfile.TemporaryDirectory() as d:
            cases = []
            for i, v in enumerate(values):
                p = Path(d, f'c{i}')
                p.write_text(f'#!/bin/sh\n# argo-ci timeout: {v}\n')
                cases.append([str(p)])
            got = batch(['timeout_minutes'], 'timeout_minutes "$1" 40', cases)
        for v, (out, rc) in zip(values, got):
            n = v.strip()
            ok = n.isdigit() and not n.startswith('0') and 1 <= int(n) <= 90
            self.assertEqual(rc == 0, ok, f'{v!r} -> {out!r} {rc}')
            if ok:
                self.assertEqual(out, n)

    def test_inv_t2_the_longest_check_ends_before_the_janitor_stops_its_run(self):
        # A Check may run 90 minutes; with its pod's start it must stay inside
        # ci-janitor's stop-after, or the janitor would stop a Check that is
        # within its own declared limit.
        params = {p['name']: p['value'] for p in
                  JANITOR['spec']['workflowSpec']['arguments']['parameters']}
        self.assertGreater(int(params['stop-after']), 90)


if __name__ == '__main__':
    unittest.main()
