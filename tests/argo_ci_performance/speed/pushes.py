"""Scripted Time to Feedback from the push, as the fake Prometheus serves it
for the speed section's query (ttf-push-buckets in queries.json).

A test lists commits (repo, seconds, and optionally vm, route, superseded);
buckets() turns them into the cumulative histogram buckets Prometheus would
give for `sum by (le, repo, vm, route, superseded) (increase(...[7d]))`,
with the metric's own bucket bounds (engine/docs/logs.md).
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import fakes  # noqa: E402

BOUNDS = [15, 30, 60, 120, 180, 300, 360, 600, 900, 1200, 1800, 2700, 3600, 7200]
BY = 'le, repo, vm, route, superseded'


def commits(repo, n, seconds, vm=False, route='direct', superseded=False):
    """n commits of repo, each answered in seconds."""
    return [(repo, seconds, vm, route, superseded)] * n


def buckets(cs):
    """The bucket series for a list of commits: [(labels, cumulative count)]."""
    seen = {}
    for repo, seconds, vm, route, superseded in cs:
        key = (repo, 'true' if vm else 'false', route, 'true' if superseded else 'false')
        seen.setdefault(key, []).append(seconds)
    out = []
    for (repo, vm, route, superseded), times in seen.items():
        labels = {'repo': repo, 'vm': vm, 'route': route, 'superseded': superseded}
        for le in BOUNDS + ['+Inf']:
            count = len(times) if le == '+Inf' else sum(1 for t in times if t <= le)
            out.append(({**labels, 'le': str(le)}, count))
    return out


def script(prom, cs):
    """Script this week's commits on the fake Prometheus."""
    prom.week(fakes.TTF_PUSH, by=BY, now=buckets(cs))
