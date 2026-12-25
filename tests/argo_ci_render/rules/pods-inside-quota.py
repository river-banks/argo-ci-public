"""The namespace's pod quota holds what the nodes can schedule.

From 16 to 23 Nov 2026 pods was the only quota line ever full (20 of 20),
mostly route pods waiting on pull-host-1, which had no cap. A pod the quota
refuses breaks nothing in Argo (the controller marks it Pending and tries
again every 10 s), but every try reads and writes the whole run. Raising
pods to cover every slot (44) did not fit either: the two workers argo-ci
may use were already 83% and 97% full on CPU requests. So:

  - every Argo semaphore on ci-limits names one of the slot keys below,
    so a new slot is counted;
  - a repo's share of route or sandbox (SHARED) is at most the whole lock,
    and every repo listed for one has its key;
  - where the Pull Lane is in, its router's route template takes the
    ci-limits `route` slot, and its podSpecPatch drops Argo's init and wait
    CPU requests to ROUTE_EXEC_CPU (a route pod is a script that waits);
  - the check runs (CHECK_RUNS) drop Argo's init and wait to CHECK_EXEC_CPU
    in a Workflow-level podSpecPatch, since the controller's executor
    default (100m each) is in its Helm-only ConfigMap that Git never
    reaches. After that 100m, 8 check pods could not schedule for
    "Insufficient cpu" on 24 Nov 2026. Such a patch adds a bare wait
    container, with no image, to a pod that has none (a resource or data
    template), so each of those in or called from the run deletes it in
    its own podSpecPatch;
  - the ResourceQuota's pods hold the standing pods (one per Deployment
    replica, StatefulSet replica and CloudNativePG instance in the
    namespace), every route slot, and a floor for the rest of the work:
    the biggest other slot plus one for a CronWorkflow, CronJob or short
    step. Past that floor, other work queues on the quota while route pods
    wait, which is what the slots are there to bound;
  - the control pods (CONTROL_PODS: the poller, rerun, verbs and janitor
    CronWorkflows, which start every few minutes) drop Argo's init and
    wait to CONTROL_EXEC_CPU in each template's podSpecPatch. Their wait
    sidecar used about 1m CPU on 30 Nov 2026 against the 100m default,
    and the worker they run on needed that CPU for the kubelet reserve
    (#1133).
"""
import os
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)

SLOTS = ("repo-ci", "vm", "sandbox", "route")
# A route pod's init and wait containers ask at most this much CPU.
ROUTE_EXEC_CPU = 0.010
# The WorkflowTemplates every check pod runs in, and what their init and
# wait containers ask at most.
CHECK_RUNS = ("repo-ci", "repo-ci-vm")
CHECK_EXEC_CPU = 0.020
# The control CronWorkflows' pod templates, and what their init and wait
# containers ask at most. A CronWorkflow missing from a case is skipped (an
# optional part may not be in); a named template missing from one is not.
CONTROL_PODS = {
    "github-poller": ("find", "unwatched", "count-stopped"),
    "ci-rerun": ("rerun",),
    "ci-verbs": ("verbs",),
    "ci-janitor": ("sweep",),
}
CONTROL_EXEC_CPU = 0.010
# Templates whose pod has no wait container (Argo v3.7 workflowpod.go).
NO_WAIT = ("resource", "data")
problems = []


def fail(msg):
    problems.append(msg)
    print(f"FAIL {msg}")


def semaphores(node, where):
    """(where, key) of every ci-limits semaphore under node."""
    if isinstance(node, dict):
        sync = node.get("synchronization")
        if isinstance(sync, dict):
            # semaphore (one) is the older form Argo still accepts.
            for s in (sync.get("semaphores") or []) + [sync.get("semaphore")]:
                ref = (s or {}).get("configMapKeyRef") or {}
                if ref.get("name") == "ci-limits":
                    yield where, ref.get("key")
        for k, v in node.items():
            yield from semaphores(v, where)
    elif isinstance(node, list):
        for v in node:
            yield from semaphores(v, where)


def cpu_cores(value):
    """A Kubernetes CPU quantity ("10m", "0.1", 1) in cores; None if unset or not one."""
    if value is None:
        return None
    v = str(value)
    scale = {"n": 1e-9, "u": 1e-6, "m": 1e-3}.get(v[-1:], None)
    try:
        return float(v[:-1]) * scale if scale else float(v)
    except ValueError:
        return None


def load_patch(text, where):
    """A podSpecPatch as a dict ({} when unset); None, with a failure, when it is not an object."""
    try:
        # Argo takes YAML or JSON here; JSON is YAML.
        patch = yaml.load(text or "{}", Loader=Loader)
    except yaml.YAMLError:
        patch = None
    if not isinstance(patch, dict):
        fail(f"{where}: podSpecPatch is not a YAML or JSON object")
        return None
    return patch


