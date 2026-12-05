"""The Priority Tiers (ADR 0014): Urgent (a ci-priority label on a PR of any
Watched Repo, or a PR that changes CI's own paths) starts at 10, CI Main (the
default branch of CI's own repos) at 9 and Normal (everything else) at 1
(run_priority in scripts.yaml), and ci-janitor stops a lower run holding the
lock a waiting run needs (janitor.yaml)."""
import json
from pathlib import Path
import re
import shlex
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CI = ROOT / 'engine'
PATHS = 'org/ci:infra/ci/ org/ci:docs/ci.md other/repo:src/'
TIERS = {'TIER_URGENT': '10', 'TIER_CI_MAIN': '9', 'TIER_NORMAL': '1'}


def run_priority(repo, ref, files, labels='[]', label='ci-priority', fail=False):
    """Calls the real run_priority with gh_api answering from FILES."""
    github_sh = yaml.safe_load((CI / 'scripts.yaml').read_text())['data']['github.sh']
    with tempfile.TemporaryDirectory() as directory:
        answers = Path(directory) / 'files.json'
        answers.write_text(json.dumps(files))
        script = github_sh + '\n' + (
            'gh_api() { %s; }\n' % ('return 22' if fail else
                'case "$2" in */files\\?*page=1) jq -c "[.[] | {filename: .}]" %s ;;'
                ' */files\\?*) echo "[]" ;; */commits/*) jq -c "{files: [.[] | {filename: .}]}" %s ;; esac'
                % (shlex.quote(str(answers)), shlex.quote(str(answers))))
            + 'set -eu\nrun_priority "$@"\n')
        result = subprocess.run(['sh', '-s', '--', repo, ref, 'a' * 40, labels], input=script,
                                text=True, capture_output=True, check=True,
                                env={'PATH': '/usr/bin:/bin', 'FAST_PATHS': PATHS, 'FAST_LABEL': label, **TIERS})
        return int(result.stdout.strip())


def run_priority_no_paths(repo, ref, labels='[]'):
    github_sh = yaml.safe_load((CI / 'scripts.yaml').read_text())['data']['github.sh']
    result = subprocess.run(['sh', '-s', '--', repo, ref, 'a' * 40, labels],
                            input=github_sh + '\ngh_api() { return 22; }\nset -eu\nrun_priority "$@"\n',
                            text=True, capture_output=True, check=True,
                            env={'PATH': '/usr/bin:/bin', 'FAST_PATHS': '', 'FAST_LABEL': 'ci-priority', **TIERS})
    return int(result.stdout.strip())


def run_priority_with(repo, ref, labels, tiers):
    github_sh = yaml.safe_load((CI / 'scripts.yaml').read_text())['data']['github.sh']
    result = subprocess.run(['sh', '-s', '--', repo, ref, 'a' * 40, labels],
                            input=github_sh + '\ngh_api() { return 22; }\nset -eu\nrun_priority "$@"\n',
                            text=True, capture_output=True, check=True,
                            env={'PATH': '/usr/bin:/bin', 'FAST_PATHS': PATHS, 'FAST_LABEL': 'ci-priority', **tiers})
    return int(result.stdout.strip())


