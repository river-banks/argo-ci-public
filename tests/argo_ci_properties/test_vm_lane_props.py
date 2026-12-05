"""Properties of the VM Lane: where a vm check may run, the locks a run's vm
checks take, and what a failed vm check leaves behind (its GitHub status
line and its last lines in the run).

Each property names the bug it would have caught (tests/bugs.tsv); the ledger runs
it on the code from just before that bug's fix and expects it to fail."""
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
    OFFERS, and each local template a step calls is entered. A templateRef
    (the router's route, ci-report's github) and a template that takes the
    cluster's VM are leaves."""

    def __init__(self, tmpl, wf, offers, cluster):
        self.tmpl, self.wf, self.offers, self.cluster = tmpl, wf, offers, cluster
        self.ran, self.refs = [], []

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
                if 'templateRef' in step:
                    self.refs.append(step['templateRef']['template'])
                    if step['templateRef']['template'] == 'route':
                        steps[step['name']] = self.offers()
                    continue
                a = {}
                for p in (step.get('arguments') or {}).get('parameters', []):
                    v = str(p.get('value', ''))
                    if v.strip().startswith('{{='):
                        v = self.expr(v, inputs)
                    else:
                        v = PLACEHOLDER.sub(lambda m: self.lookup(m.group(1), inputs, steps), v)
                    a[p['name']] = v
                self.run(step['template'], a, depth + 1)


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


if __name__ == '__main__':
    unittest.main()
