"""Properties of the VM Lane: where a vm check may run, the locks a run's vm
checks take, and what a failed vm check leaves behind (its GitHub status
line and its last lines in the run).

Each property names the bug it would have caught (tests/bugs.tsv); the ledger runs
it on the code from just before that bug's fix and expects it to fail."""
import tarfile
import json
import io
import re
import tempfile
import unittest
from pathlib import Path

from hypothesis import given, settings, strategies as st

import props
from test_status_props import quiet
from test_template_props import argo_docs, templates

PLACEHOLDER = re.compile(r'\{\{\s*([^{}]*?)\s*\}\}')


def local_templates(name):
    out = {}
    for d in props.docs(props.engine(name)):
        out.update({t['name']: t for t in templates(d)})
    return out


def calls(t):
    """The steps and DAG tasks of template T."""
    for group in t.get('steps') or []:
        yield from group
    yield from ((t.get('dag') or {}).get('tasks') or [])


def vm_lock(t):
    """True if template T takes the cluster's VM lock (ci-limits/vm)."""
    sems = (t.get('synchronization') or {}).get('semaphores') or []
    return any((s.get('configMapKeyRef') or {}).get('key') == 'vm' for s in sems)


def run_mutexes(t):
    """T's mutexes that are named after its own run."""
    return {m.get('name') for m in (t.get('synchronization') or {}).get('mutexes') or []
            if '{{workflow.name}}' in str(m.get('name'))}


# ---------------------------------------------------------------- re-offers

class Walk:
    """Runs a template's steps as Argo would, as far as which steps run:
    each `when` is evaluated with the route step's outputs drawn from
    OFFERS, and each local template a step calls is entered and gives its
    caller the outputs it reads from its own steps (valueFrom.parameter
    only). A templateRef (the router's route, ci-report's github) and a
    template that takes the cluster's VM are leaves."""

    def __init__(self, tmpl, wf, offers, cluster):
        self.tmpl, self.wf, self.offers, self.cluster = tmpl, wf, offers, cluster
        self.ran, self.refs, self.args = [], [], {}

    def lookup(self, ref, inputs, steps):
        if ref.startswith('inputs.parameters.'):
            return inputs.get(ref[len('inputs.parameters.'):], '')
        if ref.startswith('workflow.parameters.'):
            return self.wf.get(ref[len('workflow.parameters.'):], '')
        m = re.match(r'steps\.([\w-]+)\.outputs\.parameters\.([\w-]+)$', ref)
        if m:
            return steps.get(m.group(1), {}).get(m.group(2), '')
        return ''

    def expr(self, text, inputs):
        """An argument's {{=...}} expression over inputs and workflow
        parameters (asInt and arithmetic), or None."""
        e = text.strip()[3:-2]
        e = re.sub(r'\basInt\(', 'int(', e)
        e = re.sub(r"inputs\.parameters\.([\w-]+)", r"I['\1']", e)
        e = re.sub(r"workflow\.parameters\['([^']+)'\]", r"W['\1']", e)
        try:
            return str(eval(e, {'__builtins__': {}, 'int': int}, {'I': inputs, 'W': self.wf}))
        except Exception:
            return None

    def run(self, name, args, depth=0):
        if depth > 60:
            raise AssertionError('offers never end: 60 templates deep')
        self.ran.append(name)
        if name in self.cluster:
            return
        t = self.tmpl[name]
        inputs = {p['name']: str(p.get('value', p.get('default', '')))
                  for p in (t.get('inputs') or {}).get('parameters', [])}
        inputs.update(args)
        steps = {}
        for group in t.get('steps') or []:
            for step in group:
                if 'when' in step:
                    w = PLACEHOLDER.sub(lambda m: self.lookup(m.group(1), inputs, steps), step['when'])
                    py = w.replace('&&', ' and ').replace('||', ' or ')
                    if not eval(py, {'__builtins__': {}}, {}):
                        continue
                a = {}
                for p in (step.get('arguments') or {}).get('parameters', []):
                    v = str(p.get('value', ''))
                    if v.strip().startswith('{{='):
                        v = self.expr(v, inputs)
                    else:
                        v = PLACEHOLDER.sub(lambda m: self.lookup(m.group(1), inputs, steps), v)
                    a[p['name']] = v
                if 'templateRef' in step:
                    self.refs.append(step['templateRef']['template'])
                    if step['templateRef']['template'] == 'route':
                        # What the step hands the router, for an offer
                        # that answers from its inputs (since, wait-seconds).
                        self.args = a
                        steps[step['name']] = self.offers()
                    continue
                out = self.run(step['template'], a, depth + 1)
                if out is not None:
                    steps[step['name']] = out
        # A local template's outputs read its own steps (routed-offer's are
        # its route step's), so a caller's `when` sees what the offer said.
        out = {}
        for p in (t.get('outputs') or {}).get('parameters', []):
            vf = p.get('valueFrom') or {}
            if 'parameter' in vf:
                v = PLACEHOLDER.sub(lambda m: self.lookup(m.group(1), inputs, steps), str(vf['parameter']))
                out[p['name']] = v
        return out


fallbacks = st.one_of(st.sampled_from(['no-claim', 'boot-failed', 'download-failed', 'image would not boot']),
                      st.text('abcdefghijklmnopqrstuvwxyz -:', min_size=1, max_size=20).filter(str.strip))
offers = st.fixed_dictionaries({
    'fallback': st.one_of(st.just(''), fallbacks, fallbacks, fallbacks),
    'reoffer': st.sampled_from(['', '', '', 'stop']),
    'rc': st.sampled_from(['0', '1', '2', '125']),
    'why': st.sampled_from(['', 'FAIL: x']),
})


class ReofferProperties(unittest.TestCase):

    @settings(max_examples=25)
    @given(st.data(), st.integers(2, 25))
    def test_a_routed_vm_check_is_never_run_in_the_cluster_and_is_reported_once(self, data, cap):
        # #505 (b05f945e): a routed vm check the host did not run (nobody
        # claimed it, the image would not boot, the download failed) went to
        # vm-check, the cluster's VM, a single slot a run could wait hours
        # for (30 Oct 2026: the node was overloaded). Whatever each offer
        # answers, no step takes the cluster's VM and the check ends in
        # exactly one report.
        tmpl = local_templates('repo-ci-vm.yaml')
        cluster = {n for n, t in tmpl.items() if vm_lock(t)} | {'vm-check', 'run-vm'}
        answers = []

        def offer():
            answers.append(data.draw(offers))
            return answers[-1]

        w = Walk(tmpl, {'vm-reoffer-cap': str(cap), 'share': 'r', 'attempt': '1', 'base': ''}, offer, cluster)
        w.run('routed-vm-check', {'name': 'c', 'file': 'c.sh', 'fetch': '', 'image': 'img', 'runon': 'host'})
        took = [n for n in w.ran if n in cluster]
        self.assertEqual(took, [], f'the cluster VM ran it after these offers: {answers}')
        self.assertEqual(w.refs.count('github'), 1, (answers, w.refs))


def none_offer(fallback, repeats, reoffer='yes'):
    """What the router answers for a `# argo-ci fallback: none` Check whose
    header it read: reoffer "yes", or "stop" when the fallback is one another
    offer would only repeat (REPEATS); a run the host took has no fallback.
    REOFFER '' is an ordinary Check's answer."""
    if reoffer and fallback and repeats:
        reoffer = 'stop'
    return {'fallback': fallback, 'reoffer': reoffer, 'rc': '1' if fallback else '0', 'why': '',
            'phases': '', 'phase_check': '', 'offered-at': ''}

