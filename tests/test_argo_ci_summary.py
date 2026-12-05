"""sum_summary (github.sh) decides the Summary Status, argo-ci/all: the one
Status that gates a merge. These tests feed it a commit's Statuses and a run
outcome and check the state and message it prints. The wording is matched by
ci-rerun ("CI broke", "Stopped before"), so these pin it."""
import json
import subprocess
import sys
import unittest
from pathlib import Path

import yaml

ENGINE = Path(__file__).resolve().parents[1] / 'engine'
FUNC = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']['github.sh']
RUN_LINK = 'https://argo/run-1'
PARENT_LINK = 'https://argo/parent'


def status(name, state, description='', link=RUN_LINK):
    return {'context': f'argo-ci/{name}', 'state': state, 'description': description, 'target_url': link}


def summary(statuses, run='Succeeded', parent='', broke='CI broke: see the run', raw=None):
    # Only sum_summary is run: the function is cut out of github.sh so the test
    # needs no GitHub App, token or network. raw: text fed in as is, in place
    # of the Statuses as JSON (what a failed or cut-off read leaves).
    start = FUNC.index('sum_summary() {')
    end = FUNC.index('\n}\n', start) + 3
    out = subprocess.run(
        ['sh', '-c', FUNC[start:end] + '\nsum_summary "$1" "$2" "$3"', 'sh', run, parent, broke],
        input=json.dumps(statuses) if raw is None else raw, capture_output=True, text=True, check=True).stdout
    state, message = out.split('\n')[:2]
    return state, message


class SummaryTests(unittest.TestCase):
    def test_all_checks_passed(self):
        s = [status('setup', 'success'), status('a', 'success'), status('b', 'success')]
        self.assertEqual(summary(s), ('success', 'All 2 checks passed'))

    def test_no_checks_needed(self):
        self.assertEqual(summary([status('setup', 'success')]), ('success', 'No checks needed for this change'))

    def test_one_failed(self):
        s = [status('setup', 'success'), status('a', 'success'), status('b', 'failure')]
        self.assertEqual(summary(s), ('failure', 'Not passed: b'))

    def test_several_not_passed_are_listed_in_order(self):
        s = [status('a', 'failure'), status('b', 'pending'), status('c', 'success')]
        self.assertEqual(summary(s), ('failure', 'Not passed: a, b'))

    def test_run_not_succeeded_and_nothing_failed_is_ci_broke(self):
        s = [status('a', 'success')]
        self.assertEqual(summary(s, run='Failed', broke='CI broke at clone: x'), ('error', 'CI broke at clone: x'))

    def test_run_not_succeeded_but_a_check_failed_stays_a_failure(self):
        s = [status('a', 'failure')]
        self.assertEqual(summary(s, run='Failed', broke='CI broke at clone: x'), ('failure', 'Not passed: a'))

    def test_earlier_ci_broke_status_is_carried_with_prefix_removed(self):
        s = [status('a', 'error', 'Did not finish. CI broke at clone: x')]
        self.assertEqual(summary(s), ('error', 'CI broke at clone: x'))

    def test_earlier_stopped_before_status_is_carried(self):
        s = [status('a', 'error', 'Stopped before it finished (newer commit, or cleared as hung)')]
        self.assertEqual(summary(s), ('error', 'Stopped before it finished (newer commit, or cleared as hung)'))

    def test_other_error_is_not_ci_broke(self):
        s = [status('a', 'error', 'superseded by abc')]
        self.assertEqual(summary(s), ('failure', 'Not passed: a'))

    def test_vm_run_parent_check_still_pending_is_ci_broke(self):
        s = [status('a', 'success'), status('b', 'pending', link=PARENT_LINK)]
        self.assertEqual(summary(s, parent=PARENT_LINK),
                         ('error', "CI broke in the plain checks' run: b never reported"))

    def test_parent_check_of_another_link_is_not_counted_as_left(self):
        s = [status('a', 'success'), status('b', 'pending', link='https://argo/other')]
        self.assertEqual(summary(s, parent=PARENT_LINK), ('failure', 'Not passed: b'))

    def test_message_is_cut_to_140_characters(self):
        state, message = summary([status('a', 'success')], run='Error', broke='x' * 200)
        self.assertEqual((state, len(message)), ('error', 140))


UNREADABLE = ('error', "CI broke: couldn't read the Check Statuses")


