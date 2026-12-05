"""Pods before the first claim (CI speed 24, #969): a commit whose Checks
all go to a Pull Lane host (Sandbox or VM, none plain) makes at most
MAX_PODS pods, one after another, from its repo-ci run starting to the
router's route pod offering the first Check, and no PersistentVolumeClaim.

Before #969 that chain was a run volume, clone, pending, vm-priority,
create-vm-run, the vm run's own pending and then route: six serial pods,
each with its scheduling and start-up time, before pull-host-1 saw any work.

Walked from the render, the way Argo would for such a commit:
  - repo-ci's `ci` DAG: each task's pods, leaving out the plain checks
    (their list is empty for such a commit);
  - the vm run's `vm-checks` steps up to the routed checks, leaving out a
    step whose `when` reads pending-posted when repo-ci's create-vm-run
    hands that over as "1";
  - routed-check's steps up to and including the router's route, through
    routed-offer, the steps template that holds it.
Neither repo-ci nor repo-ci-vm may hold a volumeClaimTemplate or a
PersistentVolumeClaim volume. With no router in the render (Pull Lane
off), only the volumes are checked.
"""
import os
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)

MAX_PODS = 4
POD_KINDS = ("script", "container", "resource", "data", "containerSet")
problems = []


def fail(msg):
    problems.append(msg)
    print(f"FAIL {msg}")


def has_pvc(node):
    if isinstance(node, dict):
        if node.get("volumeClaimTemplates") or "persistentVolumeClaim" in node:
            return True
        if node.get("kind") == "PersistentVolumeClaim":
            return True
        return any(has_pvc(v) for v in node.values())
    if isinstance(node, list):
        return any(has_pvc(v) for v in node)
    return isinstance(node, str) and "kind: PersistentVolumeClaim" in node


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    wts = {d["metadata"]["name"]: d for d in docs if d.get("kind") == "WorkflowTemplate"}
    if "repo-ci" not in wts or "repo-ci-vm" not in wts:
        print("no repo-ci or repo-ci-vm in this case")
        return 0
    for name in ("repo-ci", "repo-ci-vm"):
        if has_pvc(wts[name].get("spec")):
            fail(f"{name}: makes a PersistentVolumeClaim (volumeClaimTemplates or a claim volume);"
                 " a run waits for it to bind before its first pod")

    def tmpl(wt, name):
        return next((t for t in wts[wt]["spec"].get("templates") or [] if t.get("name") == name), None)

    def resolve(wt, step):
        ref = step.get("templateRef")
        if ref:
            return ref["name"], tmpl(ref["name"], ref["template"]) if ref["name"] in wts else None
        return wt, tmpl(wt, step.get("template"))

    def pods(wt, t, where):
        """Pods a template makes, run through whole (steps and dag summed)."""
        if t is None:
            fail(f"{where}: template not found")
            return 0
        if any(k in t for k in POD_KINDS):
            return 1
        n = 0
        for group in t.get("steps") or []:
            for s in group:
                w, st = resolve(wt, s)
                n += pods(w, st, f"{where}/{s['name']}")
        for task in (t.get("dag") or {}).get("tasks") or []:
            w, st = resolve(wt, task)
            n += pods(w, st, f"{where}/{task['name']}")
        return n

    router = "pull-lane-router" in wts
    chain = []
    # repo-ci: the ci DAG, minus the plain checks.
    ci = tmpl("repo-ci", wts["repo-ci"]["spec"]["entrypoint"])
    for task in (ci.get("dag") or {}).get("tasks") or []:
        w, t = resolve("repo-ci", task)
        if t is not None and t.get("name") == "plain-checks":
            continue
        chain += [f"repo-ci/{task['name']}"] * pods(w, t, f"repo-ci/{task['name']}")
    # What create-vm-run hands the vm run.
    create = tmpl("repo-ci", "create-vm-run")
    text = ((create or {}).get("script") or {}).get("source") or ((create or {}).get("resource") or {}).get("manifest") or ""
    after = text.split("name: pending-posted", 1)[1].lstrip() if "name: pending-posted" in text else ""
    posted = after.startswith('value: "1"')
    # repo-ci-vm: vm-checks up to the routed checks.
    vm = tmpl("repo-ci-vm", wts["repo-ci-vm"]["spec"]["entrypoint"])
    reached = False
    for group in vm.get("steps") or []:
        if any(s.get("template") == "routed-checks" for s in group):
            reached = True
            break
        for s in group:
            if s.get("withParam"):
                continue  # the Checks themselves, in their own Lanes
            if posted and "pending-posted" in str(s.get("when", "")):
                continue
            w, t = resolve("repo-ci-vm", s)
            chain += [f"repo-ci-vm/{s['name']}"] * pods(w, t, f"repo-ci-vm/{s['name']}")
    if not reached:
        fail("repo-ci-vm: vm-checks never reaches routed-checks")
    if router:

        def to_route(wt, t, where, seen=frozenset()):
            """Walks t's steps up to the router's route, through a steps
            template that holds it (routed-offer); True once it is reached.
            A template that calls itself again (a retry after a missed claim)
            is not walked twice: those pods come after a claim was tried."""
            seen = seen | {(wt, (t or {}).get("name"))}
            for group in (t or {}).get("steps") or []:
                for s in group:
                    ref = s.get("templateRef") or {}
                    if ref.get("name") == "pull-lane-router" and ref.get("template") == "route":
                        chain.append("pull-lane-router/route")
                        return True
                    w, st = resolve(wt, s)
                    if st is not None and "steps" in st:
                        if (w, st.get("name")) in seen:
                            continue
                        # Its steps' pods are added as it is walked.
                        if to_route(w, st, f"{where}/{s['name']}", seen):
                            return True
                        continue
                    chain.extend([f"{where}/{s['name']}"] * pods(w, st, f"{where}/{s['name']}"))
            return False

        if not to_route("repo-ci-vm", tmpl("repo-ci-vm", "routed-check"), "routed-check"):
            fail("repo-ci-vm: routed-check never reaches pull-lane-router/route")
        elif len(chain) > MAX_PODS:
            fail(f"{len(chain)} pods before the first claim, more than {MAX_PODS}: {', '.join(chain)}")
        elif not problems:
            print(f"{len(chain)} pods before the first claim, no PersistentVolumeClaim: {', '.join(chain)}")
    elif not problems:
        print("Pull Lane off: no PersistentVolumeClaim; no route to count to")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
