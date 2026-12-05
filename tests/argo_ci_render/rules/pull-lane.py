"""Pull Lane: a Pull Agent's Jobs have the shape it expects, and its token
can do no more than find and complete them.

The Pull Lane is on when the render has WorkflowTemplate pull-job or
ServiceAccount pull-agent. Then:
  - pull-job has two suspend steps, `claim` (supplied output `agent`) and
    `report` (supplied output `result`), in that order, no pod-running
    template, and a deadline so an unclaimed Job ends;
  - pull-agent's Role is in the Install's namespace and allows only
    get, list, update and patch on workflows (no create, delete, wildcard,
    Secret, pod or log), and only pull-agent is bound to it;
  - its token Secret belongs to pull-agent and holds no data in git;
  - no ClusterRoleBinding, and no binding to another Role, gives pull-agent more;
  - the guard pull-agent-only-completes-jobs (a ValidatingAdmissionPolicy and its
    Deny binding) is there, so the Role's update can't reach a repo-ci run.
  - the router's Role ci-router allows only create, get, list, patch and
    delete on workflows and create and patch on their task results, and only
    ci-router is bound to it.
Off, nothing is checked.
"""
import os
import subprocess
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)
VERBS = {"get", "list", "update", "patch"}
# The router makes, reads, marks and deletes its own Job, and lists the lane's
# claimed Jobs to tell a busy Agent from a gone one (#1271). Never Secrets.
# RBAC can't hold list to a label selector or to metadata: the router asks
# for only those, but its token can list every Workflow in the namespace.
# get could already read any Workflow by name, so the new reach is listing
# names. No watch.
ROUTER_RIGHTS = {"workflows": {"create", "get", "list", "patch", "delete"}, "workflowtaskresults": {"create", "patch"}}


def check_job_names(tpl):
    """The router names its Job for its pod; a Workflow name is at most 63
    characters, so run the router's own naming lines on long pod names."""
    for t in tpl["spec"]["templates"]:
        src = t.get("script", {}).get("source", "") or t.get("container", {}).get("source", "")
        if "# job-name begin" not in src:
            continue
        block = src.split("# job-name begin")[1].split("# job-name end")[0]
        pods = {}
        for repo in ("a", "owner-pull-host-runner", "r" * 60, "x" * 63):
            pod = f"ci-{repo}-d2531b034365-vm-route-1622866755"[:63]
            pods[pod] = None
        pods["ci-owner-pull-host-runner-d2531b034365-vm-route-1622866755"] = None
        pods["ci-owner-pull-host-runner-d2531b034365-vm-route-1622866756"] = None
        seen = {}
        for pod in pods:
            job = subprocess.run(["sh", "-c", block + '\nprintf %s "$JOB"'], env={"POD": pod, "PATH": os.environ["PATH"]},
                                 capture_output=True, text=True).stdout
            if not job.endswith("-job") or not 0 < len(job) <= 63:
                return f"pull-lane-router: Job name {job!r} for pod {pod!r} is not 1 to 63 characters ending -job"
            if job in seen:
                return f"pull-lane-router: pods {pod!r} and {seen[job]!r} get the same Job name {job!r}"
            seen[job] = pod
        return None
    return "pull-lane-router: no '# job-name begin' block found"


