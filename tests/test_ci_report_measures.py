"""What the run report (ci-report github) measures for the Performance Review.

One ruler for both routes (spec #1243, #1257): the cluster's report records
each Check's attempt as first, asked for or not asked for, and how long it
has been on the Flaky list, with the labels pull-host-1's Agent uses too
(engine/docs/logs.md, "One ruler for both routes"). Each test runs the real
script with github.sh's network calls stubbed (test_ci_record_events) and
reads the metrics Argo would emit from what the script wrote.
"""
import json
from pathlib import Path
import re
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_ci_record_events import GITHUB, run_github  # noqa: E402

OUTPUTS = {o['name']: o['valueFrom'] for o in GITHUB['outputs']['parameters']}
ME = 'ci[bot]'
PULLHOST1 = 'argo-ci-pull-host-1[bot]'


def emitted(name, values):
    """The (labels, value) of each metric NAME the github template would have
    Argo emit, given what its {{...}} references hold. The step Succeeded
    unless VALUES says otherwise ({{status}})."""
    values = {'status': 'Succeeded', **values}
    got = []
    for m in GITHUB['metrics']['prometheus']:
        if m['name'] != name:
            continue

        def sub(t):
            return re.sub(r'\{\{([\w.-]+)\}\}', lambda x: values.get(x[1], ''), t).replace('$(INSTALL_NAME)', 'test')
        whens = [re.fullmatch(r"'(.*)' (==|!=) '(.*)'", w) for w in sub(m.get('when', "'' == ''")).split(' && ')]
        if any((w[1] == w[3]) != (w[2] == '==') for w in whens):
            continue
        kind = next(k for k in ('histogram', 'counter', 'gauge') if k in m)
        got.append(({x['key']: sub(x['value']) for x in m.get('labels') or []}, float(sub(m[kind]['value']))))
    return got


def outputs():
    """Each output parameter's value as Argo would read it, and clears the files."""
    vals = {}
    for name, src in OUTPUTS.items():
        f = Path(src['path'])
        vals['outputs.parameters.' + name] = f.read_text().strip() if f.exists() else src.get('default', '')
        f.unlink(missing_ok=True)
    return vals


def status(context, state, run_uid, login=ME, sid=1, description=''):
    return {'context': context, 'state': state, 'description': description, 'id': sid, 'creator': {'login': login},
            'target_url': f'https://argo.example/workflows/argo-ci/ci-run-1?uid={run_uid}'}


