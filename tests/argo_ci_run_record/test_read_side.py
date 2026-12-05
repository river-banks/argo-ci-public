"""The Run Record's read side over HTTP, against a real Postgres: Merge Gate answer, Time to Feedback."""
from support import ServiceTest, event

REPO, PR = 'octo-org/octo-repo', 7


REASON = {'skipped': 'no_changed_file', 'not_offered': 'fork_pr', 'stopped': 'newer_commit'}


def ending(check, state, at='2026-11-06T10:00:00Z'):
    """The event the Engine sends for a Check that ends Skipped, Not Offered or Stopped."""
    return event(state, check=check, at=at, reason_code=REASON[state])


class MergeGateTests(ServiceTest):
    def gate(self):
        return self.head()['merge_gate']

    def test_every_check_state_counts_or_not_as_the_glossary_says(self):
        cases = {
            'queued': ([event('queued')], True),
            'running': ([event('running')], True),
            'failed enforced': ([event('failed')], True),
            'broke': ([event('broke')], True),
            'not offered': (None, True, 'not_offered'),
            'passed': ([event('passed')], False),
            'report only': ([event('failed', report_only=True)], False),
            'skipped': (None, False, 'skipped'),
            'stopped': (None, False, 'stopped'),
        }
        for name, (events, counts, *seeded) in cases.items():
            with self.subTest(name):
                self.setUp()
                if events:
                    self.send(*events)
                else:
                    self.send(ending('lint', seeded[0]))
                gate = self.gate()
                self.assertEqual((gate['passed'], len(gate['counting'])), (not counts, int(counts)), gate)

    def test_a_flaky_failure_is_sent_as_report_only_and_does_not_count(self):
        self.send(event('failed', check='flaky-one', report_only=True, reason_text='on the Flaky list'),
                  event('passed', check='lint'))
        self.assertEqual(self.gate(), {'passed': True, 'counting': []})

    def test_the_answer_names_each_counting_check_and_its_state(self):
        self.send(event('passed', check='a'), event('running', check='b'), event('failed', check='c'),
                  event('broke', check='d'), event('failed', check='e', report_only=True))
        self.send(ending('f', 'not_offered'))
        gate = self.gate()
        self.assertFalse(gate['passed'])
        self.assertEqual(gate['counting'], [{'check': 'b', 'state': 'Running'}, {'check': 'c', 'state': 'Failed'},
                                            {'check': 'd', 'state': 'Broke'}, {'check': 'f', 'state': 'Not Offered'}])

    def test_a_rerun_counts_again_until_it_passes(self):
        self.send(event('failed', at='2026-11-06T10:05:00Z'))
        self.assertFalse(self.gate()['passed'])
        self.send(event('queued', attempt=2, at='2026-11-06T10:06:00Z'))
        self.assertEqual(self.gate()['counting'], [{'check': 'lint', 'state': 'Queued'}])
        self.send(event('passed', attempt=2, at='2026-11-06T10:08:00Z'))
        self.assertTrue(self.gate()['passed'])

    def test_a_head_with_no_entries_has_no_answer_rather_than_a_pass(self):
        self.assertIsNone(self.gate())

    def test_the_other_state_names_read_back_as_the_glossary_spells_them(self):
        self.send(ending('a', 'skipped'))
        self.send(ending('b', 'stopped'))
        self.send(ending('c', 'not_offered'))
        self.assertEqual([e['state'] for e in self.head()['entries']], ['Skipped', 'Stopped', 'Not Offered'])


