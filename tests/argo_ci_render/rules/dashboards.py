"""Dashboards: every Grafana dashboard the case renders loads into the "Argo
CI" folder and names no datasource, namespace or node of its own.

Each ConfigMap labelled grafana_dashboard (the Grafana sidecar's label):
  - label value "1" and annotation grafana_folder: Argo CI;
  - each key holds valid dashboard JSON with a uid starting argo-ci-;
  - a datasource variable (type datasource, query prometheus) and a
    namespace variable (except argo-ci-host: a pull-agent host's pushed
    series carry no namespace, and it is chosen by a host variable);
  - optionally a loki variable (type datasource, query loki), the only
    other datasource a dashboard may name (ADR 0013: Investigate's logs);
  - every datasource a panel, target or variable names is ${datasource}
    (or $datasource), or ${loki} (or $loki) where the loki variable
    exists, never a fixed uid; an annotation may also name Grafana's
    built-in "-- Grafana --";
  - no query (PromQL or LogQL) matches namespace with a fixed value: it
    uses $namespace.
The Engine must ship its six fixed dashboards (ADR 0013): argo-ci-overview,
argo-ci-now, argo-ci-performance, argo-ci-history (Failures, keeping
History's uid for alert links and bookmarks), argo-ci-investigate and
argo-ci-resolution, and the host dashboard argo-ci-host (ADR 0015).
"""
import os
import re
import sys

sys.path.insert(0, os.environ["RENDER_TEST_DIR"])
import obslib  # noqa: E402

REQUIRED = {"argo-ci-overview", "argo-ci-now", "argo-ci-performance", "argo-ci-history",
            "argo-ci-investigate", "argo-ci-resolution", "argo-ci-host", "argo-ci-savings",
            "argo-ci-snapshot"}
NO_NAMESPACE = {"argo-ci-host"}
DATASOURCE_VARS = {"${datasource}", "$datasource"}
GRAFANA_BUILT_IN = "-- Grafana --"
fail = obslib.fail


def datasources(node, where=""):
    """(where, uid) for every datasource reference in the dashboard."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "datasource":
                if isinstance(v, dict) and v.get("uid") is not None:
                    yield where, str(v["uid"])
                elif isinstance(v, str):
                    yield where, v
            else:
                yield from datasources(v, f"{where}/{k}" if where else k)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from datasources(v, f"{where}[{i}]")


seen = set()
for cm, key, dash in obslib.dashboards():
    m = cm["metadata"]
    who = f"{m['name']}/{key}"
    if (m.get("labels") or {}).get("grafana_dashboard") != "1":
        fail(f"{who}: label grafana_dashboard is not \"1\"")
    if (m.get("annotations") or {}).get("grafana_folder") != "Argo CI":
        fail(f"{who}: annotation grafana_folder is not \"Argo CI\"")
    uid = dash.get("uid", "")
    if not uid.startswith("argo-ci-"):
        fail(f"{who}: uid {uid!r} doesn't start with argo-ci-")
    if uid in seen:
        fail(f"{who}: uid {uid} used twice")
    seen.add(uid)
    variables = {v.get("name"): v for v in (dash.get("templating") or {}).get("list") or []}
    ds = variables.get("datasource") or {}
    if ds.get("type") != "datasource" or ds.get("query") != "prometheus":
        fail(f"{who}: no datasource variable (type datasource, query prometheus)")
    if "namespace" not in variables and uid not in NO_NAMESPACE:
        fail(f"{who}: no namespace variable")
    loki = variables.get("loki")
    if loki is not None and (loki.get("type") != "datasource" or loki.get("query") != "loki"):
        fail(f"{who}: variable loki is not a datasource variable of type loki")
    for where, ref in datasources(dash):
        # A variable may name the plugin type itself ("prometheus", "loki").
        allowed = DATASOURCE_VARS | (obslib.LOKI_VARS if loki is not None else set())
        if where.startswith("templating/list"):
            allowed = allowed | {"prometheus"} | ({"loki"} if loki is not None else set())
        # Annotations may read Grafana's own (the Tweak marks, tagged
        # perf-tweak): no cluster, host or fixed uid in that.
        if where.startswith("annotations/list"):
            allowed = allowed | {GRAFANA_BUILT_IN}
        if ref not in allowed:
            fail(f"{who}: {where} names datasource {ref!r}, not a datasource variable")
    for where, expr in [*obslib.exprs(dash), *obslib.log_exprs(dash)]:
        if re.search(r'\bnamespace\s*!?[=~]~?\s*["\'](?!\$)', expr):
            fail(f"{who}: {where} matches a fixed namespace, not $namespace: {expr}")
    print(f"{who}: uid {uid}, {sum(1 for _ in obslib.panels(dash))} panels")

for uid in sorted(REQUIRED - seen):
    fail(f"dashboard {uid} is missing")
obslib.done()