def exec_cpu(text, where):
    """{container: requested CPU in cores or None} for Argo's init and wait, from a podSpecPatch."""
    found = {"init": None, "wait": None}
    patch = load_patch(text, where)
    for field, name in (("initContainers", "init"), ("containers", "wait")):
        for c in (patch or {}).get(field) or []:
            if isinstance(c, dict) and c.get("name") == name and c.get("$patch") != "delete":
                found[name] = cpu_cores(((c.get("resources") or {}).get("requests") or {}).get("cpu"))
    return found


def deletes_wait(text, where):
    """Whether a podSpecPatch deletes the wait container."""
    patch = load_patch(text, where) or {}
    return any(isinstance(c, dict) and c.get("name") == "wait" and c.get("$patch") == "delete"
               for c in patch.get("containers") or [])


def template_refs(node):
    """(WorkflowTemplate, template) of every templateRef under node."""
    if isinstance(node, dict):
        ref = node.get("templateRef")
        if isinstance(ref, dict) and ref.get("name") and ref.get("template"):
            yield ref["name"], ref["template"]
        for v in node.values():
            yield from template_refs(v)
    elif isinstance(node, list):
        for v in node:
            yield from template_refs(v)


def check_runs(docs):
    """Every check run asks CHECK_EXEC_CPU for Argo's helpers, and no pod in it gets a bare wait container."""
    wts = {d["metadata"]["name"]: d for d in docs if d.get("kind") == "WorkflowTemplate"}
    for name in CHECK_RUNS:
        wt = wts.get(name)
        if wt is None:
            continue
        spec = wt["spec"]
        for ctr, cpu in exec_cpu(spec.get("podSpecPatch"), f"{name} (Workflow)").items():
            if cpu is None or cpu > CHECK_EXEC_CPU:
                fail(f"{name}: the Workflow's podSpecPatch does not set Argo's {ctr} container to request at most"
                     f" {CHECK_EXEC_CPU * 1000:g}m CPU, so each check pod asks the controller's executor default")
        if exec_cpu(spec.get("podSpecPatch"), name)["wait"] is None:
            continue
        own = [(name, t) for t in spec.get("templates") or []]
        called = [(ref, t) for ref, tname in sorted(set(template_refs(spec.get("templates"))))
                  for t in (wts.get(ref, {}).get("spec", {}).get("templates") or []) if t.get("name") == tname]
        for owner, t in own + called:
            if any(k in t for k in NO_WAIT) and not deletes_wait(t.get("podSpecPatch"), f"{owner}/{t['name']}"):
                fail(f"{name}: {owner}/{t['name']} makes a pod with no wait container, and the Workflow's"
                     f" podSpecPatch adds a bare one with no image; delete it in the template's podSpecPatch"
                     f" ({{\"containers\": [{{\"name\": \"wait\", \"$patch\": \"delete\"}}]}})")


def control_pods(docs):
    """Every control pod template asks CONTROL_EXEC_CPU at most for Argo's init and wait."""
    crons = {d["metadata"]["name"]: d for d in docs if d.get("kind") == "CronWorkflow"}
    for name, wanted in CONTROL_PODS.items():
        cron = crons.get(name)
        if cron is None:
            continue
        templates = {t.get("name"): t for t in cron["spec"].get("workflowSpec", {}).get("templates") or []}
        for tname in wanted:
            t = templates.get(tname)
            if t is None:
                fail(f"CronWorkflow/{name}: has no template {tname} (update CONTROL_PODS if it was renamed)")
                continue
            for ctr, cpu in exec_cpu(t.get("podSpecPatch"), f"{name}/{tname}").items():
                if cpu is None or cpu > CONTROL_EXEC_CPU:
                    fail(f"{name}/{tname}: podSpecPatch does not set Argo's {ctr} container to request at most"
                         f" {CONTROL_EXEC_CPU * 1000:g}m CPU, so each control pod asks the controller's executor default")


# The locks a repo can have a share of (limits.yaml, "Shares"), and what a run
# whose share has no key fails. <lock>.<owner.name> is the share of each repo
# <lock>-shares lists, <lock>.default the rest's. A share is taken beside its
# lock, never instead of it, so it adds no pod.
SHARED = {"route": "routed checks", "sandbox": "sandbox checks"}
# Where <lock>.default may be empty: then the rest take no share.
NO_DEFAULT = ("sandbox",)
PARAM_LABEL = "workflows.argoproj.io/configmap-type"


def share_of(key):
    """The lock KEY is a share of ("route.{{...}}" is route's); None for any other key."""
    lock, dot, name = str(key).partition(".")
    return lock if dot and lock in SHARED and "{{" in name else None


