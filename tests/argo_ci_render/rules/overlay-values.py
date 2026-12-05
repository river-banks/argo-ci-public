"""Overlay values: each value the Overlay sets lands where it should.

Always: no $(VAR) the Engine declares is left unfilled (a value that reached
a field kustomize doesn't fill).
With EXPECT (expect.yaml) also, each optional:
  namespace             every namespaced object, and every RoleBinding's
                        subjects, is in it; but the janitor's Role and
                        RoleBinding, and the controller's scrape policy
                        (the cilium component), in workflows-namespace
  intake-namespace      the Intake's own objects (components/intake) are there,
                        not in namespace; rule intake checks the rest of its values
  workflows-namespace   the janitor clears runs there, and its Role there;
                        the PodMonitor scrapes the controller there (the
                        cilium component adds the policy that lets it)
  workflows-controller  may restart that Deployment, and only that one
  argo-ui               every Status link is <argo-ui>/workflows/<namespace>/...
  image-prefix          every image starts with it (or with one of them, if a list:
                        a baked image an Overlay builds itself sits beside the mirror)
  limits                ci-limits holds these keys and values
  fast-paths            github-poller and ci-rerun both get these fast-lane
                        paths ("" for none)
  publish-registry      repo-ci-vm's publish step pushes there
  publish-secret        and mounts that Secret's push credential
  fast-paths            github-poller and ci-rerun both get these CI paths
                        ("" for none)
  tiers                 urgent, ci-main and normal: the janitor gets these
                        Priority Tier numbers
  control-priority-class  the pods CI runs to control itself (the janitor, the
                        poller, rerun and ci-watch) get this PriorityClass
                        ("" for none)
  settings              vm-reoffer-cap and stale-pr-days: the Performance
                        dashboard's Settings panel draws each as vector(<value>),
                        so the render shows the value the Overlay set
  review                the weekly Performance Review's environment variable:
                        value, each as the Overlay set it (spec #1243: the
                        Targets' due dates, Judged Repo pushes, Flaky list cap
                        and age limit), through the CronWorkflow's parameters
  (and always, with EXPECT: the weekly Performance Review mounts each of its
  sections, speed, trust and doubles, where its SECTIONS_DIR points)
Always: no dockerd --registry-mirror is empty (vm-registry-mirror ""), which
dockerd rejects.
Always: the janitor's three Tier numbers are whole numbers, Urgent above
CI Main above Normal above 0.
"""
import json
import os
import re
import sys
from pathlib import Path

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)
CLUSTER_SCOPED = {"ValidatingAdmissionPolicy", "ValidatingAdmissionPolicyBinding", "ClusterRole",
                  "ClusterRoleBinding", "Namespace", "RuntimeClass", "PriorityClass"}
failures = []


def fail(msg):
    failures.append(msg)
    print(f"FAIL {msg}")


def strings(node):
    if isinstance(node, dict):
        for v in node.values():
            yield from strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from strings(v)
    elif isinstance(node, str):
        yield node


def walk(node, key):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == key:
                yield v
            yield from walk(v, key)
    elif isinstance(node, list):
        for v in node:
            yield from walk(v, key)


def name(doc):
    m = doc.get("metadata") or {}
    return f"{doc.get('kind')} {m.get('namespace', '')}/{m.get('name')}"


docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
text = open(os.environ["RENDERED"]).read()

engine_kustomization = yaml.safe_load((Path(os.environ["ENGINE_DIR"]) / "kustomization.yaml").read_text())
for var in [v["name"] for v in engine_kustomization.get("vars") or []]:
    if f"$({var})" in text:
        fail(f"$({var}) is left unfilled in the render")

for d in docs:
    for arg in strings(d):
        if arg.strip() == "--registry-mirror=":
            fail(f"{name(d)}: an empty --registry-mirror (vm-registry-mirror must be a URL)")