class RunPriorityTests(unittest.TestCase):
    def test_normal_pr_and_default_branch(self):
        self.assertEqual(run_priority('org/ci', 'pull/7', ['app/main.py']), 1)
        # The default branch's newest commit must never starve behind
        # Urgent PR runs (16 Oct 2026), so CI Main is 9: ahead of Normal,
        # behind Urgent, so its many per-check VM turns can't starve Urgent
        # PRs (17 Oct 2026).
        self.assertEqual(run_priority('org/ci', 'main', ['app/main.py']), 9)
        # Only CI's own repos (named in fast-paths) have a CI Main: another
        # repo's default branch is Normal and must not pass work on CI.
        self.assertEqual(run_priority('none/here', 'main', ['app/main.py']), 1)

    def test_pr_changing_a_ci_path_is_urgent(self):
        self.assertEqual(run_priority('org/ci', 'pull/7', ['README.md', 'infra/ci/poller.yaml']), 10)
        self.assertEqual(run_priority('org/ci', 'pull/7', ['docs/ci.md']), 10)

    def test_default_branch_commit_changing_a_ci_path_is_ci_main(self):
        # The default branch is never Urgent, even for CI's own paths: its
        # PR already was, and main stays just below Urgent PRs.
        self.assertEqual(run_priority('org/ci', 'main', ['infra/ci/janitor.yaml']), 9)

    def test_prefix_must_start_the_path_and_belong_to_the_repo(self):
        self.assertEqual(run_priority('org/ci', 'pull/7', ['old/infra/ci/x.yaml']), 1)
        self.assertEqual(run_priority('org/ci', 'pull/7', ['src/x.py']), 1)
        self.assertEqual(run_priority('other/repo', 'pull/7', ['infra/ci/x.yaml']), 1)
        self.assertEqual(run_priority('other/repo', 'pull/7', ['src/x.py']), 10)

    def test_label_makes_a_pr_of_any_watched_repo_urgent(self):
        self.assertEqual(run_priority('org/ci', 'pull/7', [], '["bug", "ci-priority"]'), 10)
        # Not 5 any more: one rule for every repo (ADR 0014).
        self.assertEqual(run_priority('none/here', 'pull/7', [], '["bug", "ci-priority"]'), 10)
        self.assertEqual(run_priority('other/repo', 'pull/7', ['src/x.py'], '["ci-priority"]'), 10)
        self.assertEqual(run_priority('none/here', 'pull/7', [], '["ci-priority"]', label=''), 1)

    def test_tier_numbers_come_from_the_overlay(self):
        for tiers, expect in [({'TIER_URGENT': '20', 'TIER_CI_MAIN': '15', 'TIER_NORMAL': '3'}, (20, 15, 3))]:
            urgent = run_priority_with('org/ci', 'pull/7', '["ci-priority"]', tiers)
            main = run_priority_with('org/ci', 'main', '[]', tiers)
            normal = run_priority_with('none/here', 'pull/7', '[]', tiers)
            self.assertEqual((urgent, main, normal), expect)

    def test_no_fast_paths_makes_every_repo_ci_own(self):
        self.assertEqual(run_priority_no_paths('any/repo', 'main'), 9)
        self.assertEqual(run_priority_no_paths('any/repo', 'pull/7', '["ci-priority"]'), 10)
        self.assertEqual(run_priority_no_paths('any/repo', 'pull/7'), 1)

    def test_github_failure_keeps_the_normal_priority(self):
        self.assertEqual(run_priority('org/ci', 'pull/7', [], fail=True), 1)
        self.assertEqual(run_priority('org/ci', 'main', [], fail=True), 9)


def run(name, priority, started=None, holds=None, waits=None, shutdown=None, skip=False):
    status = {'phase': 'Running' if holds else 'Pending', 'startedAt': started}
    if holds:
        status['synchronization'] = {'semaphore': {'holding': [{'semaphore': holds, 'holders': ['argo-ci/' + name]}]}}
    if waits:
        status['message'] = 'Waiting for %s lock. Lock status: 0/1' % waits
    return {'metadata': {'name': name, 'uid': name + '-uid', 'resourceVersion': '5',
                         'annotations': {'argo-ci/janitor': 'skip'} if skip else {}},
            'spec': {'priority': priority, **({'shutdown': shutdown} if shutdown else {})},
            'status': status}


VM = 'argo-ci/ConfigMap/ci-limits/vm'
SLOT = 'argo-ci/ConfigMap/ci-limits/repo-ci'


def janitor_source():
    return (CI / 'janitor/janitor.sh').read_text()


def stops(items, history=None, now=1_000_000, minleft=120):
    """Runs rule 4's selector from janitor.sh. HISTORY is the per-repo typical vm check seconds
    (None = no Prometheus configured: every holder may be stopped)."""
    match = re.search(r"jq -r --argjson u \"\$TIER_URGENT\" --argjson m \"\$TIER_CI_MAIN\" --argjson hist \"\$history\""
                      r" --argjson hist_read \"\$history_read\" --argjson now \"\$now\" \\\n\s+--argjson minleft \"\$VM_PREEMPT_MIN_LEFT\" '(.+?)' \\\n",
                      janitor_source(), re.S)
    if match is None:
        raise AssertionError('Urgent selector not found in janitor.sh')
    result = subprocess.run(['jq', '-r', '--argjson', 'u', TIERS['TIER_URGENT'], '--argjson', 'm', TIERS['TIER_CI_MAIN'],
                             '--argjson', 'hist', json.dumps(history), '--argjson', 'hist_read', 'true' if history is not None else 'false',
                             '--argjson', 'now', str(now), '--argjson', 'minleft', str(minleft), match[1]],
                            input=json.dumps({'items': items}),
                            text=True, capture_output=True, check=True)
    return [line.split() for line in result.stdout.splitlines()]


def github_sh_source():
    return yaml.safe_load((CI / 'scripts.yaml').read_text())['data']['github.sh']


