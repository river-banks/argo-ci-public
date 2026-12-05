"""The Run Record service's events endpoint and per-head read API, over HTTP, against a real Postgres."""
import threading
import unittest

from support import HEAD, ServiceTest, event


class StartupTests(ServiceTest):
    def test_starts_on_an_empty_database_and_migrates_itself(self):
        self.assertEqual(self.call('GET', '/healthz'), (200, {'status': 'ok'}))
        self.assertEqual(self.head()['entries'], [])

    def test_a_second_start_on_the_migrated_database_changes_nothing(self):
        self.send(event('queued'))
        before = self.head()
        from service.app import make_server
        from support import DATABASE_URL, LOG_LINK
        again = make_server(database_url=DATABASE_URL, log_link_template=LOG_LINK, port=0)
        again.server_close()
        self.assertEqual(self.head(), before)


class ReadRoleTests(ServiceTest):
    """The service's own user may not create roles; the Install makes run_record_reader (a CNPG managed role)."""

    def test_starts_without_the_role_and_grants_to_it_once_it_exists(self):
        import psycopg
        from psycopg.conninfo import make_conninfo
        from service.app import make_server
        from support import DATABASE_URL, LOG_LINK
        with psycopg.connect(DATABASE_URL, autocommit=True) as admin:
            admin.execute('DROP SCHEMA public CASCADE')
            admin.execute('CREATE SCHEMA public')
            admin.execute('DROP ROLE IF EXISTS run_record_reader')
            admin.execute('DROP ROLE IF EXISTS rr_app')
            admin.execute("CREATE ROLE rr_app LOGIN PASSWORD 'rr' NOCREATEROLE")
            admin.execute('GRANT ALL ON SCHEMA public TO rr_app')
            self.addCleanup(lambda: psycopg.connect(DATABASE_URL, autocommit=True).execute(
                'DROP OWNED BY rr_app CASCADE; DROP ROLE IF EXISTS rr_app; DROP ROLE IF EXISTS run_record_reader'))
            app_url = make_conninfo(DATABASE_URL, user='rr_app', password='rr')

            make_server(database_url=app_url, log_link_template=LOG_LINK, port=0, access_log=False).server_close()
            admin.execute('CREATE ROLE run_record_reader NOLOGIN')
            make_server(database_url=app_url, log_link_template=LOG_LINK, port=0, access_log=False).server_close()
            can = admin.execute("SELECT has_table_privilege('run_record_reader', 'entries', 'SELECT')").fetchone()[0]
        self.assertTrue(can)


