"""Sandbox Lane: a Sandbox pod is locked down, and runs only under the
Install's sandbox RuntimeClass, with admission to back it.

Every case:
  - the Engine has a Sandbox template (pod label argo-ci/lane: sandbox);
  - each one gives the Check's own containers no ServiceAccount token
    (automountServiceAccountToken false; only Argo's executor gets one),
    runs non-root, and every container it declares has no privilege
    escalation, drops ALL capabilities and is not privileged;
  - it has no Docker: no dind or docker image, no DOCKER_HOST, no
    docker.sock, and no sidecars of its own (a Check's Services are added
    from its header, through podSpecPatch);
  - its podSpecPatch adds the Check's Services as containers.
The Sandbox Lane is on when ci-limits sandbox-lane is "on". Then:
  - each Sandbox template names the RuntimeClass in its podSpecPatch, the
    expected one if expect.yaml says sandbox-runtime-class;
  - each Sandbox template names a PriorityClass in its podSpecPatch that
    exists, is below the default priority (0), is not the global default
    and never preempts: a VM Check's pod must be able to take node room
    from Sandbox pods, never the other way round;
  - a ValidatingAdmissionPolicy, failing closed, checks every pod created
    and refuses one labelled argo-ci/lane: sandbox without that
    RuntimeClass, and a binding enforces it (Deny) on the namespace.
Off ("lane not available" for each Sandbox Check), each Sandbox template
names PLACEHOLDER, a RuntimeClass no cluster has, so a pod started anyway
(ci-limits sandbox-lane "on" without the component) is refused instead of
running a PR's code on the node's own kernel.
"""
import json
import os
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)
SERVICES = "{{inputs.parameters.services}}"
LABEL = "argo-ci/lane"
# run-sandbox's RuntimeClass until the sandbox-lane component replaces it.
PLACEHOLDER = "argo-ci-no-sandbox-runtime"