class AttemptTests(unittest.TestCase):
    """ci_check_attempts_total: one per Check attempt that ran, by whether it
    is the commit's first for that Check, one someone asked for (a run
    ci-rerun or a person started: no poller Attempt), or a Double Run."""

    def report(self, statuses=(), attempt='12345', rc='0', **kw):
        outputs()
        r, _, _ = run_github('', 'report', send='0', statuses=statuses, check='lint', rc=rc,
                             workflow={'attempt': attempt}, **kw)
        self.assertEqual(r.returncode, 0, r.stderr)
        return emitted('ci_check_attempts_total', {**outputs(), 'workflow.parameters.repo': 'octo-org/octo-repo',
                                                    'inputs.parameters.check': 'lint'})

    def kind(self, **kw):
        got = self.report(**kw)
        self.assertEqual(len(got), 1, got)
        labels, value = got[0]
        self.assertEqual(value, 1)
        self.assertEqual({k: v for k, v in labels.items() if k != 'attempt'},
                         {'repo': 'octo-org/octo-repo', 'check': 'lint', 'install': 'test', 'route': 'cluster'})
        return labels['attempt']

    def test_a_checks_first_result_on_a_commit_is_its_first_attempt(self):
        # Its own pending Status, and other Checks' results, don't count.
        self.assertEqual(self.kind(statuses=[status('argo-ci/lint', 'pending', 'uid-1'),
                                             status('argo-ci/test', 'failure', 'uid-0')]), 'first')

    def test_a_result_this_run_already_posted_is_still_its_first(self):
        # A retried report step sees its own earlier post: same run, same attempt.
        self.assertEqual(self.kind(statuses=[status('argo-ci/lint', 'failure', 'uid-1')]), 'first')

    def test_an_earlier_run_that_only_closed_the_check_leaves_it_first(self):
        # A run preempted, Stopped or lost before the Check ran closes it
        # "Did not finish. ..." (finish, or the poller); the poller then
        # starts the commit again. Nothing answered the Check before.
        for d in ('Did not finish. Stopped before it finished (newer commit, or cleared as hung)',
                  'Did not finish. CI broke at clone: GitHub answered 502',
                  'CI broke at clone: GitHub answered 502', 'Stopped: preempted for an Urgent run',
                  'Did not run: see the run', 'superseded by abcdef1234567',
                  'Report only, not enforced: Did not run: see the run'):
            with self.subTest(d):
                self.assertEqual(self.kind(statuses=[status('argo-ci/lint', 'error', 'uid-0', description=d)]),
                                 'first')

    def test_a_rerun_someone_asked_for_is_asked(self):
        # ci-rerun (a /argo-ci rerun comment, or its one retry after CI broke)
        # starts the commit with no poller Attempt.
        self.assertEqual(self.kind(attempt='', statuses=[status('argo-ci/lint', 'error', 'uid-0')]), 'asked')

    def test_running_a_check_again_unasked_is_a_double_run(self):
        # The cluster took the commit over after pull-host-1 had already answered
        # the Check: nobody asked, so it is not asked.
        self.assertEqual(self.kind(statuses=[status('argo-ci/lint', 'success', '', login=PULLHOST1)]), 'unasked')
        # And an earlier cluster run's result on the same commit.
        self.assertEqual(self.kind(statuses=[status('argo-ci/lint', 'success', 'uid-0')]), 'unasked')

    def test_a_check_that_did_not_run_is_no_attempt(self):
        self.assertEqual(self.report(rc='', why=''), [])

    def test_a_report_attempt_that_failed_counts_nothing(self):
        # The step retries (retryStrategy) when GitHub refuses the Status
        # write after the Statuses read; only the attempt that reported
        # counts, so one Check is one attempt however often the step ran.
        outputs()
        r, _, _ = run_github('', 'report', send='0', statuses=[], check='lint', rc='0', workflow={'attempt': '1'})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(emitted('ci_check_attempts_total', {**outputs(), 'status': 'Failed'}), [])

    def test_unreadable_statuses_count_nothing_and_still_report(self):
        outputs()
        r, lines, _ = run_github('', 'report', send='0', statuses_fail=True, check='lint', rc='0',
                                 workflow={'attempt': '1'})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(any(x.startswith('success|argo-ci/lint|') for x in lines), lines)
        self.assertEqual(emitted('ci_check_attempts_total', outputs()), [])


    def test_an_unreadable_ci_login_counts_nothing_and_still_reports(self):
        # With no login, ci_statuses would keep no Statuses and every
        # attempt would look first.
        outputs()
        r, lines, _ = run_github('', 'report', send='0', login_fail=True, check='lint', rc='0',
                                 statuses=[status('argo-ci/lint', 'success', 'uid-0')], workflow={'attempt': '1'})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(any(x.startswith('success|argo-ci/lint|') for x in lines), lines)
        self.assertEqual(emitted('ci_check_attempts_total', outputs()), [])


