"""CPU of github-poller's find step, ci-rerun and ci-verbs, in the harness.

Not a test: it prints the user+sys seconds (this process's children, so the
script and every jq, curl and awk it forks) of each pass, on a fixture of 9
Watched Repos with 55 open PRs, idle (nothing new since the last pass) and
with one change. The fakes are test_poller's; nothing touches a cluster or
GitHub. #34 asked for the figures before and after its change:

    python3 -B tests/argo_ci_poller/cpu.py                    # this tree
    python3 -B tests/argo_ci_poller/cpu.py --engine OTHER/engine   # another tree's scripts
    python3 -B tests/argo_ci_poller/cpu.py --direct-route     # the find step with the direct route on

With --direct-route the Overlay's direct-route-login is set, every fourth
head whose run was deleted and every other repo's previous default-branch
commit have only the pull host's passed result, and only the find step is
measured: idle, and one new push the pull host claims and passes.

Each figure is the median of --rounds passes (default 3).
"""
import argparse
import resource
import statistics
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import fakes  # noqa: E402
import test_poller as tp  # noqa: E402

BOT = fakes.APP_SLUG + '[bot]'
EXTRA = ['owner/tools', 'owner/site']
# Open PRs per Watched Repo: 55 in all.
PRS = [12, 9, 8, 7, 6, 5, 4, 2, 2]


def cpu(fn):
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    out = fn()
    after = resource.getrusage(resource.RUSAGE_CHILDREN)
    return out, (after.ru_utime - before.ru_utime) + (after.ru_stime - before.ru_stime)


def pullhost(name, x):
    """The pull host's claim and passed result on X, and nothing of CI's."""
    tp.gh.repos[name].statuses[x] = []
    tp.gh.status(name, x, 'argo-ci/all', 'pending', 'pull-host-1: claimed 10:00:00Z', tp.PULLHOST1_LOGIN)
    tp.gh.status(name, x, 'argo-ci/all', 'success', 'pull-host-1: all checks passed', tp.PULLHOST1_LOGIN)


def fixture(direct=False):
    tp.world('app', checks=[r.replace('/', '.') + '.lint.sh' for r in EXTRA])
    for name in EXTRA:
        tp.gh.add_repo(fakes.Repo(name, tp.sha(name, 'pr'), tp.sha(name, 'main')))
        tp.gh.installations[12]['repos'].append(name)
    tp.kube.configmaps['argo-ci', 'ci-poller-cache'] = {}
    tp.kube.configmaps['argo-ci', 'ci-flaky'] = {}
    tp.recording()
    repos = tp.SEVEN + EXTRA
    for name, n in zip(repos, PRS):
        r = tp.gh.repos[name]
        r.pulls = [{'number': 10 + i, 'sha': tp.sha(name, f'pr{i}'), 'labels': [], 'updated_at': tp.days_ago(1)}
                   for i in range(n)]
        r.main_history = [tp.sha(name, 'h1')]
        for p in r.pulls:
            tp.gh.status(name, p['sha'], 'argo-ci/all', 'success', 'Passed', BOT)
        for x in (r.main_sha, tp.sha(name, 'h1')):
            tp.gh.status(name, x, 'argo-ci/all', 'success', 'Passed', BOT)
    # Half the heads still have their finished run (kept for a day), half
    # had theirs deleted.
    for i, name in enumerate(repos):
        for j, p in enumerate(tp.gh.repos[name].pulls):
            if (i + j) % 2 == 0:
                finished(tp.run_name(name, p['sha']))
            elif direct and (i + j) % 4 == 1:
                pullhost(name, p['sha'])
        if direct and i % 2 == 0:
            pullhost(name, tp.sha(name, 'h1'))
    if direct:
        tp.PULLHOST1.update(login=tp.PULLHOST1_LOGIN)
        tp.kube.configmaps['argo-ci', 'ci-first-seen'] = {}
    return repos


def finished(name):
    tp.kube.workflows['argo-ci', name] = {'metadata': {
        'name': name, 'uid': 'uid-' + name, 'resourceVersion': '1', 'creationTimestamp': tp.days_ago(0.5),
        'labels': {'app.kubernetes.io/part-of': 'argo-ci', 'workflows.argoproj.io/phase': 'Succeeded',
                   'workflows.argoproj.io/completed': 'true'}}}


def settle():
    """Polls until one starts nothing, each start given a finished run and a
    passed argo-ci/all; then two more, so the poller's cache holds it all."""
    for _ in range(6):
        started, _ = tp.poll()
        for s in started:
            tp.gh.status(s['repo'], s['sha'], 'argo-ci/all', 'success', 'Passed', BOT)
            finished(s['name'])
        if not started:
            break
    tp.poll()
    tp.poll()


def poll_cpu():
    (started, log), t = cpu(tp.poll)
    return started, log, t