def check_shares(data, lock):
    """Every share key of LOCK a run can pick exists, and none is above LOCK."""
    try:
        whole = int(str(data.get(lock, "0")))
    except ValueError:
        return  # reported with the slots
    names = ["default"] + [r.replace("/", ".") for r in str(data.get(f"{lock}-shares") or "").split()]
    for name in names:
        key = f"{lock}.{name}"
        raw = data.get(key)
        if name == "default" and lock in NO_DEFAULT and not raw:
            continue
        if raw is None:
            fail(f"ci-limits {key}: missing, so a run whose share is {name} fails its {SHARED[lock]}")
            continue
        try:
            n = int(str(raw))
        except ValueError:
            fail(f"ci-limits {key}: {raw!r} is not a number")
            continue
        if n < 1 or n > whole:
            fail(f"ci-limits {key}: {n} is not between 1 and {lock} ({whole})")


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    limits = next((d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == "ci-limits"), None)
    quota = next((d for d in docs if d.get("kind") == "ResourceQuota" and d["metadata"]["name"] == "argo-ci"), None)
    if limits is None or quota is None:
        print("no ci-limits or no argo-ci ResourceQuota in this case")
        return 0
    ns = limits["metadata"].get("namespace")
    data = limits.get("data") or {}

    shared = set()
    for d in docs:
        if d.get("kind") in ("WorkflowTemplate", "CronWorkflow", "Workflow"):
            for where, key in semaphores(d.get("spec"), f"{d['kind']}/{d['metadata']['name']}"):
                if share_of(key):
                    shared.add(share_of(key))
                elif key not in SLOTS:
                    fail(f"{where}: semaphore ci-limits/{key} is not counted in the pod budget (add it to SLOTS)")
    for lock in sorted(shared):
        check_shares(data, lock)
    if shared:
        # create-vm-run reads route-shares and sandbox-shares as input
        # parameters (valueFrom configMapKeyRef); Argo reads such a ConfigMap
        # only when it carries this label, else every repo falls into
        # route.default and none has a sandbox share.
        labels = limits["metadata"].get("labels") or {}
        if labels.get(PARAM_LABEL) != "Parameter":
            fail(f"ci-limits: lacks label {PARAM_LABEL}: Parameter, so Argo can't read route-shares"
                 " and sandbox-shares: every repo shares route.default and none has a sandbox share")

    router = next((d for d in docs if d.get("kind") == "WorkflowTemplate" and d["metadata"]["name"] == "pull-lane-router"), None)
    if router is not None:
        route = next((t for t in router["spec"].get("templates") or [] if t.get("name") == "route"), None)
        if route is None or "route" not in {k for _, k in semaphores(route, "")}:
            fail("pull-lane-router/route: takes no ci-limits route slot, so route pods have no cap")
        if route is not None:
            for ctr, cpu in exec_cpu(route.get("podSpecPatch"), "pull-lane-router/route").items():
                if cpu is None or cpu > ROUTE_EXEC_CPU:
                    fail(f"pull-lane-router/route: podSpecPatch does not set Argo's {ctr} container to request at most"
                         f" {ROUTE_EXEC_CPU * 1000:g}m CPU, so each route pod asks the controller's executor request")

    check_runs(docs)
    control_pods(docs)

    slots = {}
    for key in SLOTS:
        try:
            slots[key] = int(str(data.get(key, "0")))
        except ValueError:
            fail(f"ci-limits {key}: {data.get(key)!r} is not a number")
    standing = 0
    for d in docs:
        if d["metadata"].get("namespace") != ns:
            continue
        kind = d.get("kind")
        if kind in ("Deployment", "StatefulSet"):
            standing += int(d["spec"].get("replicas", 1))
        elif kind == "Cluster" and str(d.get("apiVersion", "")).startswith("postgresql.cnpg.io/"):
            standing += int(d["spec"].get("instances", 1))
    route_slots = slots.get("route", 0)
    floor = max((v for k, v in slots.items() if k != "route"), default=0) + 1
    need = standing + route_slots + floor
    raw = (quota["spec"].get("hard") or {}).get("pods")
    try:
        pods = int(str(raw))
    except ValueError:
        fail(f"ResourceQuota argo-ci pods {raw!r} is not a number")
        pods = None
    if pods is not None and pods < need:
        fail(f"ResourceQuota argo-ci pods {pods} < {need}: {standing} standing pods + route {route_slots}"
             f" + {floor} for other work (the biggest other slot, {', '.join(f'{k} {v}' for k, v in slots.items() if k != 'route')}, plus one)")
    print(f"pods {pods}, need {need} (standing {standing}, route {route_slots}, other {floor}), {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