class UnreadableStatusesTests(unittest.TestCase):
    """#275: Statuses that could not be read are never a pass. Before, an
    empty read summed to "All  checks passed", a green argo-ci/all."""

    def test_nothing_read_is_ci_broke(self):
        self.assertEqual(summary(None, raw=''), UNREADABLE)

    def test_not_json_is_ci_broke(self):
        self.assertEqual(summary(None, raw='<html>502 Bad Gateway</html>'), UNREADABLE)

    def test_cut_off_json_is_ci_broke(self):
        self.assertEqual(summary(None, raw='[{"context": "argo-ci/a", "state": "succ'), UNREADABLE)

    def test_an_error_answer_instead_of_a_list_is_ci_broke(self):
        self.assertEqual(summary(None, raw='{"message": "Bad credentials"}'), UNREADABLE)

    def test_a_list_of_things_that_are_not_statuses_is_ci_broke(self):
        self.assertEqual(summary(None, raw='[1, "a"]'), UNREADABLE)

    def test_two_lists_back_to_back_is_ci_broke(self):
        self.assertEqual(summary(None, raw='[]\n[]'), UNREADABLE)

    def test_unreadable_is_ci_broke_whatever_the_run(self):
        self.assertEqual(summary(None, raw='', run='Failed', broke='CI broke at clone: x'), UNREADABLE)

    def test_a_valid_empty_list_still_needs_no_checks(self):
        self.assertEqual(summary([]), ('success', 'No checks needed for this change'))


class FinishUnreadableTests(unittest.TestCase):
    """The real finish script of ci-report's github template, with GitHub
    faked (test_ci_record_events.run_github): a status read that fails or
    hands back junk posts argo-ci/all as CI broke, never green, and fails the
    step so Argo tries it again."""

    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from test_ci_record_events import Receiver, pending, run_github
        self.rx = Receiver()
        self.addCleanup(self.rx.close)
        self.pending, self.run_github = pending, run_github

    def finish(self, **kw):
        return self.run_github(self.rx.url, 'finish', run='Succeeded', **kw)

    def assert_ci_broke(self, r, lines):
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertEqual([ln for ln in lines if '|argo-ci/all|' in ln],
                         ["error|argo-ci/all|CI broke: couldn't read the Check Statuses"])
        self.assertIn("can't read the Check Statuses", r.stderr)

    def test_a_failed_read_posts_ci_broke_not_a_pass(self):
        r, lines, _ = self.finish(statuses_fail=True)
        self.assert_ci_broke(r, lines)

    def test_a_read_that_is_not_json_posts_ci_broke(self):
        r, lines, _ = self.finish(statuses_raw='<html>502 Bad Gateway</html>')
        self.assert_ci_broke(r, lines)

    def test_a_read_that_is_an_error_answer_posts_ci_broke(self):
        r, lines, _ = self.finish(statuses_raw='{"message": "Bad credentials"}')
        self.assert_ci_broke(r, lines)

    def test_a_run_that_handed_its_vm_checks_on_leaves_argo_ci_all_to_the_vm_run(self):
        r, lines, _ = self.finish(statuses_fail=True, handoff='ci-run-1-vm')
        self.assertNotEqual(r.returncode, 0, r.stderr)
        self.assertEqual([ln for ln in lines if '|argo-ci/all|' in ln], [])

    def test_a_valid_empty_history_still_needs_no_checks(self):
        r, lines, _ = self.finish(statuses=[])
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('success|argo-ci/all|No checks needed for this change', lines)

    def test_valid_passed_checks_still_pass(self):
        done = self.pending('lint', 'unit', 'setup')
        for s in done:
            s['state'] = 'success'
        r, lines, _ = self.finish(statuses=done)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('success|argo-ci/all|All 2 checks passed', lines)

    def test_a_valid_failed_check_still_fails(self):
        done = self.pending('lint', 'setup')
        done[0]['state'] = 'failure'
        done[1]['state'] = 'success'
        r, lines, _ = self.finish(statuses=done)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('failure|argo-ci/all|Not passed: lint', lines)



PULLHOST1 = 'argo-ci-pull-host-1[bot]'
CI = 'ci-app[bot]'


def func(name, stdin, *args):
    """Runs one function cut out of github.sh, as summary() does."""
    start = FUNC.index(name + '() {')
    end = FUNC.index('\n}\n', start) + 3
    return subprocess.run(['sh', '-c', FUNC[start:end] + f'\n{name} "$@"', 'sh', *args],
                          input=json.dumps(stdin), capture_output=True, text=True, check=True).stdout


