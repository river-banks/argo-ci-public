"""VM Lane guard: a privileged container only ever comes with the guard that
keeps it inside a VM.

The VM Lane is on when some template runs a privileged container (the VM
Check's Docker, run-vm in repo-ci-vm.yaml) or names a RuntimeClass, leaving
out the Sandbox Lane's (pod label argo-ci/lane: sandbox; rule sandbox-lane).
Then:
  - each template with a privileged container names a RuntimeClass in its
    podSpecPatch (without one, that Docker is root on an ordinary node), the
    expected one if expect.yaml says vm-runtime-class, and dnsConfig
    ndots 1 (the default 5 makes each outside name about 4 queries, and one
    slow answer on a busy node fails the lookup); no other object runs a
    privileged container;
  - a ValidatingAdmissionPolicy, failing closed, checks every pod and debug
    container created, and refuses a privileged container unless the pod
    uses that RuntimeClass, and any host network, PIDs, IPC or files;
  - a binding enforces it (Deny) on the namespace those templates run in;
  - any Kyverno exception for privileged pods is held to that RuntimeClass.
With the VM Lane off nothing runs privileged, and nothing else is checked.
"""
import json
import os
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)


def privileged(node):
    if isinstance(node, dict):
        if (node.get("securityContext") or {}).get("privileged") is True:
            return True
        return any(privileged(v) for v in node.values())
    if isinstance(node, list):
        return any(privileged(v) for v in node)
    return False


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    expect = (yaml.safe_load(open(os.environ["EXPECT"])) or {}) if os.environ.get("EXPECT") else {}
    failures = 0

    def fail(msg):
        nonlocal failures
        failures += 1
        print(f"FAIL {msg}")

    def find(kind):
        return [d for d in docs if d.get("kind") == kind]

    # (WorkflowTemplate, template, its RuntimeClass or None) for each template
    # that runs privileged or names a RuntimeClass.
    lane, runtimes = [], set()
    for d in docs:
        if d.get("kind") != "WorkflowTemplate":
            if privileged(d):
                fail(f"{d.get('kind')} {d['metadata'].get('name')} runs a privileged container outside a VM Check")
            continue
        for t in d.get("spec", {}).get("templates", []):
            if ((t.get("metadata") or {}).get("labels") or {}).get("argo-ci/lane") == "sandbox":
                continue
            runtime = None
            if t.get("podSpecPatch"):
                try:
                    patch = json.loads(t["podSpecPatch"])
                except ValueError:
                    fail(f"{d['metadata']['name']}/{t['name']}: podSpecPatch is not JSON")
                    patch = {}
                runtime = patch.get("runtimeClassName")
                # A VM's lookups go through the pod's resolv.conf: ndots 5
                # makes each outside name about 4 queries, and one slow
                # answer on a busy node fails the lookup.
                options = (patch.get("dnsConfig") or {}).get("options") or []
                if runtime is not None and {"name": "ndots", "value": "1"} not in options:
                    fail(f"{d['metadata']['name']}/{t['name']}: a VM Check's pod needs "
                         "dnsConfig ndots 1 in its podSpecPatch")
            if privileged(t) or runtime is not None:
                lane.append((d, t, runtime))
                runtimes.add(runtime)
    if not lane:
        print("VM Lane off: nothing runs privileged or names a RuntimeClass")
        return 1 if failures else 0
    print("VM Lane on: " + ", ".join(f"{d['metadata']['name']}/{t['name']} (RuntimeClass {r!r})"
                                     for d, t, r in lane))
    for d, t, r in lane:
        if not r:
            fail(f"{d['metadata']['name']}/{t['name']} runs privileged with no RuntimeClass: "
                 "its Docker would be root on an ordinary node")
    if len(runtimes) > 1:
        fail(f"the VM Lane names more than one RuntimeClass: {sorted(map(str, runtimes))}")
    runtime = next(iter(runtimes))
    if runtime and expect.get("vm-runtime-class") and runtime != expect["vm-runtime-class"]:
        fail(f"the VM Lane's RuntimeClass is {runtime!r}, not {expect['vm-runtime-class']!r}")
    namespaces = {d["metadata"].get("namespace") for d, _, _ in lane}

    in_vm = f"object.spec.?runtimeClassName.orValue('') == '{runtime}'"
    guards = []
    for p in find("ValidatingAdmissionPolicy"):
        spec = p.get("spec") or {}
        exprs = [v.get("expression", "") for v in spec.get("validations") or []]
        if not runtime or not any(in_vm in e and "privileged" in e for e in exprs):
            continue
        rules = (spec.get("matchConstraints") or {}).get("resourceRules") or []
        covers = {r for rule in rules if "CREATE" in (rule.get("operations") or [])
                  for r in rule.get("resources") or []}
        if spec.get("failurePolicy") != "Fail":
            fail(f"{p['metadata']['name']} doesn't fail closed (failurePolicy {spec.get('failurePolicy')!r})")
        if not {"pods", "pods/ephemeralcontainers"} <= covers:
            fail(f"{p['metadata']['name']} doesn't check every pod and debug container created")
        if not all(w in " ".join(exprs) for w in ("hostNetwork", "hostPID", "hostIPC", "hostPath")):
            fail(f"{p['metadata']['name']} doesn't refuse the host's network, PIDs, IPC and files")
        guards.append(p["metadata"]["name"])
    if not guards:
        fail(f"no ValidatingAdmissionPolicy keeps privileged containers in RuntimeClass {runtime!r}")
    for ns in sorted(namespaces, key=str):
        bound = [b for b in find("ValidatingAdmissionPolicyBinding")
                 if (b.get("spec") or {}).get("policyName") in guards
                 and "Deny" in (b["spec"].get("validationActions") or [])
                 and ((b["spec"].get("matchResources") or {}).get("namespaceSelector") or {})
                 .get("matchLabels", {}).get("kubernetes.io/metadata.name") == ns]
        if guards and not bound:
            fail(f"no binding enforces {', '.join(guards)} (Deny) on namespace {ns}")

    for e in find("PolicyException"):
        spec = e.get("spec") or {}
        exempts = [x for x in spec.get("exceptions") or [] if "privileged" in x.get("policyName", "")]
        held = any("runtimeClassName" in str(c.get("key")) and c.get("operator") == "Equals"
                   and c.get("value") == runtime for c in (spec.get("conditions") or {}).get("all") or [])
        if exempts and not held:
            fail(f"PolicyException {e['metadata']['name']} lets privileged pods through "
                 f"without holding them to RuntimeClass {runtime!r}")
    if not failures:
        print(f"guarded by {', '.join(guards)} in namespace {', '.join(sorted(map(str, namespaces)))}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
