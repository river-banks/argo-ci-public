"""Helpers the observability rules share (alerts, dashboards, metrics): the
rendered PrometheusRules and Grafana dashboards of a case. Not a rule
itself, so it lives outside rules/."""
import json
import os
import re
import sys
from pathlib import Path

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)


failures = []


def fail(msg):
    failures.append(msg)
    print(f"FAIL {msg}")


def done():
    sys.exit(1 if failures else 0)


def engine_file(rel):
    """rel inside the case's Engine, or the real Engine's for a case whose
    own engine/ folder (a wrapper around the real one) lacks it."""
    p = Path(os.environ["ENGINE_DIR"]) / rel
    if p.exists():
        return p
    return Path(os.environ["RENDER_TEST_DIR"]).parents[1] / "engine" / rel


def docs():
    return [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]


def prometheus_rules():
    """{group file name: PrometheusRule}. The name is the argo-ci/rules
    label (backlog, controller, ...), or the object's name without it."""
    out = {}
    for d in docs():
        if d.get("kind") == "PrometheusRule":
            m = d["metadata"]
            out[(m.get("labels") or {}).get("argo-ci/rules", m["name"])] = d
    return out


def alerts():
    """(group file, alert name, rule) for every alert rendered."""
    for f, pr in prometheus_rules().items():
        for g in (pr.get("spec") or {}).get("groups") or []:
            for r in g.get("rules") or []:
                if "alert" in r:
                    yield f, r["alert"], r


def dashboards():
    """(ConfigMap name, key, parsed dashboard) for every ConfigMap the
    Grafana sidecar would load."""
    for d in docs():
        m = d.get("metadata") or {}
        if d.get("kind") == "ConfigMap" and (m.get("labels") or {}).get("grafana_dashboard") is not None:
            for key, text in (d.get("data") or {}).items():
                try:
                    dash = json.loads(text)
                except ValueError as e:
                    fail(f"{m.get('name')}/{key}: not dashboard JSON: {e}")
                    continue
                yield d, key, dash


def panels(dash):
    """Every panel, rows' nested panels included."""
    for p in dash.get("panels") or []:
        yield p
        yield from p.get("panels") or []


LOKI_VARS = {"${loki}", "$loki"}


def is_loki(node):
    """Whether a panel or target reads the loki datasource variable, whose
    expressions are LogQL, not PromQL (ADR 0013)."""
    ds = node.get("datasource")
    ref = ds.get("uid") if isinstance(ds, dict) else ds
    return ref in LOKI_VARS


def reads_loki(panel, target):
    return is_loki(target) or (is_loki(panel) and not target.get("datasource"))


def log_exprs(dash):
    """(where, LogQL) for every panel target on the loki datasource."""
    for p in panels(dash):
        for t in p.get("targets") or []:
            if reads_loki(p, t) and t.get("expr"):
                yield f"panel {p.get('title')!r}", t["expr"]


def exprs(dash):
    """(where, PromQL) for every panel target and query variable. Targets
    on the loki datasource (LogQL) are left out."""
    for p in panels(dash):
        for t in p.get("targets") or []:
            if reads_loki(p, t):
                continue
            if t.get("expr"):
                yield f"panel {p.get('title')!r}", t["expr"]
    for v in (dash.get("templating") or {}).get("list") or []:
        q = v.get("query")
        q = q.get("query") if isinstance(q, dict) else q
        if v.get("type") == "query" and q:
            yield f"variable {v.get('name')}", q


KEYWORDS = {"by", "without", "on", "ignoring", "group_left", "group_right", "and", "or", "unless",
            "bool", "offset", "inf", "nan", "atan2", "start", "end"}
LABEL_LIST = re.compile(r"\b(by|without|on|ignoring|group_left|group_right)\s*\([^)]*\)")


def metric_names(expr):
    """The metric names a PromQL expression reads: every name that isn't a
    function, keyword, label or Grafana variable. label_values(m, l) reads m."""
    e = re.sub(r'"(\\.|[^"\\])*"' + r"|'(\\.|[^'\\])*'", '""', expr)
    e = re.sub(r"\{[^}]*\}", "", e)
    e = re.sub(r"\[[^\]]*\]", "", e)
    e = LABEL_LIST.sub(" ", e)
    e = re.sub(r"label_values\(\s*([a-zA-Z_:][\w:]*)\s*,\s*\w+\s*\)", r" \1 ", e)
    e = re.sub(r"\$\{?\w+\}?", " ", e)
    names = set()
    for m in re.finditer(r"(?<![\w.$])([a-zA-Z_:][\w:]*)(\s*\()?", e):
        name, call = m.group(1), m.group(2)
        if call or name.lower() in KEYWORDS:
            continue
        names.add(name)
    return names