class EntriesTests(ServiceTest):
    def test_queued_shows_why_where_and_since_when(self):
        self.send(event('queued', ring='basic', lane='plain', host='cluster', seen='2026-11-06T09:59:00Z',
                        reason_code='no_run_slot', reason_text='2 of 2 run slots busy'))
        e = self.entry()
        self.assertEqual((e['state'], e['ring'], e['lane'], e['host']), ('Queued', 'basic', 'plain', 'cluster'))
        self.assertEqual(e['reason'], {'code': 'no_run_slot', 'text': '2 of 2 run slots busy'})
        self.assertEqual((e['seen'], e['queued_at'], e['started_at'], e['finished_at']),
                         ('2026-11-06T09:59:00Z', '2026-11-06T10:00:00Z', None, None))
        self.assertEqual(self.head()['seen'], '2026-11-06T09:59:00Z')

    def test_a_check_goes_queued_running_passed(self):
        self.send(event('queued', at='2026-11-06T10:00:00Z'),
                  event('running', at='2026-11-06T10:02:00Z'),
                  event('passed', at='2026-11-06T10:05:00Z'))
        e = self.entry()
        self.assertEqual(e['state'], 'Passed')
        self.assertEqual((e['queued_at'], e['started_at'], e['finished_at']),
                         ('2026-11-06T10:00:00Z', '2026-11-06T10:02:00Z', '2026-11-06T10:05:00Z'))
        self.assertIsNone(e['reason']['code'])

    def test_running_has_no_queued_reason(self):
        self.send(event('queued', reason_code='no_vm_slot'), event('running', at='2026-11-06T10:01:00Z'))
        e = self.entry()
        self.assertEqual((e['state'], e['reason']['code']), ('Running', None))

    def test_failed_keeps_its_text_and_the_report_only_flag(self):
        self.send(event('failed', reason_text='FAIL: test_x', report_only=True))
        e = self.entry()
        self.assertEqual((e['state'], e['report_only'], e['reason']), ('Failed', True, {'code': None, 'text': 'FAIL: test_x'}))

    def test_a_result_keeps_how_long_the_host_took_to_get_ready(self):
        self.send(event('queued'), event('passed', download_seconds=4.5, pull_seconds=12))
        [a] = self.entry()['attempts']
        self.assertEqual((a['download_seconds'], a['pull_seconds'], a['ready_seconds']), (4.5, 12.0, 16.5))

    def test_a_lane_that_does_not_measure_it_shows_null_not_zero(self):
        self.send(event('passed'))
        [a] = self.entry()['attempts']
        self.assertEqual((a['download_seconds'], a['pull_seconds'], a['ready_seconds']), (None, None, None))

    def test_the_first_result_of_an_attempt_keeps_its_times(self):
        self.send(event('failed', download_seconds=3, pull_seconds=0), event('passed', download_seconds=99, pull_seconds=99))
        [a] = self.entry()['attempts']
        self.assertEqual((a['download_seconds'], a['pull_seconds']), (3.0, 0.0))

    def test_bad_getting_ready_times_are_refused(self):
        for bad in (-1, 86401, 'ten', True, [1]):
            with self.subTest(bad=bad):
                code, body = self.call('POST', '/v1/events', event('passed', pull_seconds=bad))
                self.assertEqual(code, 400, body)

    def test_broke_is_its_own_state(self):
        self.send(event('queued'), event('broke', reason_text='CI broke at clone'))
        self.assertEqual(self.entry()['state'], 'Broke')

    def test_the_log_link_comes_from_the_overlay_template(self):
        self.send(event('running', run='run-9', check='unit', attempt=2))
        self.assertEqual(self.entry('unit')['log_link'], 'https://logs.example.invalid/run-9/unit?attempt=2')

    def test_a_head_returns_every_check_ordered_by_name_and_no_other_head(self):
        self.send(event('passed', check='zeta'), event('failed', check='alpha'),
                  event('passed', check='other', head='b' * 40))
        self.assertEqual([(e['check'], e['state']) for e in self.head()['entries']],
                         [('alpha', 'Failed'), ('zeta', 'Passed')])
        self.assertEqual([e['check'] for e in self.head(head='b' * 40)['entries']], ['other'])

    def test_a_new_head_gets_new_entries_and_the_old_head_keeps_its_own(self):
        self.send(event('passed'), event('queued', head='c' * 40, run='run-2'))
        self.assertEqual(self.entry()['state'], 'Passed')
        self.assertEqual(self.entry(head='c' * 40)['state'], 'Queued')

    def test_seen_is_kept_on_the_head_and_copied_to_each_entry_at_its_earliest(self):
        self.send(event('queued', check='a', seen='2026-11-06T09:59:00Z'),
                  event('queued', check='b', seen='2026-11-06T09:58:00Z'),
                  event('queued', check='c', seen='2026-11-06T10:30:00Z'))
        head = self.head()
        self.assertEqual(head['seen'], '2026-11-06T09:58:00Z')
        self.assertEqual({e['seen'] for e in head['entries']}, {'2026-11-06T09:58:00Z'})