def run_tier_spec(tier):
    out = subprocess.run(['sh', '-s', '--', str(tier)], text=True, capture_output=True, check=True,
                         input=github_sh_source() + '\nset -eu\nrun_tier_spec "$@"\n',
                         env={'PATH': '/usr/bin:/bin', **TIERS}).stdout
    return json.loads(out)


FAKE_KUBE = """#!/usr/bin/env python3
import json, os, sys
live, patches = os.environ['FAKE_LIVE'], os.environ['FAKE_PATCHES']
args = sys.argv[1:]
run = args[-1].rsplit('/', 1)[1]
if '-X' in args:
    sent = json.load(open(patches))
    sent[run] = json.loads(args[args.index('-d') + 1])
    json.dump(sent, open(patches, 'w'))
else:
    runs = json.load(open(live))
    if run not in runs:
        sys.exit(22)
    print(json.dumps(runs[run]))
"""


def raise_runs(live, tier, reason='its PR has ci-priority'):
    """Calls the real raise_runs with a fake kube answering from LIVE (name ->
    run); returns (the PATCH bodies sent by run name, stderr)."""
    with tempfile.TemporaryDirectory() as directory:
        directory = Path(directory)
        (directory / 'live.json').write_text(json.dumps(live))
        (directory / 'patches.json').write_text('{}')
        (directory / 'kube').write_text(FAKE_KUBE)
        (directory / 'kube').chmod(0o700)
        result = subprocess.run(['sh', '-s', '--', str(tier), reason], text=True, capture_output=True, check=True,
                                input=github_sh_source() + '\nname=pr-1\nurl=http://k/wf\nset -eu\nraise_runs "$@"\n',
                                env={'PATH': '%s:/usr/bin:/bin' % directory, **TIERS,
                                     'FAKE_LIVE': str(directory / 'live.json'),
                                     'FAKE_PATCHES': str(directory / 'patches.json')})
        return json.loads((directory / 'patches.json').read_text()), result.stderr


class RunTierSpecTests(unittest.TestCase):
    def test_urgent_gets_the_pod_class_and_lower_tiers_do_not(self):
        self.assertEqual(run_tier_spec(10), {'priority': 10, 'podPriorityClassName': 'argo-ci-urgent'})
        self.assertEqual(run_tier_spec(9), {'priority': 9, 'podPriorityClassName': ''})
        self.assertEqual(run_tier_spec(1), {'priority': 1, 'podPriorityClassName': ''})

    def test_the_pollers_start_template_applies_the_same_rule(self):
        template = (CI / 'github-poller.yaml').read_text()
        match = re.search(r"podPriorityClassName: \"\{\{=asInt\(inputs.parameters.priority\) >= \$\(TIER_URGENT\) \? '([^']*)' : '([^']*)'\}\}\"", template)
        self.assertIsNotNone(match, 'the start template no longer has the Urgent expression')
        self.assertEqual((match.group(1), match.group(2)),
                         (run_tier_spec(10)['podPriorityClassName'], run_tier_spec(9)['podPriorityClassName']))


class RaiseRunsTests(unittest.TestCase):
    def test_raises_the_run_and_its_vm_run_with_the_pod_class(self):
        patches, log = raise_runs({'pr-1': run('pr-1', 1), 'pr-1-vm': run('pr-1-vm', 1)}, 10)
        self.assertEqual(patches, {name: {'metadata': {'uid': name + '-uid', 'resourceVersion': '5'},
                                          'spec': {'priority': 10, 'podPriorityClassName': 'argo-ci-urgent'}}
                                   for name in ['pr-1', 'pr-1-vm']})
        self.assertIn('raised pr-1 to priority 10: its PR has ci-priority', log)

    def test_below_urgent_raises_the_priority_only(self):
        patches, _ = raise_runs({'pr-1': run('pr-1', 1)}, 9)
        self.assertEqual(patches['pr-1']['spec'], {'priority': 9})

    def test_leaves_alone_a_run_that_is_done_stopping_skipped_or_not_lower(self):
        done = run('pr-1', 1)
        done['metadata']['labels'] = {'workflows.argoproj.io/completed': 'true'}
        for live in [done, run('pr-1', 1, shutdown='Stop'), run('pr-1', 1, skip=True),
                     run('pr-1', 10), run('pr-1', 12)]:
            self.assertEqual(raise_runs({'pr-1': live}, 10)[0], {})

    def test_a_missing_vm_run_is_not_an_error(self):
        patches, _ = raise_runs({'pr-1': run('pr-1', 1)}, 10)
        self.assertEqual(list(patches), ['pr-1'])


