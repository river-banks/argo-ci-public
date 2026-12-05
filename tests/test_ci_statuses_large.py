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


if __name__ == '__main__':
    unittest.main()