ROUTER = 'components/pull-lane/router.yaml'

T0 = 1_790_000_000


def host_state(claimed, n, since, wait, now):
    """What the router's host-state is for, after an offer (#1271): '' when an
    Agent claimed the Job, the caller gave no since (a first offer never
    waits) or the lane list failed (N None: the old cap); "gone" when the lane
    holds no claimed Job; else "busy" while since + wait is still ahead of
    NOW, and "busy-cap" once it is not (or since or wait is not a number)."""
    if claimed or not since or n is None:
        return ''
    if n == 0:
        return 'gone'
    if not (since.isdigit() and wait.isdigit()):
        return 'busy-cap'
    return 'busy' if int(since) + int(wait) - now > 0 else 'busy-cap'


def router_block(test, marker):
    """The text between `# MARKER begin` and `# MARKER end` in the router's
    script (an assertion failure where the block is not there)."""
    src = props.template(ROUTER, 'route')['script']['source']
    test.assertIn(f'# {marker} begin', src)
    return src.split(f'# {marker} begin')[1].split(f'# {marker} end')[0]

answers = st.tuples(st.sampled_from(['no-claim'] * 6 + ['', 'podman', 'no-result']),
                    st.sampled_from([1, 1, 1, 2, 0, None]))


# ------------------------------------------------------------- vm locks

class VmLockProperties(unittest.TestCase):

    def test_a_runs_vm_checks_never_hold_more_than_one_vm_lock_at_once(self):
        # #172 (4f0c3b9a): vm-check took the ci-limits/vm lock per check,
        # under vm-checks' loop. Its parallelism of 1 counts pods, so a check
        # holding its lock with no pod (a retry waiting, or between source and
        # run-vm) let the next check take a second lock: one run held both
        # VMs while running one (15 Oct). Rule, for every Argo template of
        # the Engine: a template that takes the vm lock and is run once per
        # item of a loop (directly or under a template that is) also takes a
        # mutex named after its run, the same one for all such templates, so
        # one run's checks hold the lock one at a time.
        bad, checked = [], 0
        for path, doc in argo_docs():
            ts = {t['name']: t for t in templates(doc)}
            fanned, changed = set(), True
            while changed:
                changed = False
                for name, t in ts.items():
                    for c in calls(t):
                        callee = c.get('template')
                        if callee in ts and callee not in fanned and (
                                name in fanned or any(k in c for k in ('withParam', 'withItems', 'withSequence'))):
                            fanned.add(callee)
                            changed = True
            locked = [n for n in fanned if vm_lock(ts[n])]
            checked += len([n for n in ts if vm_lock(ts[n])])
            common = set.intersection(*(run_mutexes(ts[n]) for n in locked)) if locked else set()
            for n in locked:
                if not common:
                    bad.append(f'{path.relative_to(props.ROOT)}: {doc["metadata"].get("name")}/{n} '
                               f'(mutexes named after the run: {sorted(run_mutexes(ts[n]))})')
        self.assertGreater(checked, 0, 'no template takes the vm lock: the rule checks nothing')
        self.assertEqual(bad, [], 'vm-locked templates run per loop item without one shared run mutex')

    def test_the_vm_is_taken_per_check_never_for_a_whole_run(self):
        # #212 (deb44b41): repo-ci-vm took the ci-limits/vm lock for the
        # whole run (spec.synchronization), so one PR's dozen vm checks held
        # the VM for up to three hours while every other run's checks waited.
        # Rule, for every Argo run of the Engine: no run takes the vm lock for
        # its whole life, and every template that takes it runs once per item
        # of a loop (directly or under a template that is) and loops over
        # nothing itself, so the lock is held for one check at a time.
        bad, locked_seen = [], 0
        for path, doc in argo_docs():
            where = f'{path.relative_to(props.ROOT)}: {doc["metadata"].get("name")}'
            spec = doc.get('spec') or {}
            spec = spec.get('workflowSpec', spec)
            if vm_lock(spec):
                bad.append(f'{where} takes the vm lock for the whole run')
            ts = {t['name']: t for t in templates(doc)}
            fanned, changed = set(), True
            while changed:
                changed = False
                for name, t in ts.items():
                    for c in calls(t):
                        callee = c.get('template')
                        if callee in ts and callee not in fanned and (
                                name in fanned or any(k in c for k in ('withParam', 'withItems', 'withSequence'))):
                            fanned.add(callee)
                            changed = True
            for n, t in ts.items():
                if not vm_lock(t):
                    continue
                locked_seen += 1
                if n not in fanned:
                    bad.append(f'{where}/{n} takes the vm lock but is not run once per check')
                if any(any(k in c for k in ('withParam', 'withItems', 'withSequence')) for c in calls(t)):
                    bad.append(f'{where}/{n} takes the vm lock around a loop')
        self.assertEqual(bad, [], 'the vm lock is held for more than one check')
        self.assertGreater(locked_seen, 0, 'no template takes the vm lock: the rule checks nothing')

    def test_a_run_that_holds_a_run_slot_never_waits_for_a_vm(self):
        # #173 (6ff79b22): repo-ci held its run slot (the ci-limits/repo-ci
        # semaphore, for its whole life) while its vm checks queued for the
        # vm lock, sometimes for hours, so a few platform PRs filled every
        # slot while 19 runs from other repos waited (15 Oct). Rule, for
        # every Argo run of the Engine: a run that holds a lock for its whole
        # life other than the vm lock takes the vm lock in none of its
        # templates (its vm checks go to a run of their own).
        bad, slots = [], 0
        for path, doc in argo_docs():
            spec = doc.get('spec') or {}
            spec = spec.get('workflowSpec', spec)
            sems = (spec.get('synchronization') or {}).get('semaphores') or []
            held = [(s.get('configMapKeyRef') or {}).get('key') for s in sems]
            if not [k for k in held if k != 'vm']:
                continue
            slots += 1
            bad += [f'{path.relative_to(props.ROOT)}: {doc["metadata"].get("name")}/{t["name"]} '
                    f'(the run holds {held})' for t in templates(doc) if vm_lock(t)]
        self.assertGreater(slots, 0, 'no run holds a run slot: the rule checks nothing')
        self.assertEqual(bad, [], 'templates that wait for a VM inside a run holding a run slot')


# ------------------------------------------------- a failed vm check's output

def failure_script():
    """The shell that turns a failed vm check's /tmp/check.log into what the
    run keeps, run as `sh -c SCRIPT sh RC`: check-result.sh now, before 18
    Oct an inline `if [ "$rc" -ne 0 ]` block of run-vm. None if there is
    neither (the check kept nothing)."""
    try:
        return props.configmap('scripts.yaml', 'check-result.sh')
    except KeyError:
        pass
    for name in ('repo-ci-vm.yaml', 'repo-ci.yaml'):
        try:
            src = props.engine(name).read_text()
        except FileNotFoundError:
            continue
        lines = src.split('\n')
        for i, l in enumerate(lines):
            if l.strip() == 'if [ "$rc" -ne 0 ]; then':
                pad = l[:len(l) - len(l.lstrip())]
                end = next(j for j in range(i + 1, len(lines)) if lines[j] == pad + 'fi')
                block = lines[i:end + 1]
                if any('/tmp/why' in b for b in block):
                    return 'rc=$1\n' + '\n'.join(b[len(pad):] for b in block) + '\n'
    return None