class IdempotencyTests(ServiceTest):
    def test_replaying_an_event_changes_nothing(self):
        events = [event('queued'), event('running', at='2026-11-06T10:01:00Z'), event('passed', at='2026-11-06T10:02:00Z')]
        self.send(*events)
        before = self.head()
        for e in events:
            status, answer = self.call('POST', '/v1/events', e)
            self.assertEqual((status, answer), (200, {'status': 'duplicate'}))
        self.assertEqual(self.head(), before)

    def test_a_first_event_is_recorded(self):
        self.assertEqual(self.call('POST', '/v1/events', event('queued')), (201, {'status': 'recorded'}))

    def test_a_replay_with_a_different_time_still_changes_nothing(self):
        self.send(event('running', at='2026-11-06T10:01:00Z'))
        before = self.head()
        self.assertEqual(self.call('POST', '/v1/events', event('running', at='2026-11-06T11:00:00Z'))[0], 200)
        self.assertEqual(self.head(), before)

    def test_the_same_event_sent_at_once_is_recorded_once(self):
        answers = []

        def post():
            answers.append(self.call('POST', '/v1/events', event('queued'))[1]['status'])
        threads = [threading.Thread(target=post) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(answers), ['duplicate'] * 7 + ['recorded'])
        self.assertEqual(len(self.entry()['attempts']), 1)


class OrderTests(ServiceTest):
    def test_events_in_any_order_give_the_same_entry_as_in_order(self):
        in_order = [event('queued', at='2026-11-06T10:00:00Z', reason_code='no_run_slot', lane='plain'),
                    event('running', at='2026-11-06T10:02:00Z', host='cluster'),
                    event('passed', at='2026-11-06T10:05:00Z')]
        self.send(*in_order)
        expected = self.entry()
        for order in ([2, 1, 0], [1, 2, 0], [2, 0, 1], [0, 2, 1], [1, 0, 2]):
            with self.subTest(order=order):
                self.setUp()
                self.send(*[in_order[i] for i in order])
                self.assertEqual(self.entry(), expected)

    def test_a_late_queued_never_overwrites_passed(self):
        self.send(event('passed', at='2026-11-06T10:05:00Z'), event('queued', at='2026-11-06T10:00:00Z', reason_code='no_run_slot'))
        e = self.entry()
        self.assertEqual((e['state'], e['reason']['code']), ('Passed', None))

    def test_a_late_running_never_moves_a_failed_entry_back(self):
        self.send(event('failed', at='2026-11-06T10:05:00Z'), event('running', at='2026-11-06T10:01:00Z'))
        e = self.entry()
        self.assertEqual((e['state'], e['started_at'], e['finished_at']), ('Failed', '2026-11-06T10:01:00Z', '2026-11-06T10:05:00Z'))

    def test_the_first_result_of_an_attempt_stands(self):
        self.send(event('failed', at='2026-11-06T10:05:00Z'), event('broke', at='2026-11-06T10:06:00Z'))
        e = self.entry()
        self.assertEqual((e['state'], e['attempts'][0]['outcome'], e['finished_at']), ('Failed', 'failed', '2026-11-06T10:05:00Z'))

    def test_the_earliest_queued_time_wins_when_queued_is_sent_twice_for_one_attempt_by_two_runs(self):
        self.send(event('queued', at='2026-11-06T10:03:00Z'), event('queued', at='2026-11-06T10:00:00Z', run='run-0'))
        self.assertEqual(self.entry()['queued_at'], '2026-11-06T10:00:00Z')


