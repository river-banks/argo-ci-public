"""github.sh's flake quarantine: flaky_update (entry, exit, deadline) and the report side (flaky_in, flaky_note, flaky_msg)."""
from pathlib import Path
import json
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'engine/scripts.yaml'
LIB = yaml.safe_load(SCRIPTS.read_text())['data']['github.sh']

DAY = 86400
T0 = 1_800_000_000          # an arbitrary "now"


def iso(epoch):
    return subprocess.run(['date', '-u', '-d', f'@{epoch}', '+%Y-%m-%dT%H:%M:%SZ'],
                          capture_output=True, text=True, check=True).stdout.strip()


def sh(code, **env):
    return subprocess.run(['sh', '-c', LIB + '\n' + code], capture_output=True, text=True,
                          env={'PATH': '/usr/bin:/bin', **env})


_id = [0]


def st(state, ctx='argo-ci/lint', at=T0, desc=''):
    _id[0] += 1
    return {'id': _id[0], 'state': state, 'context': ctx, 'description': desc, 'created_at': iso(at)}


def flip(ctx='argo-ci/lint', at=T0):
    """A commit's statuses (newest first): failed, then a re-run passed."""
    a = st('failure', ctx, at - 60)
    b = st('pending', ctx, at - 30)
    c = st('success', ctx, at)
    return [c, b, a]    # ids rise with time


def clean(ctx='argo-ci/lint', at=T0):
    p = st('pending', ctx, at - 30)
    return [st('success', ctx, at), p]


def update(ledger, sha, statuses, now=T0, repo='o/app', **env):
    r = sh(f"flaky_update '{json.dumps(ledger)}' {repo} {sha} '{json.dumps(statuses)}' {now}", **env)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def sha(n):
    return f'{n:07x}' + 'a' * 33


KEY = 'o.app.lint'


class Entry(unittest.TestCase):
    def test_three_flips_on_three_commits_put_a_check_in(self):
        led = {}
        led = update(led, sha(1), flip(), T0)
        self.assertEqual((led[KEY]['state'], len(led[KEY]['flips'])), ('watch', 1))
        led = update(led, sha(2), flip(), T0 + DAY)
        self.assertEqual(led[KEY]['state'], 'watch')
        led = update(led, sha(3), flip(), T0 + 2 * DAY)
        e = led[KEY]
        self.assertEqual((e['state'], e['clean'], e['since'], e['until']), ('in', 0, T0 + 2 * DAY, T0 + 16 * DAY))

    def test_the_same_commit_counts_once_however_often_it_is_read(self):
        led = {}
        for _ in range(5):
            led = update(led, sha(1), flip(), T0)
        self.assertEqual((led[KEY]['state'], len(led[KEY]['flips'])), ('watch', 1))

    def test_flips_older_than_the_window_are_forgotten(self):
        led = update({}, sha(1), flip(at=T0), T0)
        led = update(led, sha(2), flip(at=T0 + 2 * DAY), T0 + 2 * DAY)
        led = update(led, sha(3), flip(at=T0 + 8 * DAY), T0 + 8 * DAY)   # sha 1 is 8 days old
        self.assertEqual(led[KEY]['state'], 'watch')
        self.assertEqual(sorted(f['sha'] for f in led[KEY]['flips']), [sha(2)[:7], sha(3)[:7]])

    def test_a_watch_entry_with_no_flips_left_is_dropped(self):
        led = update({}, sha(1), flip(), T0)
        self.assertEqual(update(led, sha(9), [], T0 + 8 * DAY), {})

    def test_a_plain_failure_or_pass_is_not_a_flip(self):
        self.assertEqual(update({}, sha(1), [st('failure')]), {})
        self.assertEqual(update({}, sha(1), clean()), {})

    def test_pending_and_error_are_not_looked_at(self):
        f = flip()
        self.assertEqual(update({}, sha(1), [st('pending', at=T0 + 5)] + f), {})
        self.assertEqual(update({}, sha(1), [st('error', at=T0 + 6)] + f), {})

    def test_argo_ci_all_and_setup_never_count(self):
        self.assertEqual(update({}, sha(1), flip('argo-ci/all') + flip('argo-ci/setup') + flip('argo-ci/fast')), {})

    def test_a_check_is_kept_apart_per_repo(self):
        led = update({}, sha(1), flip(), repo='o/app')
        led = update(led, sha(1), flip(), repo='o/other')
        self.assertEqual(sorted(led), ['o.app.lint', 'o.other.lint'])

    def test_thresholds_can_be_set(self):
        led = update({}, sha(1), flip(), FLAKY_FLIPS='1')
        self.assertEqual(led[KEY]['state'], 'in')


