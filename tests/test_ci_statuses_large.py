"""#985: a re-run PR's status history must not travel through argv (jq: Argument list too long)."""
from pathlib import Path
import json
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'
LIB = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']['github.sh']

from test_ci_canary import FAKE_CURL  # a curl that serves $STATE/body as a 200


def statuses(n):
    return [{'id': i, 'context': 'argo-ci/c%d' % (i % 7), 'state': 'success', 'description': 'd' * 40,
             'created_at': '2026-11-25T00:00:00Z', 'updated_at': '2026-11-25T00:00:00Z', 'target_url': 'u',
             'url': 'x' * 300, 'avatar_url': 'y' * 300, 'node_id': 'z' * 60,
             'creator': {'login': 'ci-bot', 'url': 'x' * 300, 'html_url': 'h' * 300}} for i in range(n)]


class LargeHistory(unittest.TestCase):
    def run_merge(self, st_json):
        """The real prior_add (github.sh, called by repo-ci's clone step), three times."""
        with tempfile.TemporaryDirectory() as tmp:
            code = LIB + '\nT=%s\necho "[]" >"$T/prior"\nst=$(cat "$T/st.json")\n' % tmp
            code += 'for c in a b c; do prior_add "$T/prior" "$c" "$st" || exit 2; done\njq -c "[.[] | .statuses | length]" "$T/prior"\n'
            (Path(tmp) / 'st.json').write_text(st_json)
            return subprocess.run(['sh', '-c', code], capture_output=True, text=True, env={'PATH': '/usr/bin:/bin'})

    def test_prior_add_takes_a_history_over_200kib(self):
        big = json.dumps(statuses(300))
        self.assertGreater(len(big), 200 * 1024)
        ok = self.run_merge(big)
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertEqual(json.loads(ok.stdout), [300, 300, 300])

    def test_repo_ci_uses_prior_add(self):
        text = (ENGINE / 'repo-ci.yaml').read_text()
        self.assertIn('prior_add /tmp/prior.json "$c" "$st"', text)
        self.assertNotIn('--argjson st', text)

    def gate(self, bak, cur, owner='direct', now='2026-11-25T12:00:00Z'):
        import datetime
        t = int(datetime.datetime.strptime(now, '%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=datetime.timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'bak').write_text(json.dumps(bak))
            (Path(tmp) / 'cur').write_text(json.dumps(cur))
            code = LIB + '\nroute_gate "$(cat %s/cur)" %s %s/mine %d <%s/bak\n' % (tmp, owner, tmp, t, tmp)
            r = subprocess.run(['sh', '-c', code], capture_output=True, text=True, env={'PATH': '/usr/bin:/bin'})
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    @staticmethod
    def row(i, state='pending', desc='', created='2026-11-25T11:59:00Z', ctx='argo-ci/all'):
        return {'id': i, 'context': ctx, 'state': state, 'description': desc, 'created_at': created}

    def test_route_gate_answers_as_before_for_a_small_history(self):
        bak = [self.row(1)]
        self.assertEqual(self.gate(bak, []), 'fresh')
        self.assertEqual(self.gate(bak, [], owner='cluster'), 'ours')
        self.assertEqual(self.gate([self.row(1, created='2026-11-25T11:00:00Z')], []), 'stale')
        self.assertEqual(self.gate(bak, [self.row(2, 'success')]), 'done')
        self.assertEqual(self.gate(bak, [self.row(2, ctx='argo-ci/x', desc='Waiting: needs the cluster')]), 'subset')

    def test_route_gate_with_a_cur_over_128kib(self):
        cur = [{**s_, 'state': 'success'} for s_ in statuses(300)]
        cur.append(self.row(10000, 'success'))
        big = json.dumps(cur)
        self.assertGreater(len(big), 200 * 1024)
        self.assertEqual(self.gate([self.row(1)], cur), 'done')
        pend = [{**s_, 'context': 'argo-ci/c%d' % (s_['id'] % 7), 'state': 'success'} for s_ in statuses(300)]
        pend.append(self.row(10000, 'pending'))
        self.assertEqual(self.gate([self.row(1)], pend), 'fresh')

    def test_ci_statuses_trims_to_the_fields_callers_read(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'curl').write_text(FAKE_CURL)
            (tmp / 'curl').chmod(0o755)
            (tmp / 'body').write_text(json.dumps(statuses(99)))
            code = LIB + '\nTOKEN=t\nci_statuses o/r abc ci-bot argo-ci | jq -c \'[length, (.[0] | keys)]\'\n'
            r = subprocess.run(['sh', '-c', code], capture_output=True, text=True,
                               env={'PATH': f'{tmp}:/usr/bin:/bin', 'STATE': str(tmp)})
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout), [99, ['context', 'created_at', 'creator', 'description', 'id', 'state', 'target_url', 'updated_at']])

    def test_the_old_argv_form_really_fails_on_that_size(self):
        big = json.dumps(statuses(300))
        try:
            r = subprocess.run(['jq', '-c', '--argjson', 'st', big, '.'], input='[]', capture_output=True, text=True)
        except OSError:
            return  # E2BIG, as in the crash
        self.assertNotEqual(r.returncode, 0)

    def test_the_poller_uses_route_gate(self):
        text = (ENGINE / 'github-poller.yaml').read_text()
        self.assertIn('| route_gate "$cur" "$owner"', text)
        self.assertNotIn('--argjson mine', text)

    def test_route_gate_takes_over_a_claim_only_refreshed_for_90_minutes(self):
        # A live agent refreshes its claim every 5 minutes, its jobs never start.
        def beats(start_min, n, first_id=10):
            return [self.row(first_id + i, desc='pull-host-1: claimed x',
                             created='2026-11-25T%02d:%02d:00Z' % divmod(start_min + 5 * i, 60)) for i in range(n)][::-1]
        # Claims from 10:25 to 11:55 (newest first, as GitHub lists them): 95 minutes of refreshes only.
        self.assertEqual(self.gate(beats(625, 19), []), 'stalled')
        # The same run from 10:35: 85 minutes old, not yet stalled, but held 30 minutes with no
        # Check result for 15, so stale takes it over anyway.
        self.assertEqual(self.gate(beats(635, 17), []), 'stale')
        # A Check's result at 11:00 is progress: the refreshes since then are 55 minutes old, so not
        # stalled; that result is an hour old, so held-but-stuck stale applies.
        done = self.row(25, 'success', 'pull-host-1: passed in 6m', '2026-11-25T11:00:00Z', 'argo-ci/a')
        old = beats(625, 7)  # 10:25 to 10:55
        new = beats(665, 12, first_id=30)  # 11:05 to 11:55
        self.assertEqual(self.gate(new + [done] + old, []), 'stale')
        # A result 5 minutes ago keeps it fresh.
        recent = self.row(40, 'success', 'pull-host-1: passed in 6m', '2026-11-25T11:55:00Z', 'argo-ci/a')
        self.assertEqual(self.gate([recent] + new + [done] + old, []), 'fresh')
        # The same with the result at 10:20, before every refresh: 95 minutes again.
        early = self.row(5, 'success', 'pull-host-1: passed in 6m', '2026-11-25T10:20:00Z', 'argo-ci/a')
        self.assertEqual(self.gate(beats(625, 19) + [early], []), 'stalled')
        # A final argo-ci/all comes first as before.
        self.assertEqual(self.gate(beats(625, 19), [self.row(99, 'success')]), 'done')
        # stalled wins over subset: a Check handed over at 10:20 and nothing has moved since.
        needs = self.row(5, desc='pull-host-1: needs the cluster', created='2026-11-25T10:20:00Z', ctx='argo-ci/x')
        self.assertEqual(self.gate(beats(625, 19) + [needs], []), 'stalled')
        # Not stalled or stuck (a result 5 minutes ago), a Check handed over at 11:00: subset.
        late = self.row(26, desc='pull-host-1: needs the cluster', created='2026-11-25T11:00:00Z', ctx='argo-ci/x')
        self.assertEqual(self.gate([recent] + new + [late] + old, []), 'subset')
        # Handed over and nothing since, not even the cluster's own results: held but stuck.
        self.assertEqual(self.gate(new + [late] + old, []), 'stale')
        # The cluster's result on it is a Check result too: not stuck.
        x = self.row(98, 'success', 'Passed in 50m', '2026-11-25T11:50:00Z', 'argo-ci/x')
        self.assertEqual(self.gate(new + [late] + old, [x]), 'fresh')
        # The cluster's own post on the handed-over Check is progress:
        # a subset run that ends after 90 minutes of refreshes is not taken over whole.
        ran = self.row(99, 'success', 'Passed in 80m', '2026-11-25T11:57:00Z', 'argo-ci/x')
        self.assertEqual(self.gate(beats(625, 19) + [needs], [ran]), 'fresh')
        # The pull host's own "took over" is not a refresh: a run that starts with it counts from after it.
        took = [self.row(9, desc='pull-host-1: took over from cluster x', created='2026-11-25T10:00:00Z')]
        self.assertEqual(self.gate(beats(635, 17) + took, []), 'stale')  # 85 min: held-but-stuck, not stalled
        self.assertEqual(self.gate(beats(705, 3, first_id=10) + took, []), 'fresh')  # 11:45-11:55 only


if __name__ == '__main__':
    unittest.main()