class TimeToFeedbackTests(ServiceTest):
    def ttf(self, **kw):
        return self.head(**kw)['time_to_feedback_seconds']

    def test_it_is_seen_to_the_last_result_once_nothing_is_queued_or_running(self):
        self.send(event('queued', seen='2026-11-06T10:00:00Z', at='2026-11-06T10:00:30Z'),
                  event('running', at='2026-11-06T10:01:00Z'),
                  event('passed', at='2026-11-06T10:05:00Z'),
                  event('passed', check='unit', at='2026-11-06T10:07:30Z'))
        self.assertEqual(self.ttf(), 450)

    def test_it_is_not_known_while_a_check_is_queued_or_running(self):
        self.send(event('passed', seen='2026-11-06T10:00:00Z', at='2026-11-06T10:05:00Z'),
                  event('queued', check='unit', at='2026-11-06T10:00:30Z'))
        self.assertIsNone(self.ttf())
        self.send(event('running', check='unit', at='2026-11-06T10:06:00Z'))
        self.assertIsNone(self.ttf())

    def test_a_failed_or_broke_head_still_has_its_feedback_time(self):
        self.send(event('failed', seen='2026-11-06T10:00:00Z', at='2026-11-06T10:02:00Z'),
                  event('broke', check='unit', at='2026-11-06T10:03:00Z'))
        self.assertEqual(self.ttf(), 180)

    def test_it_is_not_known_without_seen_or_without_entries(self):
        self.assertIsNone(self.ttf())
        self.send(event('passed'))
        self.assertIsNone(self.ttf())

    def test_a_rerun_takes_it_away_until_the_rerun_finishes(self):
        self.send(event('failed', seen='2026-11-06T10:00:00Z', at='2026-11-06T10:02:00Z'))
        self.assertEqual(self.ttf(), 120)
        self.send(event('queued', attempt=2, at='2026-11-06T10:10:00Z'))
        self.assertIsNone(self.ttf())
        self.send(event('passed', attempt=2, at='2026-11-06T10:12:00Z'))
        self.assertEqual(self.ttf(), 720)

    def test_each_commit_has_its_own(self):
        other = 'b' * 40
        self.send(event('passed', seen='2026-11-06T10:00:00Z', at='2026-11-06T10:01:00Z'),
                  event('passed', head=other, run='run-2', seen='2026-11-06T11:00:00Z', at='2026-11-06T11:09:00Z'))
        self.assertEqual((self.ttf(), self.ttf(head=other)), (60, 540))

    def test_skipped_and_stopped_checks_do_not_hold_it_open(self):
        self.send(event('passed', seen='2026-11-06T10:00:00Z', at='2026-11-06T10:04:00Z'))
        self.send(ending('docs', 'skipped'))
        self.send(ending('old', 'stopped'))
        self.assertEqual(self.ttf(), 240)


BANDS = ('every repo', 'repos like this one', 'this repo only')
WORLD = '2026-11-06T10:00:00Z'