def run_vm_outputs():
    """run-vm's output parameters: name -> the file it is read from."""
    for name in ('repo-ci-vm.yaml', 'repo-ci.yaml'):
        try:
            t = props.template(name, 'run-vm')
        except (FileNotFoundError, KeyError):
            continue
        return {p['name']: (p.get('valueFrom') or {}).get('path')
                for p in (t.get('outputs') or {}).get('parameters', [])}
    raise KeyError('run-vm')


def after_failure(log, rc, shell=None):
    """The files a failed check's pod leaves, keyed by run-vm's output names."""
    src = failure_script()
    out = {}
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / 'check.log').write_text(log, newline='')
        if src is not None:
            r = props.sh(src.replace('/tmp/', f'{d}/'), str(rc), shell=shell)
            assert r.returncode == 0, r.stderr
        for name, path in run_vm_outputs().items():
            if path and path.startswith('/tmp/'):
                f = Path(d) / path[len('/tmp/'):]
                out[name] = f.read_text() if f.exists() else ''
    return out


def report_block():
    """The `case "$RC" in` block of the github template's report action that
    says a failed check's status (ci-report.yaml now, repo-ci.yaml before),
    and whether the template hands the run's why to it as WHY."""
    for name in ('ci-report.yaml', 'repo-ci.yaml'):
        try:
            t = props.template(name, 'github')
        except (FileNotFoundError, KeyError):
            continue
        s = t['script']
        wired = any(e.get('name') == 'WHY' and str(e.get('value', '')).replace(' ', '') == '{{inputs.parameters.why}}'
                    for e in s.get('env', []))
        lines = s['source'].split('\n')
        for i, l in enumerate(lines):
            if l.strip() == 'case "$RC" in':
                pad = l[:len(l) - len(l.lstrip())]
                end = next(j for j in range(i + 1, len(lines)) if re.match(re.escape(pad) + r'esac( ;;)?$', lines[j]))
                block = lines[i:end] + [pad + 'esac']
                if any('Failed (exit' in b for b in block):
                    return '\n'.join(b[len(pad):] for b in block) + '\n', wired
    raise KeyError('github report block')


STUBS = '''set_status() { printf '%s' "$5" >"$OUT"; }
post() { printf '%s' "$2" >"$OUT"; }
flaky_msg() { printf '%s' "$3"; }
rec() { :; }
rec_result() { :; }
ring_soft() { return 1; }
flaky_in() { return 1; }
'''


def failed_status(rc, why, shell=None):
    block, wired = report_block()
    with tempfile.TemporaryDirectory() as d:
        out = Path(d) / 'desc'
        env = {'PATH': '/usr/bin:/bin', 'OUT': str(out), 'RC': str(rc), 'WHY': why if wired else '',
               'PHASES': '', 'CHECK': 'c', 'GROUP': '', 'REPO': 'o/r', 'SHA': 'abc'}
        r = props.sh(STUBS + block, env=env, shell=shell)
        return (out.read_text() if out.exists() else ''), r


line = st.text('abcdefghijklmnopqrstuvwxyz0123456789 .:=-', min_size=1, max_size=80)


class FailedVmCheckProperties(unittest.TestCase):

    @settings(max_examples=25)
    @given(st.lists(st.one_of(line, st.sampled_from(['', ' ', '\t'])), min_size=2, max_size=150),
           st.integers(1, 255), st.sampled_from(props.shells()))
    def test_a_failed_check_keeps_its_last_60_lines_in_the_run(self, lines, rc, shell):
        # #152 (910df109): a failed vm check's pod log is gone (the VM keeps
        # none after exit, and podGC deletes the pod, which "succeeded"), and
        # its status shows one line. The run kept nothing more. Its last 60
        # non-blank lines (200 characters each) are now run-vm's `log` output.
        kept = [l[:200] for l in lines if l.strip()]
        if len(kept) < 2:
            lines, kept = lines + ['a', 'b'], kept + ['a', 'b']
        got = after_failure('\n'.join(lines) + '\n', rc, shell)
        self.assertIn('log', got, f'run-vm keeps no log output: {sorted(got)}')
        self.assertEqual(got['log'].splitlines(), kept[-60:], lines)

    @settings(max_examples=25)
    @given(st.lists(quiet, max_size=8), st.sampled_from(['FAIL', 'FAILED', 'ERROR', 'Error', 'error']),
           st.text('abcdghjkmpqsvwxyz ', min_size=1, max_size=150).map(str.strip).filter(bool),
           st.lists(quiet, max_size=8), st.integers(1, 255), st.sampled_from(props.shells()))
    def test_a_failed_checks_status_quotes_its_error_line(self, before, kind, what, after, rc, shell):
        # #117 (c558afbe): a failed vm check's status said only "Failed (exit
        # N): see the run", and agents have no Argo login to read why. Its
        # last error line (here the only one) now goes from run-vm, through
        # the report step's WHY, into the description, cut to 140.
        err = f'{kind}: {what}'
        why = after_failure('\n'.join(before + [err] + after) + '\n', rc, shell).get('why', '')
        desc, r = failed_status(rc, why.rstrip('\n'), shell)
        self.assertEqual(desc, f'Failed (exit {rc}): {err}'[:140], (before, err, after, why, r.stderr))


def budget_block():
    """vm-check's lines that work out how long a check may run in the VM: the
    `left=$((DEADLINE - ...` line and the code lines just above it."""
    lines = props.engine('repo-ci-vm.yaml').read_text().splitlines()
    ends = [i for i, l in enumerate(lines) if re.match(r'\s*left=\$\(\(DEADLINE - .* - 120\)\)$', l)]
    assert len(ends) == 1, 'the VM budget line moved; update this test'
    start = ends[0]
    while start > 0 and lines[start - 1].strip() and not lines[start - 1].lstrip().startswith('#'):
        start -= 1
    return '\n'.join(lines[start:ends[0] + 1])


def check_time(deadline, pending, uptime, now=1_800_000_000):
    """`left` for a pod made `pending` seconds after source minted its tokens
    whose VM kernel has been up `uptime` seconds; date and /proc/uptime faked."""
    with tempfile.TemporaryDirectory() as t:
        Path(t, 'uptime').write_text(f'{uptime}.42 {uptime * 3}.17\n')
        block = budget_block().replace('/proc/uptime', f'{t}/uptime')
        script = f'date() {{ echo {now}; }}\n{block}\necho "$left"\n'
        r = props.sh(script, env={'PATH': '/usr/bin:/bin', 'DEADLINE': str(deadline),
                                  'MINTED': str(now - pending - uptime)})
        assert r.returncode == 0, r.stderr
        return int(r.stdout.split()[-1])


def sandbox_download():
    """run-sandbox's download container (its source initContainer)."""
    c = props.template('repo-ci-vm.yaml', 'run-sandbox')['initContainers'][0]
    return '\n'.join(map(str, c.get('args') or []))