def st(id_, context, description, login, state='pending', link=''):
    return {'id': id_, 'context': f'argo-ci/{context}', 'state': state, 'description': description,
            'creator': {'login': login}, 'target_url': link}


class Pullhost1OwnerTests(unittest.TestCase):
    """route_owner: who owns a commit under pull-host-1's direct route, by the
    read-back rule of owner/pull-host-runner docs/primary-ci.md. Statuses
    come newest first, as ci_statuses gives them."""

    def owner(self, statuses):
        return func('route_owner', statuses).strip()

    def test_no_claim_is_nobody(self):
        self.assertEqual(self.owner([]), '')
        self.assertEqual(self.owner([st(5, 'all', 'Queued', CI)]), '')

    def test_pullhost1_claim_beats_the_clusters_queued(self):
        self.assertEqual(self.owner([st(6, 'all', 'Queued', CI), st(5, 'all', 'pull-host-1: claimed 09:41:07Z', PULLHOST1)]), 'pull-host-1')
        self.assertEqual(self.owner([st(6, 'all', 'pull-host-1: claimed 09:41:07Z', PULLHOST1), st(5, 'all', 'Queued', CI)]), 'pull-host-1')

    def test_the_lowest_claim_wins_and_heartbeats_do_not_move_it(self):
        self.assertEqual(self.owner([st(9, 'all', 'pull-host-1: claimed 10:01:00Z', PULLHOST1),
                                     st(7, 'all', 'other: claimed 09:41:08Z', 'x'),
                                     st(5, 'all', 'pull-host-1: claimed 09:41:07Z', PULLHOST1)]), 'pull-host-1')

    def test_a_takeover_wins_over_older_and_newer_pullhost1_claims(self):
        self.assertEqual(self.owner([st(9, 'all', 'pull-host-1: claimed 10:21:00Z', PULLHOST1),
                                     st(7, 'all', 'cluster: took over from pull-host-1 10:20:00Z', CI),
                                     st(5, 'all', 'pull-host-1: claimed 09:41:07Z', PULLHOST1)]), 'cluster')

    def test_the_clusters_claim_counts_like_pullhost1s(self):
        self.assertEqual(self.owner([st(6, 'all', 'pull-host-1: claimed 09:41:08Z', PULLHOST1),
                                     st(5, 'all', 'cluster: claimed 09:41:07Z', CI)]), 'cluster')
        self.assertEqual(self.owner([st(6, 'all', 'cluster: claimed 09:41:08Z', CI),
                                     st(5, 'all', 'pull-host-1: claimed 09:41:07Z', PULLHOST1)]), 'pull-host-1')

    def test_a_name_is_everything_before_the_first_colon_space_as_pullhost1_cuts_it(self):
        self.assertEqual(self.owner([st(5, 'all', 'pull host 2: claimed 09:41:07Z', PULLHOST1)]), 'pull host 2')

    def test_only_argo_ci_all_carries_a_claim(self):
        self.assertEqual(self.owner([st(5, 'check', 'pull-host-1: claimed 09:41:07Z', PULLHOST1)]), '')