def strings(node):
    if isinstance(node, dict):
        for k, v in node.items():
            yield str(k)
            yield from strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from strings(v)
    elif isinstance(node, str):
        yield node


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    expect = (yaml.safe_load(open(os.environ["EXPECT"])) or {}) if os.environ.get("EXPECT") else {}
    failures = 0

    def fail(msg):
        nonlocal failures
        failures += 1
        print(f"FAIL {msg}")

    sandbox = [(d, t) for d in docs if d.get("kind") == "WorkflowTemplate"
               for t in d.get("spec", {}).get("templates", [])
               if ((t.get("metadata") or {}).get("labels") or {}).get(LABEL) == "sandbox"]
    if not sandbox:
        fail(f"no WorkflowTemplate template labels its pod {LABEL}: sandbox")
    runtimes, priorities = set(), set()
    for d, t in sandbox:
        where = f"{d['metadata']['name']}/{t['name']}"
        if t.get("automountServiceAccountToken") is not False:
            fail(f"{where}: the Check's containers get a ServiceAccount token "
                 "(automountServiceAccountToken is not false)")
        if not (t.get("executor") or {}).get("serviceAccountName"):
            fail(f"{where}: no executor ServiceAccount, so Argo can't report the step")
        pod = t.get("securityContext") or {}
        if pod.get("runAsNonRoot") is not True or not pod.get("runAsUser"):
            fail(f"{where}: the pod doesn't run non-root (securityContext {pod})")
        containers = [("main", t.get("container") or t.get("script"))] + \
            [(c.get("name"), c) for c in t.get("initContainers") or []]
        for name, c in containers:
            if not c:
                fail(f"{where}: no container")
                continue
            sc = c.get("securityContext") or {}
            if sc.get("allowPrivilegeEscalation") is not False:
                fail(f"{where}/{name}: privilege escalation is not off")
            if "ALL" not in ((sc.get("capabilities") or {}).get("drop") or []):
                fail(f"{where}/{name}: doesn't drop ALL capabilities")
            if sc.get("privileged"):
                fail(f"{where}/{name}: is privileged")
            if sc.get("runAsUser") == 0:
                fail(f"{where}/{name}: runs as root")
        if t.get("sidecars"):
            fail(f"{where}: has sidecars of its own ({[s.get('name') for s in t['sidecars']]}); "
                 "a Check's Services come from its header")
        text = "\n".join(strings(t)).lower()
        for word in ("dind", "docker_host", "docker.sock", "library/docker"):
            if word in text:
                fail(f"{where}: mentions {word}: the Sandbox Lane has no Docker")
        patch = t.get("podSpecPatch") or ""
        if SERVICES not in patch:
            fail(f"{where}: podSpecPatch doesn't add the Check's Services ({SERVICES})")
        try:
            spec = json.loads(patch.replace(SERVICES, "[]"))
        except ValueError:
            fail(f"{where}: podSpecPatch is not JSON once the Services are filled in: {patch}")
            spec = {}
        runtimes.add(spec.get("runtimeClassName"))
        priorities.add(spec.get("priorityClassName"))

    limits = next((d for d in docs if d.get("kind") == "ConfigMap"
                   and d["metadata"]["name"] == "ci-limits"), {})
    lane_on = (limits.get("data") or {}).get("sandbox-lane") == "on"
    if not lane_on:
        if runtimes and runtimes != {PLACEHOLDER}:
            fail(f"the Sandbox Lane is off, but its pods' RuntimeClasses are {sorted(map(str, runtimes))}, "
                 f"not {PLACEHOLDER!r}")
        print("Sandbox Lane off: each Sandbox Check gets \"lane not available\"")
        return 1 if failures else 0

    if runtimes & {None, PLACEHOLDER} or len(runtimes) != 1:
        fail(f"the Sandbox Lane is on, but its pods' RuntimeClasses are {sorted(map(str, runtimes))}")
        return 1
    runtime = next(iter(runtimes))
    if expect.get("sandbox-runtime-class") and runtime != expect["sandbox-runtime-class"]:
        fail(f"the Sandbox Lane's RuntimeClass is {runtime!r}, not {expect['sandbox-runtime-class']!r}")

    for name in sorted(priorities, key=str):
        pc = next((d for d in docs if d.get("kind") == "PriorityClass"
                   and d["metadata"]["name"] == name), None)
        if not name or pc is None:
            fail(f"the Sandbox Lane is on, but its pods' PriorityClass {name!r} isn't in the build")
        elif pc.get("value", 0) >= 0 or pc.get("globalDefault") or pc.get("preemptionPolicy") != "Never":
            fail(f"PriorityClass {name} must be below 0, not the global default, and preemptionPolicy "
                 "Never, so a VM Check's pod can take room from Sandbox pods, never the reverse")

    for d in docs:
        for t in (d.get("spec", {}).get("templates") or []) if d.get("kind") == "WorkflowTemplate" else []:
            if t.get("name") == "run-vm" and "priorityClassName" in (t.get("podSpecPatch") or ""):
                fail(f"{d['metadata']['name']}/run-vm sets its own priorityClassName; the Sandbox "
                     "Lane's class only works if VM pods keep the default priority")

    needs = f"object.spec.?runtimeClassName.orValue('') == '{runtime}'"
    guards = []
    for p in (d for d in docs if d.get("kind") == "ValidatingAdmissionPolicy"):
        spec = p.get("spec") or {}
        exprs = " ".join(v.get("expression", "") for v in spec.get("validations") or [])
        conds = " ".join(c.get("expression", "") for c in spec.get("matchConditions") or [])
        if needs not in exprs or "sandbox" not in exprs + conds:
            continue
        rules = (spec.get("matchConstraints") or {}).get("resourceRules") or []
        if not any("CREATE" in (r.get("operations") or []) and "pods" in (r.get("resources") or [])
                   for r in rules):
            fail(f"{p['metadata']['name']} doesn't check pods when they are created")
        if spec.get("failurePolicy") != "Fail":
            fail(f"{p['metadata']['name']} doesn't fail closed (failurePolicy {spec.get('failurePolicy')!r})")
        guards.append(p["metadata"]["name"])
    if not guards:
        fail(f"no ValidatingAdmissionPolicy refuses a Sandbox pod without RuntimeClass {runtime!r}")
    for ns in sorted({d["metadata"].get("namespace") for d, _ in sandbox}, key=str):
        bound = [b for b in docs if b.get("kind") == "ValidatingAdmissionPolicyBinding"
                 and (b.get("spec") or {}).get("policyName") in guards
                 and "Deny" in (b["spec"].get("validationActions") or [])
                 and ((b["spec"].get("matchResources") or {}).get("namespaceSelector") or {})
                 .get("matchLabels", {}).get("kubernetes.io/metadata.name") == ns]
        if guards and not bound:
            fail(f"no binding enforces {', '.join(guards)} (Deny) on namespace {ns}")
    if not failures:
        print(f"Sandbox Lane on: RuntimeClass {runtime!r}, guarded by {', '.join(guards)}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