janitor = next((d for d in docs if d.get("kind") == "CronWorkflow" and d["metadata"]["name"] == "ci-janitor"), None)
janitor_params = {p["name"]: p.get("value") for p in janitor["spec"]["workflowSpec"]["arguments"]["parameters"]}
tiers = {k: v for k, v in janitor_params.items() if k.startswith("tier-")}
try:
    urgent, ci_main, normal = (int(tiers[f"tier-{t}"]) for t in ("urgent", "ci-main", "normal"))
    if not urgent > ci_main > normal > 0:
        fail(f"Tier numbers must run Urgent > CI Main > Normal > 0, not {urgent}, {ci_main}, {normal}")
except (KeyError, ValueError):
    fail(f"ci-janitor lacks a whole-number tier-urgent, tier-ci-main and tier-normal: {tiers}")

expect = yaml.safe_load(open(os.environ["EXPECT"])) if os.environ.get("EXPECT") else None
if not expect:
    print("no expect.yaml: only checked that every value was filled in")
    sys.exit(1 if failures else 0)

ns, wf_ns = expect.get("namespace"), expect.get("workflows-namespace")
controller, ui, prefix = expect.get("workflows-controller"), expect.get("argo-ui"), expect.get("image-prefix")


def is_reach(d):
    m = d.get("metadata") or {}
    if m.get("namespace") != wf_ns:
        return False
    return (d.get("kind") in ("Role", "RoleBinding") and m.get("name") == "ci-janitor") \
        or (d.get("kind") == "CiliumNetworkPolicy" and m.get("name") == "argo-ci-controller-scrape")


if ns:
    for d in docs:
        if d.get("kind") in CLUSTER_SCOPED or is_reach(d):
            continue
        if expect.get("intake-namespace") and (d.get("metadata") or {}).get("namespace") == expect["intake-namespace"]:
            continue
        if (d.get("metadata") or {}).get("namespace") != ns:
            fail(f"{name(d)} is not in namespace {ns}")
    for d in docs:
        if d.get("kind") == "RoleBinding":
            for s in d.get("subjects") or []:
                if s.get("kind") == "ServiceAccount" and s.get("namespace") != ns:
                    fail(f"{name(d)}: subject {s.get('name')} is not in namespace {ns}")

if wf_ns:
    reach = [d for d in docs if is_reach(d)]
    if sorted(d["kind"] for d in reach if d["kind"] != "CiliumNetworkPolicy") != ["Role", "RoleBinding"]:
        fail(f"the janitor's Role and RoleBinding are not both in {wf_ns}")
    scrape = next((d for d in docs if d.get("kind") == "PodMonitor"
                   and d["metadata"]["name"] == "argo-ci-workflow-controller"), {})
    if ((scrape.get("spec") or {}).get("namespaceSelector") or {}).get("matchNames") != [wf_ns]:
        fail(f"no PodMonitor argo-ci-workflow-controller scraping the controller in {wf_ns}")
    policy = [d["metadata"]["name"] for d in docs if is_reach(d) and d["kind"] == "CiliumNetworkPolicy"]
    print(f"controller scrape in {wf_ns}: PodMonitor {(scrape.get('metadata') or {}).get('name')}, "
          f"policy {', '.join(policy) or 'none (no cilium component)'}")
    params = janitor_params
    if params.get("namespaces") != f"{ns} {wf_ns}":
        fail(f"ci-janitor's namespaces are {params.get('namespaces')!r}, not {ns} {wf_ns!r}")
if controller:
    role = next((d for d in docs if is_reach(d) and d["kind"] == "Role"), {})
    names = [n for r in role.get("rules") or [] for n in r.get("resourceNames") or []]
    if names != [controller]:
        fail(f"the janitor's Role may restart {names}, not [{controller}]")
    script = next((d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "ci-janitor-script"), {})
    if f"namespaces/{wf_ns}/deployments/{controller}" not in "\n".join(strings(script)):
        fail(f"ci-janitor doesn't restart deployment {wf_ns}/{controller}")

if ui:
    links = re.findall(r"RUN_URL=(\S+)", text) + [
        e["value"] for d in docs for env in walk(d, "env") for e in env if e.get("name") == "TARGET_URL"]
    if not links:
        fail("no Status link (RUN_URL, TARGET_URL) found")
    for link in links:
        if not link.startswith(f"{ui}/workflows/{ns}"):
            fail(f"Status link {link} doesn't start with {ui}/workflows/{ns}")