def listed(**kw):
    e = {'state': 'in', 'flips': [], 'since': T0, 'until': T0 + 14 * DAY, 'clean': 0, 'seen': {}}
    e.update(kw)
    return {KEY: e}


class Exit(unittest.TestCase):
    def test_clean_commits_count_and_five_take_it_out(self):
        led = listed()
        for i in range(1, 5):
            led = update(led, sha(i), clean(), T0 + i * 3600)
            self.assertEqual((led[KEY]['state'], led[KEY]['clean']), ('in', i))
        led = update(led, sha(5), clean(), T0 + 5 * 3600)
        self.assertEqual(led[KEY]['state'], 'out')
        self.assertEqual(led[KEY]['why'], 'clean')
        self.assertEqual(led[KEY]['drop_at'], T0 + 5 * 3600 + DAY)

    def test_a_later_failure_on_a_counted_commit_resets_the_count(self):
        led = update(listed(), sha(1), clean())
        self.assertEqual(led[KEY]['clean'], 1)
        base = clean()
        led = update(led, sha(1), [st('failure', at=T0 + 60)] + base)
        self.assertEqual(led[KEY]['clean'], 0)

    def test_a_pass_that_follows_is_not_counted_twice_for_one_commit(self):
        led = update(listed(), sha(1), clean())
        base = clean()
        bad = st('failure', at=T0 + 60)
        led = update(led, sha(1), [st('success', at=T0 + 120), bad] + base)
        self.assertEqual(led[KEY]['clean'], 1)

    def test_results_from_before_entry_do_not_count(self):
        led = update(listed(clean=2), sha(1), clean(at=T0 - 60))
        self.assertEqual(led[KEY]['clean'], 2)

    def test_a_flip_nor_resets(self):
        led = update(listed(clean=2), sha(1), flip())
        self.assertEqual(led[KEY]['clean'], 2)

    def test_a_commit_that_ends_failed_resets_the_count(self):
        led = update(listed(clean=3), sha(1), [st('failure')])
        self.assertEqual(led[KEY]['clean'], 0)

    def test_a_quarantined_failure_posted_as_success_still_counts_as_a_failure(self):
        shown = [st('success', desc='Flaky (quarantined), failed (exit 1): x [flaky list: 3/5 clean runs, ends 2027-01-01]')]
        self.assertEqual(update(listed(clean=3), sha(1), shown)['o.app.lint']['clean'], 0)

    def test_the_same_commit_counts_once(self):
        led = listed()
        for _ in range(3):
            led = update(led, sha(1), clean())
        self.assertEqual(led[KEY]['clean'], 1)

    def test_the_deadline_takes_it_out_whatever_the_count(self):
        led = update(listed(clean=4), sha(9), [], T0 + 14 * DAY)
        e = led[KEY]
        self.assertEqual((e['state'], e['why']), ('out', 'deadline'))
        self.assertEqual(e['drop_at'], T0 + 21 * DAY)

    def test_before_the_deadline_it_stays(self):
        self.assertEqual(update(listed(clean=4), sha(9), [], T0 + 14 * DAY - 1)[KEY]['state'], 'in')

    def test_after_a_deadline_exit_it_cannot_come_back_until_the_block_ends(self):
        led = update(listed(), sha(9), [], T0 + 14 * DAY)
        for i in range(3):
            led = update(led, sha(10 + i), flip(at=T0 + 15 * DAY), T0 + 15 * DAY)
        self.assertEqual(led[KEY]['state'], 'out')
        led = update(led, sha(20), [], T0 + 21 * DAY)
        self.assertEqual(led, {})
        for i in range(3):
            led = update(led, sha(30 + i), flip(at=T0 + 22 * DAY), T0 + 22 * DAY)
        self.assertEqual(led[KEY]['state'], 'in')

    def test_a_clean_exit_note_goes_after_a_day(self):
        led = update(listed(clean=5), sha(1), [], T0)
        self.assertEqual(led[KEY]['state'], 'out')
        self.assertEqual(update(led, sha(1), [], T0 + DAY), {})