def relocate(script, moves):
    """script with each path in moves ({regex: new}) replaced, in one pass:
    a new path is never rewritten again, whatever it holds. CI's own temp
    folder can sit under a path like /x/ci/tmp, so tmp itself has /ci/ and /tmp/ in it,
    and a second replace would rewrite inside it."""
    pats = list(moves)
    return re.sub('|'.join(f'({p})' for p in pats),
                  lambda m: moves[pats[m.lastindex - 1]], script)


def sandbox_script(tmp):
    """That container's script with its paths moved under tmp: /tmp/source
    only where it is a path of its own, so /ci/tmp/source.tgz stays inside
    <tmp>/ci."""
    return relocate(sandbox_download(), {r'(?<!\w|/)/tmp/source': f'{tmp}/source', '/ci/': f'{tmp}/ci/'})

# A fake curl for that container. $STATE/dl.<dir> is "ok" or "fail" for that
# dir's tarball download, $STATE/rv.<token> the HTTP code its DELETE gets
# (000: no answer, curl fails). DELETEs go to $STATE/deleted. A download that
# works gives $STATE/src.tgz, a real tarball (tarball()), to -o or stdout: the
# scripts' tar is the real one, since busybox ash (Alpine, and pull-host-1's check
# image) runs its own tar applet whatever PATH says.
SOURCE_CURL = r"""#!/bin/sh
url= del= out= h=
while [ $# -gt 0 ]; do
  case "$1" in
    -X) [ "$2" = DELETE ] && del=1; shift ;;
    -o) out=$2; shift ;;
    -H) case "$2" in "Authorization: Bearer "*) h=${2#Authorization: Bearer } ;; esac; shift ;;
    -w|--retry|--retry-delay|--retry-max-time|--max-time) shift ;;
    http*) url=$1 ;;
  esac
  shift
done
if [ -n "$del" ]; then
  echo "$h" >> "$STATE/deleted"
  code=$(cat "$STATE/rv.$h")
  [ "$code" = 000 ] && exit 7
  printf %s "$code"; exit 0
fi
dir=$(printf %s "$url" | sed 's|.*/repos/[^/]*/\([^/]*\)/tarball/.*|\1|')
echo "$dir" >> "$STATE/fetched"
[ "$(cat "$STATE/dl.$dir")" = ok ] || exit 22
if [ -n "$out" ]; then cat "$STATE/src.tgz" > "$out" || exit 23; else cat "$STATE/src.tgz"; fi
exit 0
"""


def tarball(tmp):
    """$STATE/src.tgz: what GitHub's tarball URL gives, one top folder."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode='w:gz') as t:
        data = b'source\n'
        info = tarfile.TarInfo('o-repo-abc/README')
        info.size = len(data)
        t.addfile(info, io.BytesIO(data))
    (tmp / 'src.tgz').write_bytes(buf.getvalue())

# A fake curl and wget for source and the sandbox pod, by URL. A codeload
# link (what source mints without the App) works for 5 minutes, a token's
# tarball URL for the token's hour: $STATE/age is how many seconds after
# source the pod downloads; a tarball URL needs its token as a Bearer
# header (a private repo). source's Secret POST saves its body in
# $STATE/secret.json, or fails when $STATE/k8s says fail. DELETEs (token
# revokes) answer 204 and note the token in $STATE/revoked. wget is the old
# pod's (busybox wget, before #279's curl image).
LATE_CURL = r"""#!/bin/sh
url= del= out= data= auth=
while [ $# -gt 0 ]; do
  case "$1" in
    -X) [ "$2" = DELETE ] && del=1; shift ;;
    -o | -qO) out=$2; shift ;;
    --data-binary) data=1; shift ;;
    -H) case "$2" in "Authorization: Bearer "*) auth=${2#Authorization: Bearer } ;; esac; shift ;;
    -w | --retry | --retry-delay | --retry-max-time | --max-time | --cacert) shift ;;
    http*) url=$1 ;;
  esac
  shift
done
age=$(cat "$STATE/age")
case "$url" in
  https://kubernetes.default.svc/*)
    [ "$(cat "$STATE/k8s")" = ok ] || exit 22
    cat >"$STATE/secret.json"; exit 0 ;;
esac
if [ -n "$del" ]; then echo "$auth" >>"$STATE/revoked"; printf 204; exit 0; fi
case "$url" in
  https://codeload.test/*) [ "$age" -le 300 ] || exit 22 ;;
  https://api.github.test/repos/*/tarball/*)
    case "$auth" in tok-*) ;; *) exit 22 ;; esac   # a private repo needs the token
    [ "$age" -lt 3600 ] || exit 22 ;;
  *) exit 6 ;;
esac
if [ -n "$out" ]; then cat "$STATE/src.tgz" >"$out"; else cat "$STATE/src.tgz"; fi
"""

SOURCE_STUBS = ('timeout_minutes() { echo 40; }\n'
                'repo_token() { echo "tok-$(printf %s "$1" | tr / -)"; }\n'
                'archive_url() { echo "https://codeload.test/$1/tar.gz/$2"; }\n')


def container_script(c):
    """The script a container runs with sh -c, in its command or its args."""
    parts = [str(p) for p in (c.get('command') or []) + (c.get('args') or [])]
    return parts[parts.index('-c') + 1] if '-c' in parts else ''


def vm_download():
    """run-vm's script up to the end of its download phase (the Check and
    Docker come after), with the phase helpers stubbed. Its EXIT traps stay:
    an EXIT trap is how INV-K2's fix would revoke on every exit."""
    c = props.template('repo-ci-vm.yaml', 'run-vm')['container']
    s = '\n'.join(map(str, c.get('args') or []))
    s = s[:s.index('phase_done download')]
    return s.replace('. /ci-scripts/phases.sh',
                     'phase_set() { :; }; phase_done() { :; }; phase_summary() { :; }')




class FallbackNoneProperties(unittest.TestCase):

    @settings(max_examples=25)
    @given(st.lists(st.tuples(st.one_of(st.just(''), fallbacks, fallbacks), st.booleans()), min_size=1, max_size=30),
           st.integers(2, 25))
    def test_a_check_that_needs_the_host_never_runs_in_the_sandbox_lane_and_is_reported_once(self, answers, cap):
        # #1212 (5899923d): a routed Check marked `# argo-ci fallback: none`
        # (it needs the host, such as its git history) went to the Sandbox
        # Lane on any fallback (#1124), where its download has no history,
        # so it failed or timed out whatever the PR changed. Whatever each
        # offer answers (once the router has read the header: a router pod
        # that died before it did gives no reoffer, the old fallback), it is
        # offered to the host again or reported "Did not run", never run in
        # the Sandbox Lane, and it ends in exactly one report. Which
        # fallbacks the router counts as repeats is drawn here, not read
        # from router.yaml.
        tmpl = local_templates('repo-ci-vm.yaml')
        sandbox = {n for n in tmpl if 'sandbox' in n}
        cluster = {n for n, t in tmpl.items() if vm_lock(t)} | {'vm-check', 'run-vm'}
        seen = []

        def offer():
            # Past the drawn answers the host keeps not running it.
            seen.append(answers[len(seen)] if len(seen) < len(answers) else ('no-claim', False))
            return none_offer(*seen[-1])

        w = self.walk(tmpl, cap, offer, cluster | sandbox)
        self.assertEqual([n for n in w.ran if n in sandbox | cluster], [],
                         f'a fallback: none Check ran off the host after these offers: {seen}')
        self.assertEqual(w.refs.count('github'), 1, (seen, w.refs))

    def walk(self, tmpl, cap, offer, leaves):
        w = Walk(tmpl, {'vm-reoffer-cap': str(cap), 'share': 'r', 'attempt': '1', 'base': ''}, offer, leaves)
        w.run('routed-check', {'name': 'c', 'file': 'c.sh', 'fetch': '', 'image': 'img', 'runon': 'host',
                               'services': '', 'group': 'c', 'shard': '', 'shards': ''})
        return w

    def test_an_ordinary_check_still_falls_back_to_the_sandbox_lane(self):
        # The rule above is only worth something if the walk can reach the
        # Sandbox Lane: an ordinary routed Check (no reoffer) does on a
        # fallback, so a Sandbox Lane moved out of these templates fails here
        # rather than passing the rule above with nothing to find.
        tmpl = local_templates('repo-ci-vm.yaml')
        sandbox = {n for n in tmpl if 'sandbox' in n}
        w = self.walk(tmpl, 3, lambda: none_offer('no-claim', False, reoffer=''), sandbox)
        self.assertTrue(sandbox & set(w.ran), w.ran)