class RerunTests(ServiceTest):
    def test_a_rerun_adds_an_attempt_and_updates_the_state(self):
        self.send(event('queued'), event('failed', at='2026-11-06T10:05:00Z', reason_text='boom'))
        self.assertEqual(self.entry()['state'], 'Failed')
        self.send(event('queued', attempt=2, run='run-2', at='2026-11-06T10:10:00Z', reason_code='no_run_slot'))
        e = self.entry()
        self.assertEqual((e['state'], e['reason']['code'], e['run'], e['queued_at']),
                         ('Queued', 'no_run_slot', 'run-2', '2026-11-06T10:10:00Z'))
        self.assertEqual([(a['attempt'], a['outcome']) for a in e['attempts']], [(1, 'failed'), (2, None)])
        self.send(event('running', attempt=2, run='run-2', at='2026-11-06T10:11:00Z'),
                  event('passed', attempt=2, run='run-2', at='2026-11-06T10:12:00Z'))
        e = self.entry()
        self.assertEqual(e['state'], 'Passed')
        self.assertEqual([(a['attempt'], a['outcome'], a['run']) for a in e['attempts']],
                         [(1, 'failed', 'run-1'), (2, 'passed', 'run-2')])
        self.assertEqual((e['started_at'], e['finished_at']), ('2026-11-06T10:11:00Z', '2026-11-06T10:12:00Z'))

    def test_a_late_event_of_an_older_attempt_leaves_the_entry_on_the_newer_one(self):
        self.send(event('passed', attempt=2, run='run-2', at='2026-11-06T10:12:00Z'),
                  event('failed', attempt=1, at='2026-11-06T10:05:00Z'))
        e = self.entry()
        self.assertEqual((e['state'], e['run']), ('Passed', 'run-2'))
        self.assertEqual([(a['attempt'], a['outcome']) for a in e['attempts']], [(1, 'failed'), (2, 'passed')])

    def test_each_attempt_keeps_its_own_times(self):
        self.send(event('queued', at='2026-11-06T10:00:00Z'), event('passed', at='2026-11-06T10:05:00Z'),
                  event('queued', attempt=2, run='run-2', at='2026-11-06T10:10:00Z'))
        first = self.entry()['attempts'][0]
        self.assertEqual((first['queued_at'], first['finished_at']), ('2026-11-06T10:00:00Z', '2026-11-06T10:05:00Z'))


class PlacementTests(ServiceTest):
    def test_ring_lane_host_and_report_only_follow_the_latest_event_in_any_order(self):
        first = event('queued', at='2026-11-06T10:00:00Z', lane='plain', host='h1', ring='r1', report_only=False)
        second = event('running', at='2026-11-06T10:01:00Z', lane='sandbox', host='h2', ring='r2', report_only=True)
        for order in ((first, second), (second, first)):
            self.setUp()
            self.send(*order)
            e = self.entry()
            self.assertEqual((e['lane'], e['host'], e['ring'], e['report_only']), ('sandbox', 'h2', 'r2', True))

    def test_an_absent_field_leaves_the_value_and_equal_times_break_by_key(self):
        a = event('queued', lane='plain', host='h1')
        b = event('running', lane='vm')
        for order in ((a, b), (b, a)):
            self.setUp()
            self.send(*order)
            e = self.entry()
            self.assertEqual((e['lane'], e['host']), ('vm', 'h1'))


class SnapshotTests(ServiceTest):
    def test_a_rerun_committing_mid_read_cannot_split_the_answer(self):
        import psycopg
        from api.entries import head_entries
        from support import DATABASE_URL, LOG_LINK
        self.send(event('queued'), event('failed', at='2026-11-06T10:05:00Z'))
        test = self

        class Racing:
            """Lets a rerun commit after the read's first query of the tables."""
            def __init__(self, conn):
                self.conn, self.done = conn, False

            def execute(self, *a, **kw):
                r = self.conn.execute(*a, **kw)
                if not self.done and 'FROM heads' in str(a[0]):
                    self.done = True
                    test.send(event('queued', attempt=2, run='run-2', at='2026-11-06T10:10:00Z'))
                return r

            def __getattr__(self, name):
                return getattr(self.conn, name)

        with psycopg.connect(DATABASE_URL) as conn:
            answer = head_entries(Racing(conn), 'octo-org/octo-repo', 7, HEAD, LOG_LINK)
        e = answer['entries'][0]
        self.assertEqual((e['state'], e['run'], len(e['attempts'])), ('Failed', 'run-1', 1))
        self.assertIn('attempt=1', e['log_link'])