class FlakyRunTests(unittest.TestCase):
    """ci_flaky_runs_total: a Check's attempts while it is on the Flaky list,
    by the day it joined, so the Review can tell the list's size and age."""

    def test_a_check_on_the_flaky_list_counts_with_the_day_it_joined(self):
        outputs()
        entry = {'state': 'in', 'since': 1_796_083_200, 'until': 4_000_000_000, 'clean': 1}  # 2026-12-01
        r, _, _ = run_github('', 'report', send='0', check='lint', rc='0', workflow={'attempt': '1'},
                             flaky_entries={'octo-org.octo-repo.lint': entry})
        self.assertEqual(r.returncode, 0, r.stderr)
        got = emitted('ci_flaky_runs_total', {**outputs(), 'workflow.parameters.repo': 'octo-org/octo-repo',
                                               'inputs.parameters.check': 'lint'})
        self.assertEqual(got, [({'repo': 'octo-org/octo-repo', 'check': 'lint', 'install': 'test',
                                 'since': '2026-12-01'}, 1.0)])

    def test_a_report_attempt_that_failed_counts_nothing(self):
        outputs()
        entry = {'state': 'in', 'since': 1_796_083_200, 'until': 4_000_000_000, 'clean': 1}
        r, _, _ = run_github('', 'report', send='0', check='lint', rc='0', workflow={'attempt': '1'},
                             flaky_entries={'octo-org.octo-repo.lint': entry})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(emitted('ci_flaky_runs_total', {**outputs(), 'status': 'Failed'}), [])

    def test_a_check_off_the_list_counts_nothing(self):
        outputs()
        r, _, _ = run_github('', 'report', send='0', check='lint', rc='0', workflow={'attempt': '1'})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(emitted('ci_flaky_runs_total', outputs()), [])


class FeedbackLabelTests(unittest.TestCase):
    """Time to Feedback from the push carries the labels both routes share:
    whether the commit needed a VM Run, the route, and whether a newer push
    Superseded it."""

    def finish(self, labels='', annotations='', run='Succeeded', **inputs):
        outputs()
        pushed = 1_700_000_000
        passed = [status('argo-ci/lint', 'success', 'uid-1')]
        inputs.setdefault('checks', '[{"name": "lint"}]')
        r, _, _ = run_github('', 'finish', send='0', statuses=passed, run=run,
                             labels=json.dumps({'argo-ci/pushed-at': str(pushed), **(labels or {})}),
                             annotations=json.dumps(annotations or {}), **inputs)
        self.assertEqual(r.returncode, 0, r.stderr)
        got = emitted('ci_time_to_feedback_from_push_seconds',
                      {**outputs(), 'workflow.parameters.repo': 'octo-org/octo-repo'})
        self.assertEqual(len(got), 1, got)
        return got[0][0]

    def test_a_plain_commit(self):
        self.assertEqual(self.finish(), {'repo': 'octo-org/octo-repo', 'install': 'test', 'vm': 'false',
                                         'route': 'cluster', 'superseded': 'false'})

    def test_a_commit_its_vm_run_answers_needed_a_vm_run(self):
        self.assertEqual(self.finish(parent='https://argo.example/workflows/argo-ci/ci-run-0?uid=uid-0',
                                     checks='[{"name": "lint", "lane": "vm"}]')['vm'], 'true')

    def test_a_vm_run_with_only_sandbox_checks_needed_no_vm(self):
        self.assertEqual(self.finish(parent='https://argo.example/workflows/argo-ci/ci-run-0?uid=uid-0',
                                     checks='[]', sandbox='[{"name": "lint", "lane": "sandbox"}]')['vm'], 'false')

    def test_a_run_stopped_for_a_newer_push_is_superseded(self):
        self.assertEqual(self.finish(labels={'argo-ci/stopped': 'true'}, run='Failed',
                                     annotations={'argo-ci/stop-reason': 'newer-commit'})['superseded'], 'true')

    def test_a_run_that_finished_before_its_stop_landed_is_not_superseded(self):
        # Its Time to Feedback is real: every step ended before the Stop.
        self.assertEqual(self.finish(labels={'argo-ci/stopped': 'true'},
                                     annotations={'argo-ci/stop-reason': 'newer-commit'})['superseded'], 'false')

    def test_a_run_stopped_because_its_pr_closed_is_not_superseded(self):
        self.assertEqual(self.finish(labels={'argo-ci/stopped': 'true'},
                                     annotations={'argo-ci/stop-reason': 'pr-closed'})['superseded'], 'false')


if __name__ == '__main__':
    unittest.main()