class HostStateProperties(unittest.TestCase):

    @settings(max_examples=40)
    @given(st.data())
    def test_the_router_says_busy_only_while_an_agent_holds_a_claimed_job_and_the_wait_is_ahead(self, data):
        # #1276 (d06fd2c8): a Check with no other place to run (fallback:
        # none, or a vm check) that pull-host-1 did not claim in 3 minutes because
        # every slot was taken was reported "Did not run" after its few
        # offers, as if pull-host-1 were gone. The router now looks at the lane
        # after a no-claim and says busy (an Agent holds a claimed Job), so
        # the Check is offered again. Busy must not be forever: the router
        # says busy only for an unclaimed offer that was given since, on a
        # lane list that worked and holds a claimed Job, and only while
        # since + wait-seconds is ahead; gone for a lane with none.
        block = router_block(self, 'host-state')
        claimed = data.draw(st.sampled_from(['', '', '', 'ci-pull-x']), 'claimed')
        n = data.draw(st.sampled_from([None, 0, 1, 1, 2, 7]), 'claimed jobs')
        since = data.draw(st.one_of(st.integers(T0 - 10_000, T0).map(str), st.just(''), st.sampled_from(['x', '12a'])),
                          'since')
        wait = data.draw(st.one_of(st.integers(0, 3600).map(str), st.sampled_from(['', 'ten'])), 'wait')
        base = int(since) if since.isdigit() else T0
        span = int(wait) if wait.isdigit() else 60
        now = base + data.draw(st.integers(-5, span + 5), 'seconds since')
        want = host_state(claimed, n, since, wait, now)
        for shell in props.shells():
            with tempfile.TemporaryDirectory() as d:
                stub = (f"lane_claimed() {{ printf %s '{'' if n is None else n}'; }}\n"
                        f"date() {{ echo {now}; }}\n: >{d}/host-state\n")
                env = {'PATH': '/usr/bin:/bin', 'SINCE': since, 'WAIT_SECONDS': wait, 'claimed': claimed}
                r = props.sh(stub + block.replace('/tmp/host-state', f'{d}/host-state'), env=env, shell=shell)
                self.assertEqual(r.returncode, 0, (shell, r.stderr))
                got = Path(d, 'host-state').read_text().strip()
            self.assertEqual(got, want, (shell, claimed, n, since, wait, now))



class Tape(list):
    """Walk.refs that also notes how many offers came before each report."""

    def __init__(self, seen):
        super().__init__()
        self.seen, self.at = seen, []

    def append(self, ref):
        super().append(ref)
        if ref == 'github':
            self.at.append(len(self.seen))



class ClockWalk(Walk):
    """A Walk whose pauses move a clock (30 s where the walk can't work the
    pause out), for offers that answer by the time."""

    def __init__(self, *args, clock):
        super().__init__(*args)
        self.clock = clock

    def run(self, name, args, depth=0):
        if name == 'pause':
            s = args.get('seconds') or ''
            self.clock[0] += int(s) if s.isdigit() else 30
        return super().run(name, args, depth)



class BusyHostProperties(unittest.TestCase):

    @settings(max_examples=40)
    @given(st.sampled_from(['routed-vm-check', 'routed-check']), st.integers(2, 4),
           # minutes of busy wait, mostly 10 or more so the cap comes first
           st.one_of(st.integers(10, 30), st.integers(0, 30)).map(lambda m: m * 60),
           st.lists(answers, min_size=1, max_size=30))
    def test_a_busy_host_keeps_the_check_on_offer_until_the_wait_is_used_and_a_gone_one_does_not(
            self, entry, cap, wait, drawn):
        # #1276 (d06fd2c8): a vm check or a fallback: none Check that pull-host-1
        # did not claim because it was full (busy, not gone) was reported
        # "Did not run" after vm-reoffer-cap offers, minutes into a wait it
        # would have got a slot in. Each offer here answers as the router
        # does (host_state, held to router.yaml by the property above) from
        # the since and wait-seconds the workflow hands it, on a clock that
        # moves 3 minutes an unclaimed offer and each pause. Whatever the
        # host does: the Check is reported once, after its last offer; never
        # while the lane held a claimed Job and the wait from the first offer
        # was not used up; and it is offered past the cap only after a busy
        # answer, so a gone host still ends at the cap and a busy one when
        # the wait ends (or the walk would never end).
        tmpl = local_templates('repo-ci-vm.yaml')
        clock, seen = [T0], []

        def offer():
            kind, n = drawn[len(seen)] if len(seen) < len(drawn) else ('no-claim', 1)
            at = clock[0]
            clock[0] += 180 if kind == 'no-claim' else 60
            state = host_state(kind != 'no-claim', n, w.args.get('since', ''),
                               w.args.get('wait-seconds', '0'), clock[0])
            seen.append({'kind': kind, 'n': n, 'at': at, 'end': clock[0], 'state': state})
            if entry == 'routed-check':
                o = none_offer(kind, kind == 'no-result')
            else:
                o = {'fallback': kind, 'reoffer': '', 'rc': '1' if kind else '0', 'why': '', 'phases': '',
                     'phase_check': ''}
            o.update({'offered-at': str(at), 'host-state': state})
            return o

        wf = {'vm-reoffer-cap': str(cap), 'vm-busy-wait-seconds': str(wait), 'share': 'r', 'attempt': '1',
              'base': ''}
        w = ClockWalk(tmpl, wf, offer, {n for n in tmpl if 'sandbox' in n} | {'vm-check', 'run-vm'}, clock=clock)
        w.refs = Tape(seen)
        w.run(entry, {'name': 'c', 'file': 'c.sh', 'fetch': '', 'image': 'img', 'runon': 'host', 'services': '',
                      'group': 'c', 'shard': '', 'shards': ''})
        self.assertEqual(len(w.refs.at), 1, f'{len(w.refs.at)} reports after these offers: {seen}')
        self.assertEqual(w.refs.at[0], len(seen), f'offered again after its report: {seen}')
        first = seen[0]['at']
        for i, o in enumerate(seen, 1):
            if i == len(seen):
                left = first + wait - o['end']
                self.assertFalse(o['kind'] == 'no-claim' and (o['n'] or 0) > 0 and left > 0,
                                 f'reported after offer {i} while the host was busy, {left} s of the wait left: {seen}')
            else:
                self.assertTrue(i < cap or o['state'] == 'busy',
                                f'offered again past the cap ({cap}) after offer {i} said {o["state"]!r}: {seen}')