class ContractTests(ServiceTest):
    def rejected(self, body=None, raw=None):
        status, answer = self.call('POST', '/v1/events', body, raw=raw)
        self.assertEqual(status, 400, answer)
        self.assertIn('error', answer)
        self.assertEqual(self.head()['entries'], [])
        return answer['error']

    def test_not_json(self):
        self.rejected(raw=b'{nope')

    def test_not_an_object(self):
        self.rejected(raw=b'[1]')

    def test_an_unknown_type(self):
        self.rejected(event('exploded'))

    def test_each_required_field(self):
        for field in ('key', 'type', 'repo', 'pr', 'head', 'check', 'run', 'attempt', 'at'):
            with self.subTest(field=field):
                body = event('queued')
                del body[field]
                self.assertIn(field, self.rejected(body))

    def test_a_null_time_is_refused_and_its_key_is_not_kept(self):
        body = event('queued')
        body['at'] = None
        self.rejected(body)
        self.send(event('queued'))

    def test_out_of_range_values_are_refused_not_a_server_error(self):
        for name, bad in (('pr', 3000000000), ('attempt', 3000000000), ('at', '0001-01-01T00:00:00Z'),
                          ('at', '9999-12-31T23:59:59-23:00'), ('seen', '0001-01-01T00:00:00Z'),
                          ('check', 'li\x00nt'), ('reason_text', 'a\x00b'), ('repo', 'o/r\x00')):
            with self.subTest(name=name, bad=bad):
                body = event('queued')
                body[name] = bad
                body['key'] = f"{body['run']}/{body['check']}/{body['attempt']}/{body['type']}"
                self.rejected(body)

    def test_a_bad_content_length_is_a_400(self):
        import http.client
        for value in ('abc', '-5'):
            with self.subTest(value=value):
                conn = http.client.HTTPConnection(self.base.split('//')[1])
                conn.putrequest('POST', '/v1/events')
                conn.putheader('Content-Length', value)
                conn.endheaders()
                self.assertEqual(conn.getresponse().status, 400)
                conn.close()

    def test_seen_may_be_null(self):
        self.send(event('queued', seen=None))

    def test_the_key_must_be_run_check_attempt_and_type(self):
        self.assertIn('key', self.rejected(event('queued', key='something-else')))

    def test_a_head_is_a_full_lowercase_commit(self):
        self.rejected(event('queued', head='abc'))
        self.rejected(event('queued', head='A' * 40))

    def test_attempt_and_pr_are_positive_whole_numbers(self):
        for field in ('attempt', 'pr'):
            for bad in (0, -1, 1.5, '1', True):
                with self.subTest(field=field, bad=bad):
                    body = event('queued')
                    body[field] = bad
                    body['key'] = f"{body['run']}/{body['check']}/{body['attempt']}/{body['type']}"
                    self.rejected(body)

    def test_a_time_has_a_zone(self):
        self.rejected(event('queued', at='2026-11-06T10:00:00'))
        self.rejected(event('queued', at='yesterday'))
        self.rejected(event('queued', seen='2026-11-06'))

    def test_only_a_queued_event_carries_a_queued_reason_code(self):
        self.rejected(event('passed', reason_code='no_run_slot'))

    def test_a_queued_reason_is_one_of_the_glossary_codes(self):
        self.rejected(event('queued', reason_code='because'))
        for code in ('poller_pending', 'no_run_slot', 'no_vm_slot', 'agent_unclaimed'):
            with self.subTest(code=code):
                self.send(event('queued', reason_code=code, check=code))

    def test_unknown_fields_are_refused_so_a_typo_is_not_silently_dropped(self):
        self.rejected(event('queued', lnae='plain'))

    def test_report_only_is_a_boolean(self):
        self.rejected(event('failed', report_only='yes'))

    def test_read_needs_repo_pr_and_head(self):
        for q in ('', '?repo=a/b&pr=1', '?repo=a/b&head=' + HEAD, '?pr=1&head=' + HEAD, '?repo=a/b&pr=x&head=' + HEAD):
            with self.subTest(q=q):
                self.assertEqual(self.call('GET', '/v1/entries' + q)[0], 400)

    def test_unknown_paths_and_methods(self):
        self.assertEqual(self.call('GET', '/nope')[0], 404)
        self.assertEqual(self.call('GET', '/v1/events')[0], 405)
        self.assertEqual(self.call('POST', '/v1/entries', {})[0], 405)


