"""Properties of the github-poller's find step and of ci-rerun as they read
GitHub side by side: how long a GitHub read may take, the pool of jobs the
reads run in, when the prefetch phase ends, how a Run Record outage in one
job stops the rest sending, how older runs of a head are ended, and how
ci-rerun spreads its reads over the repos.

Shell functions are cut from the real manifests (props.function) and run
with stubs for what they call (GitHub, Kubernetes, the clock), so the test
runs the code that ships.

Each property names the bug it would have caught (tests/bugs.tsv); the ledger runs
it on the code from just before that bug's fix and expects it to fail."""
import json
import re
import shlex
import subprocess
import tempfile
import unittest
from pathlib import Path

from hypothesis import given, settings, strategies as st

import props


def find_source():
    """The github-poller find step's script."""
    return props.template('github-poller.yaml', 'find')['script']['source']


def one_line(src, name):
    """A one-line shell function `name() { ...; }` (props.function wants
    the closing brace on a line of its own)."""
    m = re.search(r'^[ \t]*' + re.escape(name) + r'\(\) \{.*\}[ \t]*$', src, re.M)
    if not m:
        raise KeyError(f'no one-line shell function {name}')
    return m.group(0).strip() + '\n'


def func(src, name):
    """NAME, whether written on one line or many."""
    try:
        return one_line(src, name)
    except KeyError:
        return props.function(src, name)


def has(src, name):
    return re.search(r'^[ \t]*' + re.escape(name) + r'\(\) \{', src, re.M) is not None