class ReofferStopProperties(unittest.TestCase):
    """Companions of #1212's fallback: none (its router blocks were born with
    the fix, so these are not ledger proofs): which fallbacks stop the
    re-offers."""

    def codes(self):
        """Every reason code the router's script falls back with."""
        src = props.template(ROUTER, 'route')['script']['source']
        return sorted(set(re.findall(r'\bfallback ([a-z][a-z0-9-]*) ["\']', src)))

    def test_a_stop_names_only_codes_the_router_falls_back_with(self):
        # A misspelt code in the stop list (no_result) is never matched, so
        # a hung run would be offered again and hold its route slot for
        # hours a try, with nothing to say so.
        codes = self.codes()
        self.assertIn('no-claim', codes)
        listed = re.search(r'case "\$1" in ([^)]*)\) echo stop', router_block(self, 'reoffer-stop'))
        self.assertIsNotNone(listed)
        stops = [c.strip() for c in listed.group(1).split('|')]
        self.assertEqual([c for c in stops if c not in codes], [], codes)

    def test_every_code_the_router_falls_back_with_is_in_its_header(self):
        # The header's list is what the route counter's result can be: a
        # code missing there is one no dashboard or alert expects.
        src = props.engine(ROUTER).read_text()
        head = src.split('# `fallback` is empty', 1)[1].split('which are not fallbacks', 1)[0]
        head = re.sub(r'\s*#\s*', ' ', head)
        self.assertEqual([c for c in self.codes() + ['router-died'] if not re.search(rf'\b{c}\b', head)], [])

    @settings(max_examples=40)
    @given(st.data(), st.booleans())
    def test_only_a_header_check_is_ever_stopped_and_never_for_a_no_claim(self, data, header):
        # An ordinary Check (no header: reoffer empty) must keep its Sandbox
        # Lane fallback whatever went wrong, so it never says stop; a
        # fallback: none Check says yes or stop; and a no-claim, the busy
        # host the re-offers wait out (#1276), is never a stop.
        block = router_block(self, 'reoffer-stop')
        code = data.draw(st.one_of(st.sampled_from(self.codes() + ['router-died']),
                                   st.text('abcdefghijklmnopqrstuvwxyz-', min_size=1, max_size=14)), 'code')
        for shell in props.shells():
            with tempfile.TemporaryDirectory() as d:
                Path(d, 'reoffer').write_text('yes\n' if header else '')
                r = props.sh(f'set -- {code}\n' + block.replace('/tmp/reoffer', f'{d}/reoffer'),
                             env={'PATH': '/usr/bin:/bin'}, shell=shell)
                self.assertEqual(r.returncode, 0, (shell, r.stderr))
                got = Path(d, 'reoffer').read_text().strip()
            if not header:
                self.assertEqual(got, '', (shell, code))
            else:
                self.assertIn(got, ('yes', 'stop'), (shell, code))
                if code == 'no-claim':
                    self.assertEqual(got, 'yes', shell)



class UnroutedFallbackNoneProperties(unittest.TestCase):
    """Companion of #1212 (Codex's review): repo-ci's fallback rule. Its block
    was born with the fix, so this is not a ledger proof."""

    @settings(max_examples=60)
    @given(st.sampled_from(['sandbox', 'sandbox', 'vm', 'plain']), st.sampled_from(['', 'pull-host-1', 'pull-host-2']),
           st.sets(st.sampled_from(['pull-host-1', 'pull-host-2', 'pc'])),
           st.sampled_from(['', 'none', ' none ', 'no ne', 'None', 'sometimes', 'none,']))
    def test_a_fallback_none_check_is_routed_to_its_host_or_marked_unrouted_never_left_for_the_sandbox(
            self, lane, runon, lanes, value):
        # repo-ci clears runon for a lane not in run-on-lanes, which sends a
        # Check straight to sandbox-check. A fallback: none Check can't run
        # there (it needs the host), so the clone takes it only as a routed
        # sandbox check, and one whose lane is not routed here is marked
        # unrouted (reported not run under that lane's name), never left
        # with no route and no mark. Any other fallback value is refused.
        src = props.template('repo-ci.yaml', 'clone')['script']['source']
        self.assertIn('# fallback-rule begin', src)
        block = src.split('# fallback-rule begin')[1].split('# fallback-rule end')[0]
        routed = runon if runon in lanes else ''
        fields = 'field() { case "$1" in fallback) printf %s "$FB" ;; run-on) printf %s "$RUNON" ;; esac; }\n'
        for shell in props.shells():
            r = props.sh(fields + block + '\nprintf "unrouted=%s" "$unrouted"', shell=shell,
                         env={'PATH': '/usr/bin:/bin', 'file': 'x.sh', 'lane': lane, 'RUNON': runon, 'FB': value,
                              'runon': routed})
            case = (shell, lane, runon, sorted(lanes), value)
            fb = value.replace(' ', '')
            if fb not in ('', 'none') or (fb == 'none' and (lane != 'sandbox' or not runon)):
                self.assertEqual(r.returncode, 1, case)
                continue
            self.assertEqual(r.returncode, 0, (case, r.stderr))
            unrouted = r.stdout.rsplit('unrouted=', 1)[-1]
            if fb == 'none':
                self.assertEqual((routed, unrouted), (runon, '') if routed else ('', runon), case)
            else:
                self.assertEqual(unrouted, '', case)



class VmBudgetProperties(unittest.TestCase):
    # #301: a run-vm pod that sat Pending waiting for CPU lost that wait from
    # its check's time, since the budget counted from MINTED (source's token
    # mint), while the pod's deadline counts from when it got a node (18 Oct
    # 2026: a grants check got 5 minutes after waiting).
    @given(st.integers(600, 6000), st.integers(0, 3600), st.integers(1, 900))
    def test_time_spent_pending_never_comes_out_of_a_vm_checks_budget(self, deadline, pending, uptime):
        self.assertEqual(check_time(deadline, pending, uptime), deadline - uptime - 120)