class BoardTests(ServiceTest):
    """GET /v1/board: the repo's open pull requests, each with the worst Check State per Band (Look C)."""

    def board(self, repo=REPO, days=3650):
        status, body = self.call('GET', f'/v1/board?repo={repo}&days={days}')
        self.assertEqual(status, 200, body)
        return body

    def cells(self, pr=PR, **kw):
        pulls = {p['pr']: p for p in self.board(**kw)['pulls']}
        return {band: (c['state'], c['count']) for band, c in pulls[pr]['bands'].items()}

    def test_the_worst_state_of_each_band_and_none_for_an_empty_band(self):
        self.send(event('passed', check='secret-scan', band=BANDS[0], seen=WORLD),
                  event('failed', check='checkov', band=BANDS[1]),
                  event('passed', check='kubeconform', band=BANDS[1]))
        self.assertEqual(self.board()['bands'], list(BANDS))
        self.assertEqual(self.cells(), {BANDS[0]: ('Passed', 1), BANDS[1]: ('Failed', 2), BANDS[2]: ('none', 0)})

    def test_states_rank_from_failed_down_to_skipped(self):
        order = [('failed', None), ('broke', None), ('not_offered', 'fork_pr'), ('queued', None), ('running', None),
                 ('stopped', 'hung'), ('passed', None), ('skipped', 'no_changed_file')]
        for worse, better in zip(order, order[1:]):
            with self.subTest(worse=worse[0], better=better[0]):
                self.setUp()
                self.send(*[event(t, check=t, band=BANDS[2], **({'reason_code': r} if r else {})) for t, r in (worse, better)])
                self.assertEqual(self.cells()[BANDS[2]][0], self.send_state(worse[0]))

    def send_state(self, state):
        return {'not_offered': 'Not Offered'}.get(state, state.capitalize())

    def test_a_band_of_only_report_only_failures_says_so(self):
        self.send(event('failed', check='a', band=BANDS[0], report_only=True), event('passed', check='b', band=BANDS[0]))
        cell = self.board()['pulls'][0]['bands'][BANDS[0]]
        self.assertEqual((cell['state'], cell['report_only']), ('Failed', True))
        self.send(event('failed', check='c', band=BANDS[0]))
        cell = self.board()['pulls'][0]['bands'][BANDS[0]]
        self.assertEqual((cell['state'], cell['report_only']), ('Failed', False))

    def test_only_the_latest_head_of_each_pull_request_is_drawn(self):
        newer = 'b' * 40
        self.send(event('failed', check='lint', band=BANDS[0], seen='2026-11-06T09:00:00Z', title='Old words'),
                  event('passed', check='lint', band=BANDS[0], head=newer, at='2026-11-06T11:00:00Z',
                        seen='2026-11-06T10:59:00Z', title='New words'))
        pulls = self.board()['pulls']
        self.assertEqual([(p['pr'], p['head'], p['title']) for p in pulls], [(PR, newer, 'New words')])
        self.assertEqual(self.cells()[BANDS[0]], ('Passed', 1))

    def test_the_newest_head_is_the_one_seen_last_even_if_an_older_head_ends_later(self):
        newer = 'b' * 40
        self.send(event('queued', check='lint', band=BANDS[0], seen='2026-11-06T09:00:00Z', at='2026-11-06T09:00:00Z'),
                  event('passed', check='lint', band=BANDS[0], head=newer, seen='2026-11-06T10:00:00Z', at='2026-11-06T10:05:00Z'),
                  event('stopped', check='lint', band=BANDS[0], reason_code='newer_commit', at='2026-11-06T12:00:00Z'))
        self.assertEqual([(p['head'], p['bands'][BANDS[0]]['state']) for p in self.board()['pulls']], [(newer, 'Passed')])

    def test_a_closed_pull_request_is_left_out_and_other_repos_are_not_mixed_in(self):
        self.send(event('passed', check='lint', band=BANDS[0]),
                  event('stopped', check='lint', pr=8, reason_code='pr_closed', band=BANDS[0]),
                  event('passed', check='lint', repo='octo-org/other', run='run-2', band=BANDS[0]))
        self.assertEqual([p['pr'] for p in self.board()['pulls']], [PR])

    def test_the_title_falls_back_to_the_git_title_and_pulls_are_newest_first(self):
        self.send(event('passed', check='lint', band=BANDS[0], git_title='Fix the thing', at='2026-11-06T10:00:00Z'),
                  event('passed', check='lint', pr=9, run='run-9', band=BANDS[0], title='Plain words', git_title='x', at='2026-11-06T12:00:00Z'))
        pulls = self.board()['pulls']
        self.assertEqual([(p['pr'], p['title']) for p in pulls], [(9, 'Plain words'), (PR, 'Fix the thing')])

    def test_an_entry_without_a_band_takes_its_ring_and_otherwise_is_unplaced(self):
        self.send(event('passed', check='a', ring='org'), event('failed', check='b'))
        pull = self.board()['pulls'][0]
        self.assertEqual(pull['bands'][BANDS[0]]['state'], 'Passed')
        self.assertEqual(pull['unplaced'], {'state': 'Failed', 'count': 1, 'report_only': False})

    def test_old_activity_falls_out_of_the_window_and_bad_questions_are_refused(self):
        self.send(event('passed', check='lint', band=BANDS[0]))
        self.assertEqual(self.board(days=1)['pulls'], [])
        self.assertEqual(self.call('GET', '/v1/board')[0], 400)
        self.assertEqual(self.call('GET', f'/v1/board?repo={REPO}&days=0')[0], 400)


def snapshot(repos, at='2026-11-08T07:00:00Z'):
    """A repos snapshot from {repo: its row}."""
    return {'at': at, 'repos': [dict(row, repo=name) for name, row in repos.items()]}


API = {'watched': True, 'types': ['go'], 'type_source': 'detected',
       'rings': {'org': ['secret-scan'], 'type': ['go-vet', 'go-test'], 'repo': []}}