def run(script, *args, timeout=60, env=None):
    try:
        return props.sh(script, *args, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        raise AssertionError(f'the script did not end in {timeout}s (a job or a slot was lost)')


# A GitHub read as the poller's curl sees it.
def curl_options(text):
    toks = shlex.split(text)
    out = {}
    for i, t in enumerate(toks):
        if t.startswith('--') and i + 1 < len(toks) and not toks[i + 1].startswith('--'):
            out[t[2:]] = float(toks[i + 1])
    return out


def cut_at(opts, rate, sends_for, total):
    """When curl, with these options, gives up on one try of an answer that
    sends `rate` bytes a second for `sends_for` seconds, then nothing, and
    would be complete at `total` seconds; None if it completes. curl's
    --max-time cuts any read at that age; --speed-limit L --speed-time T
    cuts one that has sent under L bytes a second for T seconds (T is 30
    when only L is given)."""
    cuts = []
    if 'max-time' in opts:
        cuts.append(opts['max-time'])
    if 'speed-limit' in opts:
        slow = opts.get('speed-time', 30)
        cuts.append(slow if rate < opts['speed-limit'] else sends_for + slow)
    cut = min(cuts) if cuts else None
    return cut if cut is not None and cut < total else None


class GitHubReadProperties(unittest.TestCase):
    """A poll's GitHub calls share about a minute: a stalled one must give
    up soon, and a big one still arriving must not."""

    @given(st.floats(1024, 1e6), st.floats(0.1, 35))
    def test_an_answer_still_arriving_is_never_cut_and_a_stalled_one_gives_up_soon(self, rate, seconds):
        # #827 (9f48cacb): every poller read gave up after 10 s in all
        # (--max-time 10), so a long PR list or events page still arriving
        # was cut off on both tries and its repo skipped every poll. Only
        # silence should cut a read.
        opts = curl_options(re.search(r'CURL_LIMITS="([^"]*)"', find_source()).group(1))
        self.assertIsNone(cut_at(opts, rate, seconds, seconds),
                          f'{opts}: an answer of {rate:.0f} B/s that ends after {seconds:.1f}s is cut off')
        # The same answer gone silent after `seconds` gives up within 15 s.
        cut = cut_at(opts, rate, seconds, float('inf'))
        self.assertIsNotNone(cut, f'{opts}: a stalled read never gives up')
        self.assertLessEqual(cut - min(seconds, cut), 15, f'{opts}: a read silent from {seconds:.1f}s gives up at {cut}s')


def pool_script(src):
    return ('set -eu\npool_note=\n' + func(src, 'pool_open') + func(src, 'pool_run') +
            'job() { _id=$1; shift; for s in "$@"; do [ "$s" != x ] || false; echo "$_id $s" >>"$LOG"; done; }\n')


class PoolProperties(unittest.TestCase):
    """pool_run runs a job in the background, never more than 12 at once."""

    @settings(max_examples=15)
    @given(st.lists(st.tuples(st.integers(1, 5), st.one_of(st.none(), st.integers(0, 4))), min_size=1, max_size=20))
    def test_a_pool_job_stops_at_its_first_failure_and_always_gives_its_slot_back(self, jobs):
        # #910 review (65adcaf6): pool_run ran `"$@" || :`, which turns set -e
        # off inside the job: prefetch_repo and read_st carried on past a
        # failed step and wrote what it should have stopped. A job must stop
        # at its first failure, as a plain background job does, and still
        # give its slot back.
        src = find_source()
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / 'log'
            calls = ''.join(
                'pool_run job ' + str(i) + ' ' + ' '.join('x' if k == fail else str(k) for k in range(n)) + '\n'
                for i, (n, fail) in enumerate(jobs))
            # All 12 slots must be back once the jobs end: a lost one would
            # leave this read waiting (and the next pool_run of a poll).
            script = (pool_script(src) + 'pool_open\n' + calls + 'wait\n'
                      'i=0; while [ "$i" -lt 12 ]; do read -r _ <&9; i=$((i + 1)); done; echo slots\n')
            r = run(script, env={'PATH': '/usr/bin:/bin', 'LOG': str(log)}, timeout=30)
            got = sorted(log.read_text().split('\n')) if log.exists() else []
        want = sorted(f'{i} {k}' for i, (n, fail) in enumerate(jobs) for k in range(n if fail is None else min(n, fail)))
        self.assertEqual([g for g in got if g], want, f'steps run (a job ran on past its failure)\n{r.stderr}')
        self.assertEqual(r.stdout.strip(), 'slots', r.stderr)

    @settings(max_examples=25)
    @given(st.integers(0, 400))
    def test_a_statuses_read_that_waited_for_a_slot_past_the_cut_off_reads_nothing(self, elapsed):
        # #910 review (65adcaf6): the loop that puts the Statuses reads in
        # the pool stops at 150 s, but a read put there just before may wait
        # for a slot and run well after; read_st made its read anyway, time
        # the poll no longer had. Once past the cut-off a read makes no call.
        src = find_source()
        cutoff = int(re.search(r'over (\d+) && break\s*\n[^\n]*pool_run read_st', src).group(1))
        with tempfile.TemporaryDirectory() as d:
            script = ('pf=$1; poll_start=1000; date() { echo "$NOW"; }\n'
                      'statuses_of() { echo "$1 $2" >>"$pf/calls"; echo "[]"; }\n'
                      + func(src, 'pf_dir') + func(src, 'over') + func(src, 'read_st') +
                      'mkdir -p "$(pf_dir o/r)"; echo tok >"$(pf_dir o/r)/token"\n'
                      'NOW=$((1000 + $2)); read_st o/r abc123\n')
            run(script, d, str(elapsed))
            read = (Path(d) / 'calls').exists()
        self.assertEqual(read, elapsed < cutoff, f'{elapsed}s in, cut-off {cutoff}s: read {read}')


class PrefetchPhaseProperties(unittest.TestCase):
    @settings(max_examples=20)
    @given(st.lists(st.integers(0, 120), min_size=1, max_size=8), st.integers(1, 90))
    def test_the_prefetch_phase_ends_when_the_last_prefetch_ended(self, ends, late):
        # #827 step 3 (4eaa0663): reads_done marked the prefetch phase's end
        # when it got to the last prefetch's note, which can be long after
        # that prefetch ended while it waits for a pool slot for another
        # repo's Statuses reads; ci_poller_phase_seconds put that wait in the
        # prefetch. The phase ends when the last prefetch itself ended,
        # however late reads_done hears of it.
        src = find_source()
        repos = [f'o/r{i}' for i in range(len(ends))]
        order = sorted(range(len(ends)), key=lambda i: ends[i])
        with tempfile.TemporaryDirectory() as d:
            pf = Path(d) / 'pf'
            pf.mkdir()
            clock = Path(d) / 'clock'
            jobs = ''.join(f'echo {1000 + ends[i]} >"$CLOCK"; prefetch_job {repos[i]}; '
                           f'echo "P {repos[i]}" >>"$NOTES"\n' for i in order)
            script = ('pf=$1 CLOCK=$2 NOTES=$3 repos=$4 poll_start=1000 me_cached= who=\n'
                      'date() { cat "$CLOCK"; }\n'
                      'prefetch_repo() { mkdir -p "$(pf_dir "$1")"; }\n'
                      'repo_reads() { : >"$(pf_dir "$1")/reads"; }\n'
                      'over() { false; }\n'
                      + func(src, 'pf_dir') + func(src, 'prefetch_job') + func(src, 'reads_done') + jobs +
                      # reads_done hears of them all only `late` seconds after the last.
                      f'echo {1000 + max(ends) + late} >"$CLOCK"\n'
                      'exec 7<"$NOTES" 8>"$pf/ready"\n'
                      'reads_done\n'
                      'cat "$pf/t-prefetch"\n')
            r = run(script, str(pf), str(clock), str(Path(d) / 'notes'), ' '.join(repos))
        self.assertEqual(r.stdout.strip(), str(1000 + max(ends)), r.stderr)


class RecordOutageProperties(unittest.TestCase):
    @settings(max_examples=15)
    @given(st.integers(1, 4), st.lists(st.sampled_from(['precord', 'close_entries']), min_size=1, max_size=6),
           st.integers(1, 3))
    def test_after_a_pool_job_loses_an_event_the_poll_sends_the_run_record_nothing(self, jobs, later, tries):
        # #827 (9364276f): a pool job (a background subshell) that lost an
        # event to a Run Record outage could not turn the loop's RECORD_SEND
        # off, so the loop's own events, its Entries reads of cleared runs
        # and Not Offered kept calling a service that was down. However many
        # jobs lose an event side by side, nothing after them calls it.
        src = find_source()
        record_sh = props.configmap('scripts.yaml', 'record.sh')
        defs = ''.join(func(src, n) for n in ('record_on', 'record_failed') if has(src, n))
        defs += func(src, 'precord') + func(src, 'close_entries')
        sends = {'precord': 'precord stopped o/r 7 abc run-1 1 check=c reason_code=x reason_text=y\n',
                 'close_entries': 'close_entries o/r 7 abc newer_commit "newer commit"\n'}
        with tempfile.TemporaryDirectory() as d:
            calls = Path(d) / 'calls'
            script = (record_sh +
                      # The Run Record is down: every call fails to connect.
                      'curl() { echo call >>"$CALLS"; return 7; }\n'
                      'seen_now=2026-11-24T00:00:00Z\n' + defs +
                      ''.join('{ ' + sends['precord'].strip() + '; } &\n' for _ in range(jobs)) +
                      'wait\necho jobs-done >>"$CALLS"\n' + ''.join(sends[s] for s in later))
            r = run(script, env={'PATH': '/usr/bin:/bin', 'CALLS': str(calls), 'RECORD_SEND': '1',
                                 'RECORD_URL': 'http://run-record.invalid', 'RECORD_RETRY_DELAY': '0',
                                 'RECORD_ATTEMPTS': str(tries), 'RECORD_FAILURES_FILE': str(Path(d) / 'failures')})
            lines = calls.read_text().split()
        after = lines[lines.index('jobs-done') + 1:]
        self.assertGreater(len(lines) - len(after), 1, 'the jobs never called the Run Record')
        self.assertEqual(after, [], f'{len(after)} calls after a job lost an event\n{r.stderr}')


# GitHub as ci-rerun's stubs show it: every read takes a moment and notes
# when it started and ended; an empty repo answers its head with a 409.
RERUN_GITHUB = r'''
. "$REAL_GITHUB"
_read() { _s=$(date +%s%N); sleep 0.2; echo "$_s $(date +%s%N) $*" >>"$CALLS"; }
sha_of() { printf '%s' "$1" | sha1sum | cut -c1-40; }
installation_token() { echo tok; }
ci_login() { echo ci-bot; }
watched_repos() { printf '%s\n' $REPOS; }
gh_api() {
  _read "$2"
  _r=$(printf '%s' "$2" | sed -n 's|^/repos/\([^/]*/[^/?]*\).*|\1|p')
  case "$2" in
    */commits/main)
      case " $EMPTY " in *" $_r "*) echo "gh_api: GET $2: HTTP 409 Git Repository is empty" >&2; return 1 ;; esac
      printf '{"sha":"%s"}\n' "$(sha_of "$_r main")" ;;
    */pulls\?*)
      case " $EMPTY " in *" $_r "*) echo '[]'; return 0 ;; esac
      printf '[{"number":1,"updated_at":"2026-11-06T00:00:00Z","labels":[],"head":{"sha":"%s","repo":{"full_name":"%s"}}}]\n' \
        "$(sha_of "$_r pr")" "$_r" ;;
    /repos/*/*) echo '{"default_branch":"main"}' ;;
    *) echo '[]' ;;
  esac
}
# No Status yet on any head: nothing to re-run, so nothing goes to Kubernetes.
ci_statuses() { _read "statuses $1 $2"; echo '[]'; }
'''


def rerun(repos, empty):
    """ci-rerun's script with GitHub stubbed. Returns the GitHub reads, each
    (start ns, end ns, what), and the log."""
    src = props.template('rerun.yaml', 'rerun')['script']['source']
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        (d / 'github.sh').write_text(props.configmap('scripts.yaml', 'github.sh'))
        (d / 'stub.sh').write_text(RERUN_GITHUB)
        (d / 'sa').mkdir()
        (d / 'sa/namespace').write_text('argo-ci')
        (d / 'sa/token').write_text('t')
        script = re.sub(r'\$\([A-Z][A-Z_]*\)', '', src)
        script = re.sub(r'^.*\bapk add\b.*$', ':', script, flags=re.M)
        script = (script.replace('. /ci-scripts/github.sh', '. "$STUB"')
                  .replace('/var/run/secrets/kubernetes.io/serviceaccount', str(d / 'sa'))
                  .replace('https://kubernetes.default.svc', 'http://127.0.0.1:9'))
        r = run(script, timeout=120, env={
            'PATH': '/usr/bin:/bin', 'HOME': str(d), 'STUB': str(d / 'stub.sh'), 'REAL_GITHUB': str(d / 'github.sh'),
            'CALLS': str(d / 'calls'), 'REPOS': ' '.join(repos), 'EMPTY': ' '.join(empty), 'FAST_LABEL': 'urgent',
            'DIRECT_ROUTE_LOGIN': '', 'DIRECT_ROUTE_REPOS': '', 'RERUN_TAKEOVER': '300', 'TIER_URGENT': '10',
            'TIER_CI_MAIN': '9', 'TIER_NORMAL': '1', 'FAST_PATHS': ''})
        lines = (d / 'calls').read_text().splitlines() if (d / 'calls').exists() else []
    calls = [(int(s), int(e), what) for s, e, what in (l.split(' ', 2) for l in lines)]
    return calls, r


def most_at_once(calls):
    return max((sum(1 for s, e, _ in calls if s <= t < e) for t, _, _ in calls), default=0)


class RerunProperties(unittest.TestCase):
    @settings(max_examples=6)
    @given(st.lists(st.text('abcdefgh', min_size=1, max_size=5), min_size=2, max_size=10, unique=True), st.data())
    def test_rerun_reads_its_repos_side_by_side_and_skips_an_empty_repo(self, names, data):
        # #624 (683e390b): ci-rerun made each repo's GitHub reads one after
        # another, about four a repo plus one a commit, so with 30 or more
        # repos it hit its step deadline every run and never reached the
        # later repos; an empty repo (409 on its head) cost calls too. The
        # repos' reads go side by side; an empty repo's head is read once and
        # nothing more is asked about it; every other repo's heads are looked at.
        repos = [f'o/{n}' for n in names]
        empty = data.draw(st.lists(st.sampled_from(repos), unique=True, max_size=len(repos) - 1))
        calls, r = rerun(repos, empty)
        self.assertEqual(r.returncode, 0, r.stderr[-3000:])
        self.assertGreater(most_at_once(calls), 1, f'{len(calls)} GitHub reads, one at a time\n{r.stderr[-2000:]}')
        for repo in empty:
            heads = [w for _, _, w in calls if w == f'/repos/{repo}/commits/main']
            self.assertLessEqual(len(heads), 1, f'{repo} is empty; its head was read {len(heads)} times')
            self.assertEqual([w for _, _, w in calls if w.startswith(f'statuses {repo} ')], [],
                             f'{repo} is empty; its Statuses were read')
        for repo in set(repos) - set(empty):
            self.assertTrue(any(w.startswith(f'statuses {repo} ') for _, _, w in calls),
                            f'{repo} was never looked at\n{r.stderr[-2000:]}')


def supersede_defs(src):
    """The find step's code that ends the older runs of a head, as a
    function `supersede` of $runs, $key and $name. Before #131 it was a loop
    inline in the poll's head loop; that loop is taken as it stood."""
    if has(src, 'supersede'):
        return ''.join(func(src, n) for n in ('clear_waiting', 'supersede_one', 'supersede_all', 'supersede')
                       if has(src, n))
    lines = src.splitlines()
    for i, line in enumerate(lines):
        if re.match(r'\s*for old in \$\(printf .%s. "\$runs" \| jq .*--arg k "\$key"', line):
            indent = line[:len(line) - len(line.lstrip())]
            end = lines.index(indent + 'done', i)
            return 'supersede() {\n' + '\n'.join(lines[i:end + 1]) + '\n}\n'
    raise KeyError('no code that ends the older runs of a head')


SUPERSEDE_STUBS = r'''
side_run() { "$@"; }
kube() {
  _m=GET _u=
  while [ $# -gt 0 ]; do
    case "$1" in -X) _m=$2; shift ;; -H | -d) shift ;; *) _u=$1 ;; esac
    shift
  done
  echo "$_m ${_u##*/}" >>"$KLOG"
  [ "$_m" != GET ] || cat "$RUNS_DIR/${_u##*/}.json"
}
set_status() { :; }
ci_statuses() { echo '[]'; }
installation_token() { echo tok; }
ci_login() { echo ci-bot; }
close_entries() { :; }
post_check_run() { :; }
precord() { :; }
'''

PHASES = ['Pending', 'Running', 'Succeeded', 'Failed']


@st.composite
def old_runs(draw):
    """Runs in the list: some of this head (key k), some of another."""
    runs = []
    for i in range(draw(st.integers(1, 6))):
        phase = draw(st.sampled_from(PHASES + [None]))
        labels = {'app.kubernetes.io/part-of': 'argo-ci', 'argo-ci/head': draw(st.sampled_from(['k', 'k', 'other'])),
                  'argo-ci/sha': f'{i:040x}'}
        if phase:
            labels['workflows.argoproj.io/phase'] = phase
        if phase in ('Succeeded', 'Failed'):
            labels['workflows.argoproj.io/completed'] = 'true'
        if phase in ('Pending', 'Running', None) and draw(st.booleans()):
            labels['argo-ci/stopped'] = 'true'
        runs.append({'name': f'ci-o-r-{i:012x}', 'resourceVersion': str(100 + i), 'labels': labels})
    return runs


class SupersedeProperties(unittest.TestCase):
    @settings(max_examples=20)
    @given(old_runs(), st.sampled_from(['pull/7', 'main']))
    def test_an_older_run_still_queued_is_deleted_a_started_one_stopped_and_no_other_touched(self, runs, ref):
        # #131 (32cbcf8b): a new head only told the older runs of its PR or
        # branch to stop. Argo acts on Stop only once a run holds a slot, so
        # a stopped run still queued kept its place ahead of newer runs. An
        # older unfinished run of the head still queued is deleted; one that
        # started is stopped (once); a finished run, another head's run and
        # the new run itself are never touched.
        src = find_source()
        name = 'ci-o-r-ffffffffffff'
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            for run_ in runs:
                (d / f'{run_["name"]}.json').write_text(json.dumps({
                    'metadata': {'name': run_['name'], 'resourceVersion': run_['resourceVersion'],
                                 'labels': run_['labels']},
                    'spec': {'arguments': {'parameters': [{'name': 'repo', 'value': 'o/r'},
                                                          {'name': 'sha', 'value': run_['labels']['argo-ci/sha']},
                                                          {'name': 'ref', 'value': ref}]}}}))
            script = (SUPERSEDE_STUBS + supersede_defs(src).replace('/tmp/stopped.jsonl', str(d / 'stopped.jsonl')) +
                      'runs=$1 key=k name=$2 repo=o/r ref=$3 sha=$(printf %040d 0) tok_repo= me=ci-bot\n'
                      'url=https://kube.invalid/workflows RUN_URL=https://argo.invalid/workflows\n'
                      'supersede\n')
            r = run(script, json.dumps(runs), name, ref,
                    env={'PATH': '/usr/bin:/bin', 'KLOG': str(d / 'klog'), 'RUNS_DIR': str(d)})
            writes = [tuple(l.split()) for l in ((d / 'klog').read_text().splitlines() if (d / 'klog').exists() else [])
                      if not l.startswith('GET ')]
        want = []
        for run_ in runs:
            lab = run_['labels']
            if lab['argo-ci/head'] != 'k' or lab.get('workflows.argoproj.io/completed') == 'true':
                continue
            if lab.get('workflows.argoproj.io/phase', 'Pending') == 'Pending':
                want.append(('DELETE', run_['name']))
            elif 'argo-ci/stopped' not in lab:
                want.append(('PATCH', run_['name']))
        self.assertEqual(sorted(writes), sorted(want), f'Kubernetes writes for the runs {json.dumps(runs)}\n{r.stderr}')


if __name__ == '__main__':
    unittest.main()
