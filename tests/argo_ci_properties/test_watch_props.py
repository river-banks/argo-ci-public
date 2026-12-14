"""Properties of ci-watch (engine/watch/ci-watch.sh) over many reads: what it
publishes for the short-lived components (the poller and the janitor) while
their CronWorkflows' runs come and go, and for the router and status
reporting, steps inside CI runs that come and go too.

Each read runs the real script: everything above its main loop, with kube
stood in for by a stub that serves the finished runs Argo still keeps at that
moment, and date by the read's clock. Its memory files (LAST_OK for the
crons, SVC_STATE and DONE_STATE for the CI runs) live between reads as they
do in the pod.

Each property names the bug it would have caught (bugs.tsv); prove.py runs
it on the code from just before that bug's fix and expects it to fail."""
import json
import os
import re
import shutil
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from hypothesis import example, given, settings, strategies as st

import props

T0 = 1792141200  # 2026-10-16T09:00:00Z
CRONS = {'github-poller': 'poller', 'ci-janitor': 'janitor'}
REASONS = ['ok', 'timeout', 'dns', 'tls', 'unauthorized_401', 'forbidden_403', 'not_found_404',
           'admission_denied', 'server_5xx', 'other']
SERIES = re.compile(r'^(argo_ci_[a-z_]+)(?:\{([^}]*)\})? (\S+)$')


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def cron_run(run):
    """The Workflow of one finished cron run, as the API lists it: its pod
    step's deps output when it wrote one."""
    nodes = {}
    if run['deps'] is not None:
        nodes[run['name'] + '-1'] = {'type': 'Pod', 'name': run['name'] + '-1', 'displayName': 'find',
                                     'phase': run['phase'], 'finishedAt': stamp(run['end']),
                                     'outputs': {'parameters': [{'name': 'deps', 'value': json.dumps(run['deps'])}]}}
    return {'metadata': {'name': run['name'],
                         'labels': {'workflows.argoproj.io/cron-workflow': run['cron'],
                                    'workflows.argoproj.io/completed': 'true'}},
            'status': {'phase': run['phase'], 'startedAt': stamp(run['end'] - 20),
                       'finishedAt': stamp(run['end']), 'nodes': nodes}}