def report(args, repos, rows):
    print(f'engine: {tp.ENGINE}{" (direct route on)" if args.direct_route else ""}')
    print(f'{len(repos)} repos, {sum(len(tp.gh.repos[r].pulls) for r in repos)} open PRs; '
          f'user+sys CPU seconds, median of {args.rounds}')
    for k, v in rows.items():
        print(f'{k:40} {statistics.median(v):7.2f}   ({" ".join(f"{x:.2f}" for x in v)})')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--engine', type=Path, default=tp.ENGINE)
    ap.add_argument('--rounds', type=int, default=3)
    ap.add_argument('--direct-route', action='store_true')
    args = ap.parse_args()
    tp.ENGINE = args.engine.resolve()
    tp.setUpModule()
    tp.box.moves['/verbs-config'] = f'{tp.box.root}/verbs-config'
    vc = tp.box.root / 'verbs-config'
    vc.mkdir()
    (vc / 'restart-apps').write_text('')
    (vc / 'read-namespaces').write_text('argo-ci\n')
    (vc / 'helm-releases').write_text('')
    try:
        repos = fixture(args.direct_route)
        settle()
        rows = {}
        idle = []
        for _ in range(args.rounds):
            started, log, t = poll_cpu()
            assert started == [], started
            idle.append(t)
        rows['find, idle'] = idle
        if args.direct_route:
            change = []
            for k in range(args.rounds):
                name = repos[k]
                pr = tp.gh.repos[name].pulls[0]
                pr.update(sha=tp.sha(name, f'pushed{k}'), updated_at=fakes.now())
                pullhost(name, pr['sha'])
                started, log, t = poll_cpu()
                assert started == [], (started, log)
                change.append(t)
                settle()
            rows['find, one push the pull host passed'] = change
            report(args, repos, rows)
            return
        change = []
        for k in range(args.rounds):
            name = repos[k]
            pr = tp.gh.repos[name].pulls[0]
            pr.update(sha=tp.sha(name, f'pushed{k}'), updated_at=fakes.now())
            started, log, t = poll_cpu()
            assert [s['sha'] for s in started] == [pr['sha']], (started, log)
            change.append(t)
            tp.gh.status(name, pr['sha'], 'argo-ci/all', 'success', 'Passed', BOT)
            finished(started[0]['name'])
            settle()
        rows['find, one new push'] = change

        def rerun():
            r = tp.run('rerun.yaml')
            assert r.returncode == 0, r.stderr
            return r
        idle = []
        for _ in range(args.rounds):
            tp.kube.created.clear()
            _, t = cpu(rerun)
            assert tp.kube.created == []
            idle.append(t)
        rows['ci-rerun, no new comment'] = idle
        change = []
        for k in range(args.rounds):
            name = repos[k]
            r = tp.gh.repos[name]
            pr = r.pulls[1]
            pr['updated_at'] = '2099-01-01T00:00:00Z'
            r.comments[pr['number']] = [{'id': 700 + k, 'created_at': '2099-01-01T00:00:00Z', 'body': '/argo-ci rerun',
                                         'user': {'login': 'maintainer'}, 'author_association': 'OWNER'}]
            tp.kube.created.clear()
            out, t = cpu(rerun)
            assert len(tp.kube.created) == 1, out.stderr
            change.append(t)
            # Answered: the re-run's status is newer than the comment.
            tp.gh.status(name, pr['sha'], 'argo-ci/all', 'success', 'Passed', BOT)
            r.statuses[pr['sha']][-1]['created_at'] = '2099-01-01T00:00:01Z'
            finished(tp.run_name(name, pr['sha']))
        rows['ci-rerun, one /argo-ci rerun'] = change

        def verbs():
            r = tp.run('components/verbs/verbs.yaml')
            assert r.returncode == 0, r.stderr
            return r
        idle = []
        for _ in range(args.rounds):
            tp.kube.created.clear()
            _, t = cpu(verbs)
            assert tp.kube.created == []
            idle.append(t)
        rows['ci-verbs, no new comment'] = idle
        change = []
        tp.gh.permissions['maintainer'] = 'write'
        for k in range(args.rounds):
            name = repos[k]
            r = tp.gh.repos[name]
            at = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(time.time() - 60))
            r.comments.setdefault(2, []).append({'id': 900 + k, 'created_at': at, 'body': '/argo-ci get pods argo-ci',
                                                 'user': {'login': 'maintainer'}, 'author_association': 'OWNER'})
            tp.kube.created.clear()
            out, t = cpu(verbs)
            assert [w['metadata']['name'] for _, w in tp.kube.created] == [f'verb-c{900 + k}'], out.stderr
            change.append(t)
            r.comments[2] = []
        rows['ci-verbs, one verb asked'] = change
        report(args, repos, rows)
    finally:
        tp.tearDownModule()


if __name__ == '__main__':
    main()