class Pullhost1PutbackTests(unittest.TestCase):
    """route_putback: after a takeover, the cluster run's own results to post
    again over pull-host-1 results that landed after the takeover."""
    RUN = 'https://argo/run-1'

    def putback(self, statuses, mine, *all_):
        out = func('route_putback', statuses, PULLHOST1, json.dumps(mine), *all_)
        return [json.loads(line) for line in out.splitlines()]

    def test_nothing_without_a_takeover(self):
        mine = [st(8, 'a', 'Failed', CI, 'failure', self.RUN)]
        both = [st(9, 'a', 'pull-host-1: passed in 1m', PULLHOST1, 'success')] + mine
        self.assertEqual(self.putback(both, mine), [])

    def test_a_pullhost1_result_after_the_takeover_gets_ours_again(self):
        mine = [st(8, 'a', 'Failed', CI, 'failure', self.RUN), st(6, 'b', 'Passed', CI, 'success', self.RUN)]
        both = [st(10, 'a', 'pull-host-1: passed in 1m', PULLHOST1, 'success'), mine[0],
                st(7, 'all', 'cluster: took over from pull-host-1 10:20:00Z', CI), mine[1],
                st(4, 'b', 'pull-host-1: passed in 2m', PULLHOST1, 'success')]
        self.assertEqual(self.putback(both, mine), [mine[0]])

    def test_a_check_ours_has_no_result_for_is_left(self):
        mine = []
        both = [st(10, 'c', 'pull-host-1: passed in 1m', PULLHOST1, 'success'),
                st(7, 'all', 'cluster: took over from pull-host-1 10:20:00Z', CI)]
        self.assertEqual(self.putback(both, mine), [])

    # github-poller's late put-back (finding F3): after the final argo-ci/all,
    # with "all", a late pull-host-1 argo-ci/all gets the cluster's final back too,
    # after the Checks. ci-report's call, before its final, leaves it out.
    def test_with_all_a_late_pullhost1_argo_ci_all_gets_our_final_back_last(self):
        final = st(11, 'all', '2 of 2 checks passed', CI, 'success', self.RUN)
        mine = [final, st(8, 'a', 'Passed', CI, 'success', self.RUN)]
        both = [st(13, 'all', 'pull-host-1: claimed 10:01:00Z', PULLHOST1), st(12, 'a', 'pull-host-1: running', PULLHOST1),
                final, mine[1], st(7, 'all', 'cluster: took over from pull-host-1 10:20:00Z', CI),
                st(5, 'all', 'pull-host-1: claimed 10:00:00Z', PULLHOST1)]
        self.assertEqual(self.putback(both, mine, 'all'), [mine[1], final])
        self.assertEqual(self.putback(both, mine), [mine[1]])

    def test_with_all_nothing_when_ours_is_newest(self):
        final = st(11, 'all', '2 of 2 checks passed', CI, 'success', self.RUN)
        both = [final, st(7, 'all', 'cluster: took over from pull-host-1 10:20:00Z', CI),
                st(5, 'all', 'pull-host-1: claimed 10:00:00Z', PULLHOST1)]
        self.assertEqual(self.putback(both, [final], 'all'), [])


if __name__ == '__main__':
    unittest.main()


# --- The `Argo CI` check run (check_run_body, post_check_run in record.sh) ---

import http.server
import os
import tempfile
import threading

RECORD = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']['record.sh']
NOW = 1_800_000_100  # epoch seconds, fixed so durations are exact


def _cut(name):
    start = RECORD.index(f'{name}() {{')
    end = RECORD.index('\n}\n', start) + 3
    return RECORD[start:end]


def _iso(epoch):
    import datetime
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def entry(check, state, **kw):
    e = {'check': check, 'name': None, 'looks_for': None, 'plain': None, 'band': None, 'state': state,
         'ring': '_org', 'lane': 'plain', 'host': None, 'report_only': False, 'reason': {'code': None, 'text': None},
         'queued_at': None, 'started_at': None, 'finished_at': None, 'time_to_start_seconds': None}
    e.update(kw)
    return e


def answer(entries, **kw):
    counting = [{'check': e['check'], 'state': e['state']} for e in entries
                if e['state'] in ('Queued', 'Running', 'Failed', 'Broke', 'Not Offered') and not e['report_only']]
    a = {'repo': 'o/r', 'pr': 7, 'head': 'abc123', 'title': 'Fix the login page', 'merge_gate': {'passed': not counting, 'counting': counting},
         'time_to_feedback_seconds': None, 'entries': entries}
    a.update(kw)
    return a


def run_body(a, link=''):
    out = subprocess.run(['sh', '-c', _cut('check_run_body') + f'\ncheck_run_body "$1" {NOW}', 'sh', link],
                         input=json.dumps(a), capture_output=True, text=True, check=True).stdout.strip()
    return json.loads(out) if out else None