class ReposTests(ServiceTest):
    """POST /v1/repos keeps one snapshot; GET /v1/repos joins it with each repo's last pull request."""

    def repos(self):
        status, body = self.call('GET', '/v1/repos')
        self.assertEqual(status, 200, body)
        return body

    def row(self, repo='octo-org/octo-repo'):
        return {r['repo']: r for r in self.repos()['repos']}[repo]

    def test_no_snapshot_yet_is_an_empty_table_not_an_error(self):
        self.assertEqual(self.repos(), {'taken_at': None, 'bands': list(BANDS), 'repos': [], 'unwatched': []})

    def test_a_repo_row_has_its_type_and_a_ring_cell_per_band_with_three_counts(self):
        self.send(event('passed', check='secret-scan', band=BANDS[0], ring='org'),
                  event('failed', check='go-vet', band=BANDS[1], report_only=True),
                  event('queued', check='go-test', band=BANDS[1]),
                  event('skipped', check='go-fmt', band=BANDS[1], reason_code='no_changed_file'))
        self.send_snapshot(snapshot({'octo-org/octo-repo': API}))
        row = self.row()
        self.assertEqual((row['types'], row['type_source']), (['go'], 'detected'))
        cells = row['cells']
        self.assertEqual(list(cells), list(BANDS))
        self.assertEqual(cells[BANDS[0]], {'applies': 1, 'ran': 1, 'report_only': 0, 'checks': ['secret-scan'], 'note': None})
        self.assertEqual((cells[BANDS[1]]['applies'], cells[BANDS[1]]['ran'], cells[BANDS[1]]['report_only']), (2, 1, 1))
        self.assertEqual((cells[BANDS[2]]['applies'], cells[BANDS[2]]['ran']), (0, 0))

    def test_a_ring_with_no_checks_is_none_and_a_repo_with_no_type_says_so(self):
        self.send_snapshot(snapshot({'octo-org/bare': {'watched': True, 'types': [], 'type_source': None,
                                                     'rings': {'org': ['secret-scan'], 'type': [], 'repo': []}}}))
        row = self.row('octo-org/bare')
        self.assertEqual(row['cells'][BANDS[1]]['note'], 'no type, none apply')
        self.assertIsNone(row['cells'][BANDS[0]]['note'])
        self.assertEqual(row['cells'][BANDS[0]]['ran'], 0)

    def test_the_counts_come_from_the_repos_last_pull_request_only(self):
        self.send(event('passed', check='secret-scan', band=BANDS[0], at='2026-11-05T10:00:00Z'),
                  event('passed', check='secret-scan', band=BANDS[0], pr=8, run='run-8', at='2026-11-06T10:00:00Z'),
                  event('passed', check='go-vet', band=BANDS[1], pr=8, run='run-8', at='2026-11-06T10:00:00Z'))
        self.send_snapshot(snapshot({'octo-org/octo-repo': API}))
        cells = self.row()['cells']
        self.assertEqual((cells[BANDS[0]]['ran'], cells[BANDS[1]]['ran']), (1, 1))

    def test_unwatched_repos_are_listed_apart_with_their_reason_and_no_cells(self):
        self.send_snapshot(snapshot({'octo-org/octo-repo': API,
                                     'octo-org/old': {'watched': False, 'reason': 'archived'},
                                     'octo-org/scratch': {'watched': False, 'reason': 'no_checks'}}))
        table = self.repos()
        self.assertEqual([r['repo'] for r in table['repos']], ['octo-org/octo-repo'])
        self.assertEqual(table['unwatched'], [{'repo': 'octo-org/old', 'reason': 'archived'},
                                              {'repo': 'octo-org/scratch', 'reason': 'no_checks'}])

    def test_a_second_snapshot_replaces_the_first_and_a_late_older_one_is_ignored(self):
        self.send_snapshot(snapshot({'octo-org/a': API, 'octo-org/b': API}))
        self.send_snapshot(snapshot({'octo-org/c': API}, at='2026-11-15T07:00:00Z'))
        self.assertEqual([r['repo'] for r in self.repos()['repos']], ['octo-org/c'])
        self.send_snapshot(snapshot({'octo-org/d': API}, at='2026-11-01T07:00:00Z'))
        table = self.repos()
        self.assertEqual(([r['repo'] for r in table['repos']], table['taken_at']), (['octo-org/c'], '2026-11-15T07:00:00Z'))

    def test_a_bad_snapshot_is_refused_and_changes_nothing(self):
        self.send_snapshot(snapshot({'octo-org/a': API}))
        bad = {
            'no repos': {'at': WORLD},
            'unwatched without a reason': snapshot({'octo-org/a': {'watched': False}}),
            'watched without rings': snapshot({'octo-org/a': {'watched': True, 'types': []}}),
            'unknown ring': snapshot({'octo-org/a': dict(API, rings={'galaxy': []})}),
            'unknown field': dict(snapshot({'octo-org/a': API}), extra=1),
            'repo twice': {'at': WORLD, 'repos': snapshot({'octo-org/a': API})['repos'] * 2},
            'not an object': [],
        }
        for name, body in bad.items():
            with self.subTest(name):
                status, answer = self.call('POST', '/v1/repos', body)
                self.assertEqual(status, 400, answer)
        self.assertEqual([r['repo'] for r in self.repos()['repos']], ['octo-org/a'])

    def send_snapshot(self, body):
        status, answer = self.call('POST', '/v1/repos', body)
        self.assertEqual(status, 200, answer)