if prefix:
    prefixes = tuple([prefix] if isinstance(prefix, str) else prefix)
    for d in docs:
        for image in walk(d, "image"):
            if isinstance(image, str) and "{{" not in image and not image.startswith(prefixes):
                fail(f"{name(d)}: image {image} doesn't start with {' or '.join(prefixes)}")

if expect.get("limits"):
    limits = next((d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "ci-limits"), {})
    for k, v in expect["limits"].items():
        if (limits.get("data") or {}).get(k) != v:
            fail(f"ci-limits {k} is {(limits.get('data') or {}).get(k)!r}, not {v!r}")

if "tiers" in expect:
    for tier, want in expect["tiers"].items():
        got = janitor_params.get(f"tier-{tier}")
        if got != str(want):
            fail(f"ci-janitor: tier-{tier} is {got!r}, not {str(want)!r}")

# Targets (GLOSSARY.md): the Performance Review and the Performance dashboard
# read these numbers, so each must be a usable number whatever the Overlay set.
targets = next((d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "ci-performance-targets"), None)
if targets is None:
    fail("no ConfigMap ci-performance-targets")
else:
    got = targets.get("data") or {}
    try:
        for key in ("plain-p95-seconds", "vm-p95-seconds", "push-p50-seconds", "push-p95-seconds"):
            if not float(got[key]) > 0:
                fail(f"ci-performance-targets: {key} is {got[key]!r}, not a number above 0")
        if not 0 < float(got["broken-share"]) <= 1:
            fail(f"ci-performance-targets: broken-share is {got['broken-share']!r}, not above 0 and at most 1")
    except (KeyError, ValueError) as e:
        fail(f"ci-performance-targets: {e!r} (data: {got})")
    for key, want in (expect.get("targets") or {}).items():
        if str(got.get(key)) != str(want):
            fail(f"ci-performance-targets: {key} is {got.get(key)!r}, not {str(want)!r}")
    dash = "\n".join(strings([d for d in docs if d.get("kind") == "ConfigMap"
                              and d["metadata"]["name"].startswith("argo-ci-dashboard-performance")]))
    for key in ("plain-p95-seconds", "vm-p95-seconds"):
        if f"vector({got.get(key)})" not in dash:
            fail(f"the Performance dashboard doesn't draw the {key} Target (vector({got.get(key)}))")

# The weekly Performance Review: its sections are mounted where review.sh looks
# for them, and the Overlay's values reach its environment.
review = next((d for d in docs if d.get("kind") == "CronWorkflow"
               and d["metadata"]["name"] == "ci-performance-review"), None)
if review is None:
    fail("no CronWorkflow ci-performance-review")
else:
    wf = review["spec"]["workflowSpec"]
    params = {p["name"]: p.get("value") for p in wf["arguments"]["parameters"]}
    step = next(t["script"] for t in wf["templates"] if "script" in t)
    env = {}
    for e in step.get("env") or []:
        m = re.fullmatch(r"\{\{workflow\.parameters\.([\w-]+)\}\}", str(e.get("value", "")))
        env[e["name"]] = params.get(m.group(1)) if m else e.get("value")
    mounts = {m["name"]: m["mountPath"] for m in step.get("volumeMounts") or []}
    volume = next((v["configMap"]["name"] for v in wf.get("volumes") or []
                   if v["name"] in mounts and mounts[v["name"]] == env.get("SECTIONS_DIR")
                   and "configMap" in v), None)
    sections = next((d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == volume), {})
    if sorted((sections.get("data") or {})) != ["doubles.jq", "speed.jq", "trust.jq"]:
        fail(f"ci-performance-review doesn't mount speed.jq, trust.jq and doubles.jq at its SECTIONS_DIR "
             f"({env.get('SECTIONS_DIR')!r}, ConfigMap {volume!r})")
    for key, want in (expect.get("review") or {}).items():
        if env.get(key) != str(want):
            fail(f"ci-performance-review: {key} is {env.get(key)!r}, not {str(want)!r}")