class Watch:
    """ci-watch's reads, one temp folder kept between them."""

    # The CI runs (Workflows of RUN_TEMPLATES) are served by the label
    # selector ci-watch reads them with: the unfinished ones, the finished vm
    # runs, the finished runs of any of RUN_TEMPLATES; one by name; and PAGE
    # at a time with a continue token, as the API pages a list.
    STUB = r'''
page() {
  _n=$(printf '%s' "$2" | sed -n 's/.*fieldSelector=metadata.name%3D\([^& ]*\).*/\1/p')
  _l=$(printf '%s' "$2" | sed -n 's/.*[?&]limit=\([0-9]*\).*/\1/p')
  _c=$(printf '%s' "$2" | sed -n 's/.*[?&]continue=\([0-9]*\).*/\1/p')
  jq -c --arg n "$_n" --argjson l "${_l:-100000}" --argjson c "${_c:-0}" '
    (.items | if $n != "" then map(select(.metadata.name == $n)) else . end) as $i
    | {items: $i[$c:$c + $l],
       metadata: {continue: (if ($i | length) > $c + $l then ($c + $l | tostring) else "" end)}}' "$1"
}
kube() {
  case "$*" in
    *cron-workflow*) cat "$FAKE/cron" ;;
    *workflows\?labelSelector=workflows.argoproj.io/completed%21%3Dtrue*) page "$FAKE/open" "$*" ;;
    *workflows\?labelSelector=workflows.argoproj.io/completed%3Dtrue,argo-ci%2Fparent*) page "$FAKE/done-vm" "$*" ;;
    *workflows\?labelSelector=workflows.argoproj.io/completed%3Dtrue,workflows.argoproj.io/workflow-template*) page "$FAKE/done-ci" "$*" ;;
    *) printf '{"items":[]}' ;;
  esac
}
date() { if [ "${1:-}" = +%s ]; then cat "$FAKE/now"; else command date "$@"; fi; }
scrape
'''

    def __init__(self):
        self.dir = Path(tempfile.mkdtemp(prefix='watch-props-'))
        (self.dir / 'dep-reason.sh').write_text(props.engine('watch/dep-reason.sh').read_text())
        text = props.engine('watch/ci-watch.sh').read_text()
        # Everything above the main loop: settings and functions.
        self.text = text[:re.search(r'^mkdir -p "\$WWW"', text, re.M).start()]

    def close(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def read(self, now, runs, wfs=()):
        """One read at NOW with RUNS (cron_run's input) still kept by Argo,
        and WFS, the CI run Workflows (ci_run's output) there at NOW.
        Returns [(metric, {label: value}, value)]."""
        (self.dir / 'now').write_text(str(now))
        (self.dir / 'cron').write_text(json.dumps({'items': [cron_run(r) for r in runs]}))
        done = [w for w in wfs if w['metadata']['labels']['workflows.argoproj.io/completed'] == 'true']
        for name, items in (('open', [w for w in wfs if w not in done]),
                            ('done-vm', [w for w in done if 'argo-ci/parent' in w['metadata']['labels']]),
                            ('done-ci', done)):
            (self.dir / name).write_text(json.dumps({'items': items}))
        d = str(self.dir)
        env = {'PATH': os.environ['PATH'], 'HOME': d, 'FAKE': d, 'NAMESPACE': 'argo-ci',
               'RUN_TEMPLATES': 'repo-ci repo-ci-vm', 'LIMITS': '', 'API': 'https://api',
               'CRON_COMPONENTS': ' '.join(f'{c}={n}' for c, n in CRONS.items()),
               'DEP_LIB': f'{d}/dep-reason.sh', 'DEP_FILE': f'{d}/dep-file', 'DEP_NOTES': f'{d}/notes',
               'LAST_OK': f'{d}/last-ok.json', 'STATE': f'{d}/idle.json', 'SVC_STATE': f'{d}/svc.json',
               'DONE_STATE': f'{d}/done.json', 'FAIL_LINES': f'{d}/fail-lines.json', 'LAPS': f'{d}/laps',
               'WWW': f'{d}/www', 'SA': d, 'PAGE': '2'}
        text = self.text.replace('/watch/dep-reason.sh', f'{d}/dep-reason.sh')
        r = props.sh(text + self.STUB, env=env, timeout=120)
        if r.returncode != 0:
            # An error, not a failed property: a read that broke proves nothing.
            raise RuntimeError(f'ci-watch read exited {r.returncode}:\n{r.stderr[-3000:]}')
        out = []
        for line in r.stdout.splitlines():
            m = SERIES.match(line)
            if m:
                out.append((m[1], dict(re.findall(r'(\w+)="((?:[^"\\]|\\.)*)"', m[2] or '')), m[3]))
        return out


@st.composite
def cron_history(draw):
    """Finished runs of the two CronWorkflows, a minute or so apart, each
    kept by Argo for its own while (a succeeded run about ten minutes, a
    failed one longer, either sometimes gone before any read), and the
    times of the reads. At least one run succeeds, so there is a success to
    keep."""
    runs = []
    for cron in CRONS:
        t = T0
        for i in range(draw(st.integers(1, 6))):
            t += draw(st.integers(30, 300))
            phase = draw(st.sampled_from(['Succeeded', 'Failed', 'Failed', 'Error']))
            deps = draw(st.one_of(st.none(), st.dictionaries(
                st.sampled_from(['github-api', 'github-token-mint', 'kubernetes-api']),
                st.sampled_from(REASONS), min_size=1, max_size=3)))
            # Argo keeps a succeeded run about ten minutes; a run removed by
            # hand, or kept by a history limit, can go sooner or stay longer.
            keep = draw(st.one_of(st.integers(0, 900), st.integers(0, 3600)) if phase == 'Succeeded'
                        else st.integers(0, 3600))
            runs.append({'cron': cron, 'name': f'{cron}-{t}', 'phase': phase, 'end': t, 'keep': keep, 'deps': deps})
    if not any(r['phase'] == 'Succeeded' for r in runs):
        runs[draw(st.integers(0, len(runs) - 1))]['phase'] = 'Succeeded'
    last = max(r['end'] for r in runs)
    reads = sorted(draw(st.lists(st.integers(T0, last + 1200), min_size=2, max_size=5, unique=True)))
    return runs, reads


def kept(runs, now):
    return [r for r in runs if r['end'] <= now < r['end'] + r['keep']]


class LastSuccessProperties(unittest.TestCase):
    """argo_ci_cron_last_success_timestamp_seconds: when the component last
    worked, which is what says a poller failing every run is stale."""

    @settings(max_examples=12)
    # An older success outlives a newer one: the newer one, once read, stays.
    @example(([{'cron': 'github-poller', 'name': 'github-poller-1', 'phase': 'Succeeded', 'end': T0 + 60,
                'keep': 3600, 'deps': None},
               {'cron': 'github-poller', 'name': 'github-poller-2', 'phase': 'Succeeded', 'end': T0 + 120,
                'keep': 60, 'deps': None}], [T0 + 150, T0 + 300]))
    @given(cron_history())
    def test_the_last_success_is_the_newest_success_ever_read_whatever_failed_since_or_argo_deleted(self, history):
        # #751 (612efeec): nothing said when the poller or the janitor last
        # worked: a poller failing every run left no signal but silence,
        # and Argo deletes a succeeded run after ten minutes. Now ci-watch
        # publishes, for each component's CronWorkflow, the end of the
        # newest succeeded run it has ever read: a later failed run never
        # hides it (the fix's second commit), Argo deleting the run never
        # loses it, and it never goes back in time.
        runs, reads = history
        w = Watch()
        try:
            seen = {}
            for now in reads:
                visible = kept(runs, now)
                for r in visible:
                    if r['phase'] == 'Succeeded':
                        seen[r['cron']] = max(seen.get(r['cron'], 0), r['end'])
                got = w.read(now, visible)
                published = {labels['cron']: int(v) for name, labels, v in got
                             if name == 'argo_ci_cron_last_success_timestamp_seconds'}
                self.assertEqual(published, seen, f'read at +{now - T0}s; kept: '
                                 f'{[(r["name"], r["phase"]) for r in visible]}')
        finally:
            w.close()


class ComponentDependencyProperties(unittest.TestCase):
    """argo_ci_dependency_up for the poller and the janitor: what each
    dependency answered in the component's latest finished run."""

    @settings(max_examples=12)
    @given(cron_history())
    def test_each_components_dependencies_are_the_newest_kept_runs_one_series_each(self, history):
        # #751 (612efeec): a poller or janitor run whose GitHub or
        # Kubernetes calls failed left nothing that said which dependency
        # failed, so a stalled CI read the same as a quiet one. Now each
        # dependency the newest finished run of the component noted is one
        # series: 1 with reason ok, else 0 with the reason; a run that
        # noted nothing (or a cron with no run kept) gives none, and an
        # older run's answers never linger.
        runs, reads = history
        w = Watch()
        try:
            for now in reads:
                visible = kept(runs, now)
                want = set()
                for cron, comp in CRONS.items():
                    mine = [r for r in visible if r['cron'] == cron]
                    if mine:
                        newest = max(mine, key=lambda r: r['end'])
                        for dep, reason in (newest['deps'] or {}).items():
                            want.add((comp, dep, reason, '1' if reason == 'ok' else '0'))
                got = w.read(now, visible)
                have = {(labels['component'], labels['dependency'], labels['reason'], v)
                        for name, labels, v in got if name == 'argo_ci_dependency_up'
                        and labels.get('component') in CRONS.values()}
                self.assertEqual(have, want, f'read at +{now - T0}s; kept: '
                                 f'{[(r["name"], r["phase"], r["deps"]) for r in visible]}')
        finally:
            w.close()


# The steps of a CI run whose pods ci-watch reads for the router and status
# reporting (#768), and ones it must not: a report step of ci-report (action
# report, not the exit handler's finish) and names that only look alike.
STEPS = {
    'route': ('route', None), 'route(1)': ('route(1)', None),
    'finish': ('finish', 'finish'), 'finish(2)': ('finish(2)', 'finish'),
    'report': ('finish', 'report'), 'reroute': ('reroute', None), 'finish-up': ('finish-up', 'finish'),
    'checks': ('checks(0)', None),
}


def component(pod):
    """Which service a pod speaks for, as #768 defines it: the router's route
    step, status reporting's exit-handler finish step, or neither."""
    if re.fullmatch(r'route(\(\d+\))?', pod['display']):
        return 'router'
    if re.fullmatch(r'finish(\(\d+\))?', pod['display']) and pod['action'] == 'finish':
        return 'status-reporting'
    return None


def ci_run(run, now):
    """The Workflow of one CI run as the API lists it at NOW: unfinished
    until its end, with only the pods that have finished by then holding a
    phase, an end and their outputs."""
    nodes = {}
    for k, p in enumerate(run['pods']):
        n = {'type': 'Pod', 'name': f"{run['name']}-{k}", 'displayName': p['display'],
             'startedAt': stamp(run['start'])}
        if p['action']:
            n['inputs'] = {'parameters': [{'name': 'action', 'value': p['action']}]}
        if p['end'] <= now:
            n.update(phase=p['phase'], finishedAt=stamp(p['end']))
            if p['deps'] is not None:
                n['outputs'] = {'parameters': [{'name': 'deps', 'value': json.dumps(p['deps'])}]}
        else:
            n['phase'] = 'Running'
        nodes[n['name']] = n
    done = now >= run['end']
    labels = {'workflows.argoproj.io/completed': 'true' if done else 'false',
              'workflows.argoproj.io/phase': 'Succeeded' if done else 'Running'}
    if run['vm']:
        labels['argo-ci/parent'] = 'repo-ci-parent'
    status = {'phase': labels['workflows.argoproj.io/phase'], 'startedAt': stamp(run['start']), 'nodes': nodes}
    if done:
        status['finishedAt'] = stamp(run['end'])
    return {'metadata': {'name': run['name'], 'uid': 'uid-' + run['name'], 'labels': labels,
                         'creationTimestamp': stamp(run['start'])},
            'spec': {'workflowTemplateRef': {'name': 'repo-ci-vm' if run['vm'] else 'repo-ci'},
                     'arguments': {'parameters': [{'name': 'repo', 'value': 'o/r'}]}},
            'status': status}


def there(runs, now):
    """The CI runs the API has at NOW: started, and not yet deleted by Argo."""
    return [r for r in runs if r['start'] <= now < r['end'] + r['keep']]


@st.composite
def service_history(draw):
    """CI runs a minute or so apart, vm runs and plain ones, each with a few
    pods among STEPS: each pod ends at its own second, Succeeded or not,
    with a deps output (sometimes {}, what the step writes when it made no
    call) or none (the pod went before Argo read its outputs). A pod that
    died before writing gets Argo's default instead: DiedPodProperties. A run
    is unfinished until its last pod ends,
    then kept by Argo for its own while. And the times of the reads."""
    runs, ends = [], set()
    t = T0
    for i in range(draw(st.integers(1, 6))):
        t += draw(st.integers(30, 300))
        vm = draw(st.booleans())
        pods = []
        for _ in range(draw(st.integers(1, 4))):
            # Keys of STEPS; plain finish twice, the step most runs end with.
            kind = draw(st.sampled_from(['route', 'route(1)', 'finish', 'finish', 'finish(2)', 'report',
                                         'reroute', 'finish-up', 'checks'] if vm else
                                        ['finish', 'finish', 'finish(2)', 'report', 'finish-up', 'checks']))
            end = t + draw(st.integers(1, 600))
            while end in ends:
                end += 1
            ends.add(end)
            deps = draw(st.one_of(st.none(), st.just({}), st.dictionaries(
                st.sampled_from(['kubernetes-api', 'github-api', 'github-token-mint']),
                st.sampled_from(REASONS), min_size=1, max_size=3)))
            display, action = STEPS[kind]
            pods.append({'display': display, 'action': action, 'end': end, 'deps': deps,
                         'phase': draw(st.sampled_from(['Succeeded', 'Succeeded', 'Failed', 'Error']))})
        end = max(p['end'] for p in pods) + draw(st.integers(1, 60))
        # Mostly gone within Argo's ten minutes or so, sometimes kept an hour.
        keep = draw(st.one_of(st.integers(0, 900), st.integers(0, 3600)))
        runs.append({'name': f'ci-{i}-{t}', 'vm': vm, 'start': t, 'end': end, 'keep': keep, 'pods': pods})
    last = max(r['end'] for r in runs)
    reads = sorted(draw(st.lists(st.integers(T0, last + 1200), min_size=2, max_size=5, unique=True)))
    return runs, reads


def ever_read(runs, reads):
    """For each read: every pod (component, pod) that had ended in a run the
    API held at that read or any read before it."""
    seen, out = {}, []
    for now in reads:
        for r in there(runs, now):
            for k, p in enumerate(r['pods']):
                if p['end'] <= now and component(p):
                    seen[(r['name'], k)] = (component(p), p)
        out.append((now, list(seen.values())))
    return out


def svc_read(w, runs, now):
    return w.read(now, [], [ci_run(r, now) for r in there(runs, now)])


SVC_HELD = ([{'name': 'ci-0', 'vm': True, 'start': T0, 'end': T0 + 100, 'keep': 60, 'pods': [
                {'display': 'route', 'action': None, 'end': T0 + 10, 'phase': 'Succeeded',
                 'deps': {'kubernetes-api': 'forbidden_403'}},
                {'display': 'finish', 'action': 'finish', 'end': T0 + 90, 'phase': 'Succeeded',
                 'deps': {'github-api': 'ok'}}]},
             {'name': 'ci-1', 'vm': True, 'start': T0 + 300, 'end': T0 + 400, 'keep': 3600, 'pods': [
                {'display': 'route(1)', 'action': None, 'end': T0 + 310, 'phase': 'Failed', 'deps': None},
                {'display': 'reroute', 'action': None, 'end': T0 + 320, 'phase': 'Succeeded',
                 'deps': {'kubernetes-api': 'ok'}},
                {'display': 'finish', 'action': 'report', 'end': T0 + 350, 'phase': 'Succeeded',
                 'deps': {'github-api': 'server_5xx'}},
                {'display': 'finish', 'action': 'finish', 'end': T0 + 390, 'phase': 'Failed',
                 'deps': {'github-api': 'unauthorized_401'}},
                {'display': 'finish-up', 'action': 'finish', 'end': T0 + 395, 'phase': 'Succeeded',
                 'deps': {'github-api': 'ok'}}]}],
            [T0 + 120, T0 + 320, T0 + 420])


class ServiceProperties(unittest.TestCase):
    """What ci-watch publishes for the router and status reporting, which are
    steps inside CI runs, not CronWorkflows: their pods come and go with the
    runs, and ci-watch keeps what they said in SVC_STATE."""

    @settings(max_examples=12, report_multiple_bugs=False)
    # The router's 403 and status reporting's success outlive the run Argo
    # deleted; a later route pod with no deps adds nothing, a report step's
    # answer is not status reporting's, and its failed finish is; steps named
    # only like route or finish (reroute, finish-up) are neither.
    @example(SVC_HELD)
    @given(service_history())
    def test_each_services_dependencies_are_its_newest_answer_ever_read_one_series_each(self, history):
        # #768 (ce5296e5): when the router could not reach the Kubernetes
        # API, or status reporting could not reach GitHub or the token mint,
        # nothing said which. Now each dependency in the deps output of the
        # newest route pod (for the router) or exit-handler finish pod (for
        # status reporting) ci-watch has ever read is one series: 1 with
        # reason ok, else 0 with the reason. Argo deleting the run never
        # loses it; a pod with no deps output adds nothing; a report step,
        # or a step named only like one, is neither service.
        runs, reads = history
        w = Watch()
        try:
            for now, seen in ever_read(runs, reads):
                want = set()
                for comp in ('router', 'status-reporting'):
                    said = [p for c, p in seen if c == comp and p['deps'] is not None]
                    if said:
                        for dep, reason in max(said, key=lambda p: p['end'])['deps'].items():
                            want.add((comp, dep, reason, '1' if reason == 'ok' else '0'))
                got = svc_read(w, runs, now)
                have = {(labels['component'], labels['dependency'], labels['reason'], v)
                        for name, labels, v in got if name == 'argo_ci_dependency_up'
                        and labels.get('component') in ('router', 'status-reporting')}
                self.assertEqual(have, want, f'read at +{now - T0}s; runs there: '
                                 f'{[r["name"] for r in there(runs, now)]}')
        finally:
            w.close()

    @settings(max_examples=12, report_multiple_bugs=False)
    @example(SVC_HELD)
    @given(service_history())
    def test_the_last_status_post_is_the_newest_succeeded_finish_ever_read_and_never_goes_back(self, history):
        # #768 (ce5296e5): nothing said when status reporting last posted
        # the Statuses, so a Run exit handler failing every time read the
        # same as a quiet night. Now argo_ci_status_post_last_success is the
        # end of the newest exit-handler finish pod that succeeded, of all
        # ci-watch has read: a later failure, a report step or Argo deleting
        # the run never moves it, and there is none until one succeeded.
        runs, reads = history
        w = Watch()
        try:
            for now, seen in ever_read(runs, reads):
                ok = [p['end'] for c, p in seen if c == 'status-reporting' and p['phase'] == 'Succeeded']
                got = svc_read(w, runs, now)
                have = [int(v) for name, labels, v in got
                        if name == 'argo_ci_status_post_last_success_timestamp_seconds']
                self.assertEqual(have, [max(ok)] if ok else [], f'read at +{now - T0}s; runs there: '
                                 f'{[r["name"] for r in there(runs, now)]}')
        finally:
            w.close()


def deps_default(name, template_name):
    """The value Argo gives a step's deps output when the pod never wrote
    /tmp/deps (its valueFrom default), or None when it has none."""
    t = props.template(name, template_name)
    for p in (t.get('outputs') or {}).get('parameters') or []:
        if p.get('name') == 'deps':
            return (p.get('valueFrom') or {}).get('default')
    return None


class DiedPodProperties(unittest.TestCase):
    """INV-W1: a step that died before writing its deps adds nothing
    (ci-watch.sh: "A step that never ran, or died before it wrote them,
    adds nothing"). Argo gives such a pod its output's default. That default
    was "{}" (refuted 5 Dec 2026, F8): ci-watch read it as a newest answer
    naming no dependency, and the kept answer went. The default is now not
    JSON, so ci-watch skips it and the kept answer stays."""

    def world(self, comp):
        if comp == 'router':
            step = {'display': 'route', 'action': None}
            dead = deps_default('components/pull-lane/router.yaml', 'route')
            said = {'kubernetes-api': 'ok'}
        else:
            step = {'display': 'finish', 'action': 'finish'}
            dead = deps_default('ci-report.yaml', 'github')
            said = {'github-api': 'ok', 'github-token-mint': 'ok'}
        runs = [{'name': 'ci-0', 'vm': True, 'start': T0, 'end': T0 + 60, 'keep': 3600, 'pods': [
                    dict(step, end=T0 + 30, phase='Succeeded', deps=said)]},
                {'name': 'ci-1', 'vm': True, 'start': T0 + 300, 'end': T0 + 360, 'keep': 3600, 'pods': [
                    dict(step, end=T0 + 330, phase='Failed', deps=None)]}]
        return runs, dead, said

    def series(self, comp):
        runs, dead, said = self.world(comp)
        if dead is None:
            self.skipTest('no deps default here')
        w = Watch()
        try:
            out = []
            for now in (T0 + 100, T0 + 400):
                wfs = [ci_run(r, now) for r in there(runs, now)]
                # The pod that died first: Argo filled its deps with the
                # output's default.
                for wf in wfs:
                    for n in wf['status']['nodes'].values():
                        if n.get('finishedAt') and n['phase'] == 'Failed':
                            n['outputs'] = {'parameters': [{'name': 'deps', 'value': dead}]}
                out.append({(labels['dependency'], labels['reason']) for name, labels, v in w.read(now, [], wfs)
                            if name == 'argo_ci_dependency_up' and labels.get('component') == comp})
            return out, {(d, r) for d, r in said.items()}
        finally:
            w.close()

    def test_a_route_pod_that_died_before_writing_deps_leaves_the_routers_series(self):
        (before, after), said = self.series('router')
        self.assertEqual(before, said)
        self.assertEqual(after, said)

    def test_an_exit_handler_that_died_before_writing_deps_leaves_status_reportings_series(self):
        (before, after), said = self.series('status-reporting')
        self.assertEqual(before, said)
        self.assertEqual(after, said)


if __name__ == '__main__':
    unittest.main()