class Report(unittest.TestCase):
    def run_sh(self, ledger, code, now=T0 + DAY):
        with tempfile.TemporaryDirectory() as d:
            for k, v in ledger.items():
                (Path(d) / k).write_text(json.dumps(v))
            return sh(code.replace('NOW', str(now)), FLAKY_DIR=d)

    def test_in_while_listed_and_before_the_deadline(self):
        self.assertEqual(self.run_sh(listed(), 'flaky_in o/app lint NOW').returncode, 0)
        self.assertNotEqual(self.run_sh(listed(), 'flaky_in o/app lint NOW', now=T0 + 14 * DAY).returncode, 0)
        self.assertNotEqual(self.run_sh({}, 'flaky_in o/app lint NOW').returncode, 0)
        self.assertNotEqual(self.run_sh({KEY: {'state': 'watch', 'flips': []}}, 'flaky_in o/app lint NOW').returncode, 0)
        self.assertNotEqual(self.run_sh(listed(), 'flaky_in o/app other NOW').returncode, 0)

    def test_no_list_at_all_is_not_in(self):
        r = sh('flaky_in o/app lint', FLAKY_DIR='/nonexistent')
        self.assertNotEqual(r.returncode, 0)

    def test_note_says_where_it_stands(self):
        r = self.run_sh(listed(clean=2), 'flaky_note o/app lint NOW')
        self.assertEqual(r.stdout.strip(), 'flaky list: 2/5 clean runs, ends 2027-01-29')
        out = {KEY: {'state': 'out', 'why': 'clean', 'clean': 5, 'at': T0, 'drop_at': T0 + DAY}}
        self.assertEqual(self.run_sh(out, 'flaky_note o/app lint NOW').stdout.strip(), 'left the flaky list after 5 clean runs')
        late = {KEY: {'state': 'out', 'why': 'deadline', 'at': T0, 'drop_at': T0 + 7 * DAY}}
        self.assertEqual(self.run_sh(late, 'flaky_note o/app lint NOW').stdout.strip(),
                         'flaky deadline passed: fix it, it blocks again')
        self.assertEqual(self.run_sh(listed(), 'flaky_note o/app lint NOW', now=T0 + 15 * DAY).stdout.strip(),
                         'flaky deadline passed: fix it, it blocks again')
        r = self.run_sh({KEY: {'state': 'watch', 'flips': []}}, 'flaky_note o/app lint NOW')
        self.assertEqual((r.returncode != 0, r.stdout), (True, ''))

    def test_msg_keeps_the_note_whole_and_fits_140(self):
        long = 'Failed (exit 1): ' + 'x' * 200
        out = self.run_sh(listed(clean=1), f"flaky_msg o/app lint '{long}'").stdout.rstrip('\n')
        self.assertLessEqual(len(out), 140)
        self.assertTrue(out.endswith('[flaky list: 1/5 clean runs, ends 2027-01-29]'), out)
        self.assertEqual(self.run_sh({}, "flaky_msg o/app lint 'Passed'").stdout.rstrip('\n'), 'Passed')


if __name__ == '__main__':
    unittest.main()