def check_base_sha(tpl):
    """The Job's CI_BASE_SHA (#974): the router passes the PR's base only when
    it is a full commit id, so a branch push or a bad value gives the Check
    none and the secret scans read the full history."""
    for t in tpl["spec"]["templates"]:
        src = t.get("script", {}).get("source", "") or t.get("container", {}).get("source", "")
        if "# base-sha begin" not in src:
            continue
        if "{CI_BASE_SHA: $base}" not in src:
            return "pull-lane-router: the Job's env does not carry CI_BASE_SHA"
        block = src.split("# base-sha begin")[1].split("# base-sha end")[0]
        good = "0123456789abcdef" * 2 + "01234567"
        for base, want in ((good, good), ("", ""), (good[:39], ""), (good.upper(), ""), (good[:39] + " ", ""),
                           ("$(id)" + good[:35], "")):
            got = subprocess.run(["sh", "-c", block + '\nprintf %s "$base_sha"'], env={"BASE": base, "PATH": os.environ["PATH"]},
                                 capture_output=True, text=True).stdout
            if got != want:
                return f"pull-lane-router: BASE {base!r} gives CI_BASE_SHA {got!r}, want {want!r}"
        return None
    return "pull-lane-router: no '# base-sha begin' block found"


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    failures = 0

    def fail(msg):
        nonlocal failures
        failures += 1
        print(f"FAIL {msg}")

    def named(kind, name):
        return [d for d in docs if d.get("kind") == kind and d["metadata"]["name"] == name]

    jobs, sas = named("WorkflowTemplate", "pull-job"), named("ServiceAccount", "pull-agent")
    if not jobs and not sas:
        print("Pull Lane off: nothing to check")
        return 0
    if not jobs or not sas:
        fail("the Pull Lane needs both WorkflowTemplate pull-job and ServiceAccount pull-agent")
        return 1

    spec = jobs[0]["spec"]
    templates = {t["name"]: t for t in spec.get("templates", [])}
    if not spec.get("activeDeadlineSeconds"):
        fail("pull-job: no activeDeadlineSeconds, so an unclaimed Job would wait forever")
    steps = [s["name"] for group in templates.get(spec.get("entrypoint"), {}).get("steps", []) for s in group]
    if steps != ["claim", "report"]:
        fail(f"pull-job: entrypoint steps are {steps}, want ['claim', 'report']")
    for step, output in (("claim", "agent"), ("report", "result")):
        t = templates.get(step, {})
        if "suspend" not in t:
            fail(f"pull-job: template {step} is not a suspend step")
        params = {p["name"]: p for p in (t.get("outputs") or {}).get("parameters", [])}
        if "supplied" not in (params.get(output) or {}).get("valueFrom", {}):
            fail(f"pull-job: {step} has no supplied output parameter {output}")
    for t in templates.values():
        if set(t) & {"container", "script", "resource", "dag", "containerSet", "plugin"}:
            fail(f"pull-job: template {t['name']} does more than suspend; a Job runs on the host, not here")

    namespace = sas[0]["metadata"].get("namespace")
    roles = [r for r in named("Role", "pull-agent")]
    if len(roles) != 1:
        fail("exactly one Role pull-agent is expected")
    for role in roles:
        if role["metadata"].get("namespace") != namespace:
            fail("Role pull-agent is not in the ServiceAccount's namespace")
        for rule in role.get("rules", []):
            if rule.get("apiGroups") != ["argoproj.io"] or rule.get("resources") != ["workflows"]:
                fail(f"Role pull-agent grants more than workflows: {rule}")
            if not set(rule.get("verbs", [])) <= VERBS:
                fail(f"Role pull-agent verbs {sorted(rule.get('verbs', []))} go past {sorted(VERBS)}")
    for kind in ("RoleBinding", "ClusterRoleBinding"):
        for b in docs:
            if b.get("kind") != kind:
                continue
            for s in b.get("subjects", []):
                if s.get("kind") == "ServiceAccount" and s.get("name") == "pull-agent":
                    if kind == "ClusterRoleBinding" or b["roleRef"]["name"] != "pull-agent":
                        fail(f"{kind} {b['metadata']['name']} gives pull-agent more than its own Role")
    for b in named("RoleBinding", "pull-agent"):
        if [s.get("name") for s in b.get("subjects", [])] != ["pull-agent"]:
            fail("RoleBinding pull-agent binds someone besides pull-agent")
    tokens = named("Secret", "pull-agent.service-account-token")
    if len(tokens) != 1:
        fail("exactly one Secret pull-agent.service-account-token is expected")
    for s in tokens:
        if s.get("type") != "kubernetes.io/service-account-token" or s["metadata"].get("annotations", {}).get("kubernetes.io/service-account.name") != "pull-agent":
            fail("the token Secret is not pull-agent's service-account token")
        if s.get("data") or s.get("stringData"):
            fail("the token Secret holds data in git; Kubernetes fills it in")

    vap = named("ValidatingAdmissionPolicy", "pull-agent-only-completes-jobs")
    binding = named("ValidatingAdmissionPolicyBinding", "pull-agent-only-completes-jobs")
    if len(vap) != 1 or len(binding) != 1:
        fail("the guard pull-agent-only-completes-jobs (policy and binding) is missing")
    elif "Deny" not in binding[0]["spec"].get("validationActions", []):
        fail("the guard pull-agent-only-completes-jobs does not Deny")
    elif f"system:serviceaccount:{namespace}:pull-agent" not in vap[0]["spec"]["matchConditions"][0]["expression"]:
        fail("the guard pull-agent-only-completes-jobs does not match the pull-agent login")

    routers = named("ServiceAccount", "ci-router")
    if not routers:
        fail("the router's ServiceAccount ci-router is missing")
    else:
        roles = named("Role", "ci-router")
        if len(roles) != 1 or roles[0]["metadata"].get("namespace") != namespace:
            fail("exactly one Role ci-router, in the Install's namespace, is expected")
        for role in roles:
            for rule in role.get("rules", []):
                res = rule.get("resources", [])
                if rule.get("apiGroups") != ["argoproj.io"] or len(res) != 1 or res[0] not in ROUTER_RIGHTS:
                    fail(f"Role ci-router grants more than workflows and their task results: {rule}")
                elif not set(rule.get("verbs", [])) <= ROUTER_RIGHTS[res[0]]:
                    fail(f"Role ci-router verbs {sorted(rule.get('verbs', []))} on {res[0]} go past {sorted(ROUTER_RIGHTS[res[0]])}")
        for b in docs:
            if b.get("kind") not in ("RoleBinding", "ClusterRoleBinding"):
                continue
            if any(s.get("kind") == "ServiceAccount" and s.get("name") == "ci-router" for s in b.get("subjects", [])):
                if b["kind"] == "ClusterRoleBinding" or b["roleRef"]["name"] != "ci-router":
                    fail(f"{b['kind']} {b['metadata']['name']} gives ci-router more than its own Role")
        for b in named("RoleBinding", "ci-router"):
            if [s.get("name") for s in b.get("subjects", [])] != ["ci-router"]:
                fail("RoleBinding ci-router binds someone besides ci-router")
        vap = named("ValidatingAdmissionPolicy", "ci-router-only-submits-jobs")
        binding = named("ValidatingAdmissionPolicyBinding", "ci-router-only-submits-jobs")
        if len(vap) != 1 or len(binding) != 1:
            fail("the guard ci-router-only-submits-jobs (policy and binding) is missing")
        elif "Deny" not in binding[0]["spec"].get("validationActions", []):
            fail("the guard ci-router-only-submits-jobs does not Deny")
        elif f"system:serviceaccount:{namespace}:ci-router" not in vap[0]["spec"]["matchConditions"][0]["expression"]:
            fail("the guard ci-router-only-submits-jobs does not match the ci-router login")
        tpl = named("WorkflowTemplate", "pull-lane-router")
        if len(tpl) != 1:
            fail("WorkflowTemplate pull-lane-router is missing")
        for t in (tpl[0]["spec"]["templates"] if tpl else []):
            if t.get("serviceAccountName") != "ci-router":
                fail(f"pull-lane-router: template {t['name']} does not run as ci-router")
        fail_name = check_job_names(tpl[0]) if tpl else None
        if fail_name:
            fail(fail_name)
        fail_base = check_base_sha(tpl[0]) if tpl else None
        if fail_base:
            fail(fail_base)

    if not failures:
        print("pull-job has claim and report; pull-agent can only list, read and update Workflows in its namespace; ci-router only makes, marks claimed, lists and deletes pull-job Workflows")
    return 1 if failures else 0


sys.exit(main())