class LateSandboxPodProperties(unittest.TestCase):

    @settings(max_examples=30)
    # Ages past the links' 5 minutes are drawn twice as often: the bug's case.
    @given(st.integers(0, 2), st.one_of(st.integers(0, 300), st.integers(301, 3500), st.integers(301, 3500)),
           st.sampled_from([True, True, True, False]), st.sampled_from(['ok', 'ok', 'ok', 'fail']))
    def test_a_sandbox_pods_source_arrives_however_long_it_waited_within_the_tokens_hour(self, fetches, age,
                                                                                         app, k8s):
        # #279 (07d093cd): source minted 5-minute codeload links for a
        # sandbox Check's download; on 17 Oct a pod waited 42 minutes for
        # CPU and its download got 404, so the Check failed whatever the PR
        # changed. Run source (LANE=sandbox) and then the run-sandbox pod's
        # download AGE seconds later, handing the pod what Argo would: its
        # urls output, and the Secret source made where the pod reads one.
        # With the GitHub App and the Secret made, every repo arrives at any
        # age inside the token's hour. Without them source falls back to
        # links, which this world expires at 5 minutes, as GitHub does.
        tmpl = local_templates('repo-ci-vm.yaml')
        pod = tmpl['run-sandbox']['initContainers'][0]
        # The pod's image is Debian (dash); where only busybox ash is here
        # (pull-host-1's check image) it runs there: curl is no applet, so the fake
        # still answers.
        shell = ([s for s in props.shells() if s[0] != 'busybox'] or props.shells())[0]
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for d in ('bin', 'github-app', 'checks', 'out', 'sa'):
                (tmp / d).mkdir()
            for name, text in (('curl', LATE_CURL), ('wget', LATE_CURL), ('apk', '#!/bin/sh\n'),
                               ('sleep', '#!/bin/sh\n')):
                (tmp / 'bin' / name).write_text(text)
                (tmp / 'bin' / name).chmod(0o755)
            if app:
                (tmp / 'github-app' / 'app-id').write_text('1')
                (tmp / 'github-app' / 'private-key').write_text('k')
            for f in ('ca.crt', 'token', 'namespace'):
                (tmp / 'sa' / f).write_text('argo-ci')
            (tmp / 'checks' / 'c.sh').write_text('# argo-ci lane: sandbox\n')
            (tmp / 'age').write_text(str(age))
            (tmp / 'k8s').write_text(k8s)
            tarball(tmp)
            src = tmpl['source']['script']['source'].replace('. /ci-scripts/github.sh', SOURCE_STUBS)
            src = relocate(src, {'/github-app/': f'{tmp}/github-app/', '/ci-checks/': f'{tmp}/checks/',
                                 r'(?<!\w|/)/tmp/': f'{tmp}/out/',
                                 '/var/run/secrets/kubernetes.io/serviceaccount': f'{tmp}/sa'})
            dirs = ['src'] + [f'lib{i}' for i in range(fetches)]
            env = {'PATH': f'{tmp}/bin:/usr/bin:/bin', 'STATE': str(tmp), 'LANE': 'sandbox', 'FILE': 'c.sh',
                   'REPO': 'o/repo', 'TESTED': 'abc', 'FETCH': ' '.join(f'o/{d}@main:{d}' for d in dirs[1:]),
                   'API': 'https://api.github.test', 'POD': 'p', 'RUN': 'r', 'RUN_UID': 'u'}
            r = props.sh(src, env=env, shell=shell)
            self.assertEqual(r.returncode, 0, r.stderr)
            secret = tmp / 'secret.json'
            pod_env = {'PATH': env['PATH'], 'STATE': str(tmp), 'URLS': (tmp / 'out' / 'urls').read_text()}
            if any(e['name'] == 'SOURCE' for e in pod.get('env') or []) and secret.exists():
                pod_env['SOURCE'] = json.loads(secret.read_text())['stringData']['urls']
            p = props.sh(relocate(container_script(pod), {r'(?<!\w|/)/tmp/source': f'{tmp}/source',
                                                          '/ci/': f'{tmp}/ci/'}), env=pod_env, shell=shell)
            arrived = all((tmp / 'ci' / d / 'README').exists() for d in dirs)
            case = f'age {age}s, app {app}, Secret {k8s}, {fetches} fetches: exit {p.returncode}\n{p.stderr[-600:]}'
            if app and k8s == 'ok':
                self.assertTrue(p.returncode == 0 and arrived, f'the source did not arrive: {case}')
                revoked = (tmp / 'revoked').read_text().split() if (tmp / 'revoked').exists() else []
                self.assertEqual(sorted(set(revoked)), sorted([f'tok-o-{d}' for d in dirs[1:]] + ['tok-o-repo']),
                                 f'not every token was revoked: {case}')
            else:
                self.assertEqual(p.returncode == 0 and arrived, age <= 300, f'links: {case}')



class TokenRevokeInvariant(unittest.TestCase):
    """INV-K1: a sandbox Check never starts beside a live source token. The
    download container succeeds (and so lets the Check's container start)
    only if every repo's tarball downloaded and every token's DELETE was
    answered 204 or 401, and every token is asked to be revoked whatever
    the source-token downloads did (no public URLS download: see INV-K2)."""

    @settings(max_examples=25)
    @given(st.lists(st.tuples(st.booleans(), st.sampled_from(['204', '401', '403', '500', '000'])),
                    min_size=1, max_size=4))
    def test_the_download_container_passes_only_with_every_token_revoked(self, repos):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / 'curl').write_text(SOURCE_CURL)
            (tmp / 'curl').chmod(0o755)
            tarball(tmp)
            lines = []
            for i, (ok, code) in enumerate(repos):
                d = 'src' if i == 0 else f'r{i}'
                (tmp / f'dl.{d}').write_text('ok' if ok else 'fail')
                (tmp / f'rv.tok{i}').write_text(code)
                lines.append(f'{d} https://api.github.test/repos/o/{d}/tarball/abc tok{i}')
            script = sandbox_script(tmp)
            r = props.sh(script, env={'PATH': f'{tmp}:/usr/bin:/bin', 'STATE': str(tmp), 'URLS': '',
                                      'SOURCE': '\n'.join(lines) + '\n'})
            deleted = (tmp / 'deleted').read_text().split() if (tmp / 'deleted').exists() else []
            every = all(ok for ok, _ in repos) and all(c in ('204', '401') for _, c in repos)
            self.assertEqual(sorted(set(deleted)), sorted(f'tok{i}' for i in range(len(repos))),
                             f'{repos}: revoked {deleted}\n{r.stderr}')
            self.assertEqual(r.returncode == 0, every, f'{repos}: exit {r.returncode}\n{r.stderr}')