# The CI speed settings (spec #817): the Engine reads them where a stream wires
# them in; the Performance dashboard's Settings panel draws each, by its legend.
SETTING_LEGENDS = {"vm-reoffer-cap": "VM re-offer cap", "stale-pr-days": "Stale PR age (days)"}
if "settings" in expect:
    drawn = {}
    for d in docs:
        if d.get("kind") != "ConfigMap" or not d["metadata"]["name"].startswith("argo-ci-dashboard-performance"):
            continue
        for raw in (d.get("data") or {}).values():
            try:
                dash = json.loads(raw)
            except ValueError:
                continue
            for panel in dash.get("panels") or []:
                for t in panel.get("targets") or []:
                    if t.get("legendFormat"):
                        drawn[t["legendFormat"]] = t.get("expr")
    for key, want in expect["settings"].items():
        legend = SETTING_LEGENDS.get(key, key)
        if drawn.get(legend) != f"vector({want})":
            fail(f"the Performance dashboard doesn't draw {key} ({legend}) as vector({want}), "
                 f"but {drawn.get(legend)!r}")

if "control-priority-class" in expect:
    # Every pod CI runs to control itself: the janitor, the poller and rerun
    # (each script template of their CronWorkflows) and ci-watch.
    want = expect["control-priority-class"]
    for cron in ("ci-janitor", "github-poller", "ci-rerun", "ci-performance-review"):
        d = next((d for d in docs if d.get("kind") == "CronWorkflow" and d["metadata"]["name"] == cron), None)
        if d is None:
            fail(f"no CronWorkflow {cron}")
            continue
        for t in d["spec"]["workflowSpec"]["templates"]:
            if "script" in t and t.get("priorityClassName", "") != want:
                fail(f"{cron}/{t['name']}: priorityClassName is {t.get('priorityClassName', '')!r}, not {want!r}")
    watch = next((d for d in docs if d.get("kind") == "Deployment" and d["metadata"]["name"] == "ci-watch"), None)
    if watch is not None:
        got = watch["spec"]["template"]["spec"].get("priorityClassName", "")
        if got != want:
            fail(f"ci-watch: priorityClassName is {got!r}, not {want!r}")

if "fast-paths" in expect:
    for kind, cron in (("CronWorkflow", "github-poller"), ("CronWorkflow", "ci-rerun")):
        d = next((d for d in docs if d.get("kind") == kind and d["metadata"]["name"] == cron), None)
        params = {p["name"]: p.get("value") for p in
                  (((d or {}).get("spec") or {}).get("workflowSpec") or {}).get("arguments", {}).get("parameters", [])}
        if params.get("fast-paths") != expect["fast-paths"]:
            fail(f"{cron}: fast-paths is {params.get('fast-paths')!r}, not {expect['fast-paths']!r}")

vm_run = next((d for d in docs if d.get("kind") == "WorkflowTemplate"
               and d["metadata"]["name"] == "repo-ci-vm"), {})
if "publish-registry" in expect:
    step = next((t for t in (vm_run.get("spec") or {}).get("templates", []) if t["name"] == "publish"), {})
    env = {e["name"]: e.get("value") for e in (step.get("script") or {}).get("env", [])}
    if env.get("PUBLISH_REGISTRY") != expect["publish-registry"]:
        fail(f"repo-ci-vm/publish pushes to {env.get('PUBLISH_REGISTRY')!r}, not {expect['publish-registry']!r}")
if "publish-secret" in expect:
    vol = next((v for v in (vm_run.get("spec") or {}).get("volumes", []) if v["name"] == "publish-push"), {})
    if (vol.get("secret") or {}).get("secretName") != expect["publish-secret"]:
        fail(f"repo-ci-vm's publish-push volume is Secret {(vol.get('secret') or {}).get('secretName')!r}, "
             f"not {expect['publish-secret']!r}")

print(f"checked {', '.join(k for k in expect)}")
sys.exit(1 if failures else 0)