class JanitorUrgentTests(unittest.TestCase):
    def test_urgent_waiter_stops_a_normal_holder_of_the_awaited_lock(self):
        items = [run('old-app', 1, '2026-10-16T06:03:14Z', holds=VM),
                 run('fix-vm', 10, waits=VM)]
        self.assertEqual(stops(items), [[VM, 'old-app', 'old-app-uid', '5', '1']])

    def test_ci_main_waiter_makes_no_room(self):
        # 16 Oct 2026 CI Main waited behind an old app run; ADR 0014 gives
        # that to Urgent alone, and CI Main is below Urgent so it cannot
        # starve it.
        items = [run('old-app', 1, '2026-10-16T06:03:14Z', holds=VM), run('main-vm', 9, waits=VM)]
        self.assertEqual(stops(items), [])

    def test_lowest_priority_then_latest_started_goes(self):
        items = [run('a', 2, '2026-10-16T06:00:00Z', holds=SLOT),
                 run('b', 0, '2026-10-16T06:00:00Z', holds=SLOT),
                 run('c', 0, '2026-10-16T06:30:00Z', holds=SLOT),
                 run('fix', 10, waits=SLOT)]
        self.assertEqual([r[1] for r in stops(items)], ['c'])

    def test_one_stop_per_awaited_lock(self):
        items = [run('h1', 1, '2026-10-16T06:00:00Z', holds=SLOT),
                 run('h2', 1, '2026-10-16T06:10:00Z', holds=VM),
                 run('fix1', 10, waits=SLOT), run('fix2', 11, waits=SLOT), run('fix3', 10, waits=VM)]
        self.assertEqual(sorted(r[1] for r in stops(items)), ['h1', 'h2'])

    def test_ci_main_and_urgent_holders_skip_and_stopping_runs_are_left_alone(self):
        for holder in [run('h', 9, '2026-10-16T06:00:00Z', holds=VM),
                       run('h', 10, '2026-10-16T06:00:00Z', holds=VM),
                       run('h', 1, '2026-10-16T06:00:00Z', holds=VM, skip=True),
                       run('h', 1, '2026-10-16T06:00:00Z', holds=VM, shutdown='Stop')]:
            with self.subTest(holder=holder['spec'], skip=holder['metadata']['annotations']):
                self.assertEqual(stops([holder, run('fix', 10, waits=VM)]), [])

    def test_nothing_stops_without_an_urgent_waiter_or_for_another_lock(self):
        self.assertEqual(stops([run('h', 1, '2026-10-16T06:00:00Z', holds=VM), run('w', 8, waits=VM)]), [])
        self.assertEqual(stops([run('h', 1, '2026-10-16T06:00:00Z', holds=SLOT), run('w', 10, waits=VM)]), [])

    def test_no_second_stop_while_the_first_is_finishing(self):
        stopping = run('h1', 1, '2026-10-16T06:00:00Z', holds=VM, shutdown='Stop')
        stopping['metadata']['annotations']['argo-ci/preempted'] = '1792083600'
        items = [stopping, run('h2', 1, '2026-10-16T06:10:00Z', holds=SLOT),
                 run('fix', 10, waits=VM), run('fix2', 10, waits=SLOT)]
        self.assertEqual([r[1] for r in stops(items)], ['h2'])

    def test_waiting_message_on_a_node_counts(self):
        waiter = run('fix', 10)
        waiter['status']['nodes'] = {'n': {'message': 'Waiting for %s lock. Lock status: 0/1' % VM}}
        self.assertEqual([r[1] for r in stops([run('h', 1, '2026-10-16T06:00:00Z', holds=VM), waiter])], ['h'])

    def test_stop_patch_marks_the_run_for_ci_rerun(self):
        match = re.search(r"jq -cn --arg uid \"\$uid\" --arg rv \"\$rv\" --arg now \"\$now\" '(.+?)'", janitor_source(), re.S)
        self.assertIsNotNone(match)
        result = subprocess.run(['jq', '-cn', '--arg', 'uid', 'u', '--arg', 'rv', '5', '--arg', 'now', '100', match[1]],
                                capture_output=True, text=True, check=True)
        self.assertEqual(json.loads(result.stdout), {
            'metadata': {'uid': 'u', 'resourceVersion': '5',
                         'annotations': {'argo-ci/preempted': '100', 'argo-ci/janitor-stopped': '100'}},
            'spec': {'shutdown': 'Stop'}})


if __name__ == '__main__':
    unittest.main()
