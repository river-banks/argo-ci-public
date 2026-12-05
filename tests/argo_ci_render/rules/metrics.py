"""Metrics: every metric an alert or dashboard reads exists.

A name counts as known when:
  - ci-watch declares it (an m("name"; ...) or c("name"; ...) line in the
    Engine's watch/ci-watch.sh; the real Engine's, for a case whose own
    engine/ folder has none); or
  - it is listed in metrics/*.txt here, one name per line: metrics other
    exporters serve (kube-state-metrics, the Argo controller, Alertmanager).
A histogram's _bucket, _sum and _count series count when the base name is
known. A misspelt name would leave a panel blank or an alert silent
forever, so it fails here instead.
"""
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.environ["RENDER_TEST_DIR"])
import obslib  # noqa: E402

here = Path(os.environ["RENDER_TEST_DIR"])
fail = obslib.fail


watch = obslib.engine_file("watch/ci-watch.sh")
pr_status = obslib.engine_file("watch/ci-pr-status.sh")
known = set()
for script in (watch, pr_status):
    known |= set(re.findall(r'\b[mc]\("([a-zA-Z_:][\w:]*)";', script.read_text()))
if not known:
    fail(f"{watch}: no m(\"...\"; or c(\"...\"; metric declarations found")
for f in sorted((here / "metrics").glob("*.txt")):
    for line in f.read_text().splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            known.add(line)


def is_known(name):
    return name in known or re.sub(r"_(bucket|sum|count)$", "", name) in known


uses = []
for group, alert, rule in obslib.alerts():
    uses.append((f"alert {alert} ({group})", rule["expr"]))
for cm, key, dash in obslib.dashboards():
    uses += [(f"{cm['metadata']['name']}/{key} {where}", e) for where, e in obslib.exprs(dash)]

read = set()
for where, expr in uses:
    for name in sorted(obslib.metric_names(str(expr))):
        read.add(name)
        if not is_known(name):
            fail(f"{where} reads {name}, which nothing serves "
                 f"(not in ci-watch.sh or tests/argo_ci_render/metrics/*.txt)")
print(f"{len(uses)} queries read {len(read)} metrics, {len(known)} known")
obslib.done()