class EndedWithoutAResultTests(ServiceTest):
    """Skipped, Not Offered and Stopped: the Engine's reasons for a Check that never ran or was ended on purpose."""

    def rejected(self, body):
        status, answer = self.call('POST', '/v1/events', body)
        self.assertEqual(status, 400, answer)

    def test_a_skipped_check_names_its_skip_reason(self):
        for code in ('no_changed_file', 'lane_off_report_only', 'no_check_of_type', 'covered_by_repo_check'):
            with self.subTest(code=code):
                self.send(event('skipped', check=code, reason_code=code, reason_text='nothing changed under docs/**',
                                ring='repo', lane='plain'))
                e = self.entry(code)
                self.assertEqual((e['state'], e['reason']), ('Skipped', {'code': code, 'text': 'nothing changed under docs/**'}))

    def test_a_not_offered_pull_request_names_its_reason(self):
        for code in ('fork_pr', 'past_first_100', 'repo_not_watched'):
            with self.subTest(code=code):
                self.send(event('not_offered', check=code, reason_code=code))
                self.assertEqual((self.entry(code)['state'], self.entry(code)['reason']['code']), ('Not Offered', code))

    def test_a_stopped_check_names_its_cause_and_has_a_finish_time(self):
        for code in ('newer_commit', 'pr_closed', 'hung', 'preempted', 'quarantined', 'pod_fault'):
            with self.subTest(code=code):
                self.send(event('running', check=code), event('stopped', check=code, reason_code=code, at='2026-11-06T10:09:00Z'))
                e = self.entry(code)
                self.assertEqual((e['state'], e['reason']['code'], e['finished_at']), ('Stopped', code, '2026-11-06T10:09:00Z'))

    def test_a_skip_overrides_the_queued_the_poller_sent_before_the_clone_step_decided(self):
        self.send(event('queued', reason_code='poller_pending'), event('skipped', reason_code='no_changed_file', at='2026-11-06T10:01:00Z'))
        self.assertEqual(self.entry()['state'], 'Skipped')

    def test_a_late_queued_or_running_never_moves_a_stopped_entry_back(self):
        self.send(event('stopped', reason_code='newer_commit', at='2026-11-06T10:05:00Z'))
        self.send(event('queued', reason_code='no_run_slot'), event('running', at='2026-11-06T10:06:00Z'))
        e = self.entry()
        self.assertEqual((e['state'], e['reason']['code']), ('Stopped', 'newer_commit'))

    def test_the_first_ending_of_an_attempt_stands(self):
        self.send(event('stopped', reason_code='hung', at='2026-11-06T10:05:00Z'), event('broke', at='2026-11-06T10:06:00Z'))
        self.assertEqual(self.entry()['state'], 'Stopped')

    def test_a_rerun_after_a_stop_is_queued_again_under_a_new_attempt(self):
        self.send(event('stopped', reason_code='newer_commit'), event('queued', attempt=2, at='2026-11-06T10:10:00Z'))
        e = self.entry()
        self.assertEqual((e['state'], len(e['attempts'])), ('Queued', 2))

    def test_the_old_heads_entries_close_without_touching_the_new_head(self):
        old = 'c' * 40
        self.send(event('queued', head=old), event('stopped', head=old, reason_code='newer_commit'), event('queued', run='run-2'))
        self.assertEqual(self.entry(head=old)['state'], 'Stopped')
        self.assertEqual(self.entry()['state'], 'Queued')

    def test_each_reason_code_belongs_to_its_own_type(self):
        for kind, code in (('skipped', 'newer_commit'), ('stopped', 'no_changed_file'), ('not_offered', 'hung'),
                           ('passed', 'hung'), ('skipped', 'no_run_slot')):
            with self.subTest(kind=kind, code=code):
                self.rejected(event(kind, reason_code=code, check=f'{kind}-{code}'))

    def test_a_skipped_or_not_offered_event_needs_its_reason(self):
        self.rejected(event('skipped'))
        self.rejected(event('not_offered'))


if __name__ == '__main__':
    unittest.main()