class CheckRunBodyTests(unittest.TestCase):
    def test_title_counts_ran_queued_and_skipped(self):
        a = answer([entry('a', 'Passed'), entry('b', 'Failed'), entry('c', 'Queued', queued_at=_iso(NOW - 90)),
                    entry('d', 'Skipped')])
        self.assertEqual(run_body(a)['output']['title'], '2 of 4 ran · 1 queued · 1 skipped')

    def test_open_head_is_in_progress_without_conclusion(self):
        b = run_body(answer([entry('a', 'Running', started_at=_iso(NOW - 30))]))
        self.assertEqual(b['status'], 'in_progress')
        self.assertNotIn('conclusion', b)
        self.assertIn('Running 30s on the cluster', b['output']['summary'])

    def test_finished_head_concludes_from_merge_gate(self):
        ok = run_body(answer([entry('a', 'Passed')]))
        bad = run_body(answer([entry('a', 'Failed')]))
        self.assertEqual((ok['status'], ok['conclusion']), ('completed', 'success'))
        self.assertEqual((bad['status'], bad['conclusion']), ('completed', 'failure'))

    def test_summary_rows_use_the_words_and_the_reason(self):
        b = run_body(answer([entry('secret-scan', 'Queued', name='Secret scan', queued_at=_iso(NOW - 125),
                                   reason={'code': 'no_run_slot', 'text': None})]))
        s = b['output']['summary']
        self.assertIn('Secret scan (`secret-scan`)', s)
        self.assertIn('Queued 2m 5s on the cluster: waiting for a free run slot', s)
        self.assertIn('**Fix the login page**', s)
        self.assertIn('**Not mergeable yet.** Still counting: secret-scan (queued).', s)

    def test_details_url_only_with_a_link(self):
        a = answer([entry('a', 'Passed')])
        self.assertNotIn('details_url', run_body(a))
        self.assertEqual(run_body(a, 'https://ci/o/r/7')['details_url'], 'https://ci/o/r/7')

    def test_head_without_entries_gives_no_body(self):
        self.assertIsNone(run_body(answer([], merge_gate=None)))

    def test_names_the_head_and_pull_request(self):
        b = run_body(answer([entry('a', 'Passed')]))
        self.assertEqual((b['name'], b['head_sha'], b['external_id']), ('Argo CI', 'abc123', 'o/r#7'))


class _Entries(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = self.server.reply
        if body is None:
            self.send_response(503)
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, *a):
        pass


class PostCheckRunTests(unittest.TestCase):
    def setUp(self):
        self.srv = http.server.HTTPServer(('127.0.0.1', 0), _Entries)
        self.srv.reply = answer([entry('a', 'Passed')])
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def post(self, existing=None, record_send='1', url=None, perms=None):
        calls = Path(self.tmp.name) / 'calls'
        calls.write_text('')
        old = json.dumps({'check_runs': [existing]} if existing else {'check_runs': []})
        fake = f'''gh_api() {{
  echo "$1 $2" >>{calls}
  case "$1" in GET) printf '%s' '{old}' ;; *) printf '%s' "$3" >{calls}.body ;; esac
}}
'''
        if perms is not None:
            pf = Path(self.tmp.name) / 'perms'
            pf.write_text(json.dumps(perms))
            fake += f'gh_perms_file() {{ printf %s {pf}; }}\n'
        env = dict(os.environ, RECORD_SEND=record_send, RECORD_URL=url or f'http://127.0.0.1:{self.srv.server_port}')
        r = subprocess.run(['sh', '-c', fake + _cut('check_run_body') + _cut('post_check_run') + '\npost_check_run o/r 7 abc123'],
                           env=env, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        lines = [ln.split(' ')[0] for ln in calls.read_text().splitlines()]
        return lines, r.stderr

    def current(self):
        return run_body(self.srv.reply)

    def test_posts_when_there_is_none(self):
        self.assertEqual(self.post()[0], ['GET', 'POST'])

    def test_updates_when_changed(self):
        old = dict(self.current(), id=99, status='in_progress')
        self.assertEqual(self.post(old)[0], ['GET', 'PATCH'])

    def test_does_nothing_when_unchanged(self):
        self.assertEqual(self.post(dict(self.current(), id=99))[0], ['GET'])

    def test_record_send_off_does_nothing(self):
        self.assertEqual(self.post(record_send='')[0], [])

    def test_run_record_down_posts_nothing_and_says_why(self):
        self.srv.reply = None
        lines, err = self.post()
        self.assertEqual(lines, [])
        self.assertIn("can't read the Run Record", err)

    def test_no_entries_posts_nothing(self):
        self.srv.reply = answer([], merge_gate=None)
        self.assertEqual(self.post()[0], [])

    def test_an_app_without_checks_write_is_not_asked(self):
        lines, err = self.post(perms={'statuses': 'write', 'checks': 'read'})
        self.assertEqual(lines, [])
        self.assertIn('no Checks: write on o/r', err)

    def test_an_app_with_checks_write_posts(self):
        self.assertEqual(self.post(perms={'statuses': 'write', 'checks': 'write'})[0], ['GET', 'POST'])