class TokenAlwaysRevoked(unittest.TestCase):
    """INV-K2: every source token a run mints is revoked before its pod
    ends. Refuted 4 Dec 2026, fixed after: in run-vm a failed `apk add`, and
    in both lanes a failed public (URLS) download, exited under set -e
    before the revoke loop, so the repo-scoped tokens lived on (up to
    GitHub's hour) in the run's Secret. Now an EXIT trap revokes them on
    every way out. INV-K1 holds too: the Check never starts.

    The *_still_revokes_* tests take the failing branch (the fake apk, or
    the public download, leaves a mark, and the script exits non-zero) and
    hold every token revoked; the *_revokes_* tests do the same on the
    branches that work."""

    def world(self, tmp, n):
        # wget: run-vm fetches revoke's static curl with it; offline here, so
        # every try fails at once (revoke falls back to the curl on PATH) and
        # sleep between the tries is a no-op.
        for name, body in (('curl', SOURCE_CURL),
                           ('apk', '#!/bin/sh\n: > "$STATE/apk.ran"\n[ "$(cat "$STATE/apk.result")" = ok ]\n'),
                           ('wget', '#!/bin/sh\nexit 1\n'),
                           ('sleep', '#!/bin/sh\nexit 0\n')):
            (tmp / name).write_text(body)
            (tmp / name).chmod(0o755)
        tarball(tmp)
        (tmp / 'dl.pub').write_text('fail')
        lines = []
        for i in range(n):
            d = 'src' if i == 0 else f'r{i}'
            (tmp / f'dl.{d}').write_text('ok')
            (tmp / f'rv.tok{i}').write_text('204')
            lines.append(f'{d} https://api.github.test/repos/o/{d}/tarball/abc tok{i}')
        return '\n'.join(lines) + '\n'

    def revoked(self, tmp):
        return sorted(set((tmp / 'deleted').read_text().split())) if (tmp / 'deleted').exists() else []

    def run_vm(self, n, apk_ok):
        """Tokens revoked, run-vm's exit code, stderr, and whether apk ran."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            source = self.world(tmp, n)
            (tmp / 'apk.result').write_text('ok' if apk_ok else 'fail')
            script = relocate(vm_download(), {r'(?<!\w|/)/tmp/': f'{tmp}/t/', '/ci/': f'{tmp}/ci/'})
            (tmp / 't').mkdir()
            # run-vm's image is Alpine (busybox ash, which has pipefail; dash hasn't).
            ash = ['busybox', 'ash'] if ['busybox', 'ash'] in props.shells() else ['bash']
            r = props.sh(script, shell=ash, env={'PATH': f'{tmp}:/usr/bin:/bin', 'STATE': str(tmp), 'URLS': '',
                                                 'SOURCE': source, 'MINTED': '0', 'RUN_CREATED': '0',
                                                 'CI_REGISTRY': ''})
            return self.revoked(tmp), r.returncode, r.stderr, (tmp / 'apk.ran').exists()

    def run_sandbox(self, n, public):
        """Tokens revoked, run-sandbox's download exit code, stderr, and the
        downloads tried."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            source = self.world(tmp, n)
            urls = 'pub https://api.github.test/repos/o/pub/tarball/abc\n' if public else ''
            r = props.sh(sandbox_script(tmp), env={'PATH': f'{tmp}:/usr/bin:/bin', 'STATE': str(tmp),
                                                   'URLS': urls, 'SOURCE': source})
            return (self.revoked(tmp), r.returncode, r.stderr,
                    (tmp / 'fetched').read_text().split() if (tmp / 'fetched').exists() else [])

    @settings(max_examples=5)
    @given(st.integers(1, 3))
    def test_run_vm_revokes_every_token_when_apk_works(self, n):
        revoked, code, err, _ = self.run_vm(n, True)
        self.assertEqual(revoked, [f'tok{i}' for i in range(n)], f'exit {code}\n{err}')
        self.assertEqual(code, 0, err)

    @settings(max_examples=5, report_multiple_bugs=False)
    @given(st.integers(1, 3))
    def test_run_vm_still_revokes_every_token_when_apk_fails(self, n):
        revoked, code, err, apk_ran = self.run_vm(n, False)
        self.assertTrue(apk_ran, f'the script never reached apk add: exit {code}\n{err}')
        self.assertNotEqual(code, 0, err)
        self.assertEqual(revoked, [f'tok{i}' for i in range(n)], f'exit {code}\n{err}')

    @settings(max_examples=5)
    @given(st.integers(1, 3))
    def test_run_sandbox_revokes_every_token_with_no_public_download(self, n):
        revoked, code, err, _ = self.run_sandbox(n, False)
        self.assertEqual(revoked, [f'tok{i}' for i in range(n)], f'exit {code}\n{err}')
        self.assertEqual(code, 0, err)

    @settings(max_examples=5, report_multiple_bugs=False)
    @given(st.integers(1, 3))
    def test_run_sandbox_still_revokes_every_token_when_a_public_download_fails(self, n):
        revoked, code, err, fetched = self.run_sandbox(n, True)
        self.assertEqual(fetched, ['pub'], f'the public download was not the step that failed: exit {code}\n{err}')
        self.assertNotEqual(code, 0, err)
        self.assertEqual(revoked, [f'tok{i}' for i in range(n)], f'exit {code}\n{err}')


# --- a commit's vm Checks with the VM Lane off ---------------------------------

def _record_events():
    import importlib.util
    spec = importlib.util.spec_from_file_location('record_events_harness_vm', props.HERE.parent / 'test_ci_record_events.py')
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)

    class Scripts(dict):
        # Older Engines had no record.sh or dep-reason.sh; their steps never sourced them.
        def __missing__(self, key):
            return ''

    m.SCRIPTS = Scripts(props.docs(props.engine('scripts.yaml'))[0]['data'])
    clone = props.template('repo-ci.yaml', 'clone')
    # Older clone steps installed their tools with apk; there is none here.
    m.CLONE = dict(clone, script=dict(clone['script'], source='apk() { :; }\n' + clone['script']['source']))
    return m


_check_names = st.text('abcdefghijklmnopqrstuvwxyz', min_size=2, max_size=8).filter(
    lambda n: n not in ('docs', 'all', 'fast', 'setup'))
# A Check's paths: none (always needed), ones the pull request changes, ones it doesn't.
_check_paths = st.sampled_from(['', 'docs/**', '**.go'])


class VmLaneOffProperties(unittest.TestCase):
    """With the VM Lane off, a vm Check a commit needs fails on its own."""

    @settings(max_examples=15)
    @given(st.dictionaries(_check_names, st.tuples(st.sampled_from(['plain', 'vm']), _check_paths),
                           min_size=1, max_size=4),
           st.sampled_from(['', 'off', 'on']))
    def test_each_vm_check_a_commit_needs_gets_its_own_failure_while_the_lane_is_off(self, checks, vm_lane):
        # 215 (c94e6c1a): with the VM Lane off the setup step skipped every
        # vm Check and posted one argo-ci/vm-lane Status for them all, which
        # argo-ci/all left out: a commit whose only failing Check needed a
        # VM could sum to green without it ever running. Now each vm Check
        # the commit needs (its paths checked first) gets its own failed
        # "VM lane not available" Status and does not start, so argo-ci/all
        # can't pass without it; a vm Check whose paths the commit doesn't
        # touch gets nothing. With the lane on, every needed vm Check starts
        # and none is told the lane is not there.
        h = _record_events()
        # plain and vm: the Lanes every Engine since the VM Lane has had.
        files = {f'octo-org.octo-repo.{n}.sh': h.check_file(lane=lane, paths=paths) for n, (lane, paths) in checks.items()}
        files['octo-org.octo-repo.docs.sh'] = h.check_file(paths='docs/**')
        rx = h.Receiver()
        try:
            r, status, ran = h.run_clone(rx.url, files, {'docs/guide.md': 'changed'},
                                         {'README.md': 'x', 'pyproject.toml': '[project]'}, vm_lane=vm_lane)
        finally:
            rx.close()
        self.assertEqual(r.returncode, 0, (r.stderr + r.stdout)[-2000:])
        on = vm_lane == 'on'
        started = {c['name'] for c in ran}
        said = [l.split('|', 2) for l in status]
        for n, (lane, paths) in checks.items():
            mine = [(state, text) for state, ctx, text in said if ctx == f'argo-ci/{n}']
            needed = paths != '**.go'
            if lane == 'vm' and needed and not on:
                self.assertEqual(mine, [('failure', 'VM lane not available')],
                                 f'{n}: a needed vm Check with the lane off\nstatuses {status}\n{r.stdout[-1500:]}')
                self.assertNotIn(n, started, f'{n} started though the VM Lane is off')
            else:
                self.assertNotIn(('failure', 'VM lane not available'), mine, f'{n} ({lane}, {paths!r}, lane {vm_lane!r})')
            if lane == 'vm' and needed and on:
                self.assertIn(n, started, f'{n}: a needed vm Check with the lane on did not start\n{r.stdout[-1500:]}')
            if not needed:
                self.assertNotIn(n, started, f'{n} started though the commit does not touch its paths')


if __name__ == '__main__':
    unittest.main()
