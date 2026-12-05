"""Egress: Sandbox and VM pods, which run a PR's code, reach only DNS, the
API server and the Install's allowlist, and their token can do nothing but
report the step's result.

A Sandbox pod carries argo-ci/lane: sandbox and a VM pod argo-ci/vm: "true".
With Cilium on (some cilium.io object rendered), for each kind of pod:
  - some CiliumNetworkPolicy selects it with egress rules, so Cilium denies
    whatever they don't allow, and one with ingress rules, each of them
    empty ({}), so nothing may connect in;
  - every egress rule that selects it is one of: DNS to kube-dns on port 53
    through Cilium's DNS proxy (rules.dns), the kube-apiserver entity on
    TCP 443 or 6443 only (not the control-plane node's other ports), or
    toFQDNs on TCP 443 by exact name, or by one wildcard label under a name
    of three or more labels. No CIDR, entity, endpoint or wider pattern;
  - if it may reach any name, a DNS rule with rules.dns selects it too,
    without which Cilium never learns the names' addresses.
In every WorkflowTemplate, a template whose pods carry either label runs as
a service account whose Roles grant nothing beyond WorkflowTaskResults.
With Cilium off, only that last check runs.
"""
import os
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)

LANES = {"Sandbox": {"argo-ci/lane": "sandbox"}, "VM": {"argo-ci/vm": "true"}}
DNS = {"io.kubernetes.pod.namespace": "kube-system", "k8s-app": "kube-dns"}
STEP_RESULTS = {("argoproj.io", "workflowtaskresults")}


def selects(selector, labels):
    """Whether a Kubernetes label selector matches a pod with labels."""
    if any(labels.get(k) != v for k, v in (selector.get("matchLabels") or {}).items()):
        return False
    for e in selector.get("matchExpressions") or []:
        key, op, values = e["key"], e["operator"], e.get("values") or []
        has = key in labels
        if not {"In": has and labels[key] in values,
                "NotIn": not has or labels[key] not in values,
                "Exists": has,
                "DoesNotExist": not has}[op]:
            return False
    return True


def rules_of(policy):
    spec = policy.get("spec")
    return ([spec] if spec else []) + list(policy.get("specs") or [])


def ports(rule):
    return {(p.get("port"), p.get("protocol", "TCP")) for tp in rule.get("toPorts") or []
            for p in tp.get("ports") or []}


def dns_proxied(rule):
    return any((tp.get("rules") or {}).get("dns") for tp in rule.get("toPorts") or [])


def named(fqdn):
    """An exact name, or one wildcard label under a fixed name of 3+ labels
    (*.data.mcr.microsoft.com); never "*" or "*.com"."""
    if set(fqdn) == {"matchName"}:
        return True
    pattern = fqdn.get("matchPattern", "") if set(fqdn) == {"matchPattern"} else ""
    rest = pattern[2:]
    return pattern.startswith("*.") and "*" not in rest and rest.count(".") >= 2


def kind_of(rule):
    """What one egress rule allows, or None if it is outside the allowlist."""
    keys = set(rule) - {"toPorts"}
    if keys == {"toEndpoints"} and rule["toEndpoints"] == [{"matchLabels": DNS}] \
            and ports(rule) <= {("53", "UDP"), ("53", "TCP")} and ports(rule):
        return "dns"
    if keys == {"toEntities"} and rule["toEntities"] == ["kube-apiserver"] \
            and ports(rule) and ports(rule) <= {("443", "TCP"), ("6443", "TCP")}:
        return "api"
    if keys == {"toFQDNs"} and rule["toFQDNs"] and all(map(named, rule["toFQDNs"])) \
            and ports(rule) == {("443", "TCP")}:
        return "fqdn"
    return None


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    failures = 0

    def fail(msg):
        nonlocal failures
        failures += 1
        print(f"FAIL {msg}")

    roles = {(d["kind"], d["metadata"]["name"]): d for d in docs if d.get("kind") in ("Role", "ClusterRole")}
    bindings = [d for d in docs if d.get("kind") in ("RoleBinding", "ClusterRoleBinding")]
    lane_templates = []
    for d in docs:
        if d.get("kind") != "WorkflowTemplate":
            continue
        spec = d.get("spec") or {}
        for t in spec.get("templates") or []:
            labels = (t.get("metadata") or {}).get("labels") or {}
            if any(selects({"matchLabels": want}, labels) for want in LANES.values()):
                sa = ((t.get("executor") or {}).get("serviceAccountName") or t.get("serviceAccountName")
                      or spec.get("serviceAccountName") or "default")
                lane_templates.append((f"{d['metadata']['name']}/{t['name']}", sa))
    for where, sa in lane_templates:
        granted = set()
        for b in bindings:
            if not any(s.get("kind") == "ServiceAccount" and s.get("name") == sa for s in b.get("subjects") or []):
                continue
            role = roles.get((b["roleRef"]["kind"], b["roleRef"]["name"]))
            for r in (role or {}).get("rules") or []:
                granted |= {(g, res) for g in r.get("apiGroups") or [""] for res in r.get("resources") or []}
        extra = granted - STEP_RESULTS
        if extra:
            fail(f"{where} runs as {sa}, which may also use "
                 + ", ".join(f"{g or 'core'}/{r}" for g, r in sorted(extra)))
    print(f"{len(lane_templates)} Sandbox or VM templates, their tokens limited to WorkflowTaskResults")

    if not any(str(d.get("apiVersion", "")).startswith("cilium.io/") for d in docs):
        print("Cilium off: no network policy to check")
        return 1 if failures else 0
    policies = [d for d in docs if d.get("kind") == "CiliumNetworkPolicy"]
    for lane, labels in LANES.items():
        mine = [(p["metadata"]["name"], r) for p in policies for r in rules_of(p)
                if selects(r.get("endpointSelector") or {}, labels)]
        if not any(r.get("egress") for _, r in mine):
            fail(f"no policy limits a {lane} pod's egress: it may reach anything")
        if not any(r.get("ingress") for _, r in mine):
            fail(f"no policy limits connections into a {lane} pod")
        for name, r in mine:
            for i in r.get("ingress") or []:
                if i:
                    fail(f"{name} lets something connect into a {lane} pod: {i}")
        kinds, names = set(), set()
        for name, r in mine:
            if r.get("egressDeny"):
                continue
            for e in r.get("egress") or []:
                k = kind_of(e)
                if k is None:
                    fail(f"{name} lets a {lane} pod reach more than DNS, the API server and named hosts: {e}")
                    continue
                kinds.add(k)
                if k == "dns" and dns_proxied(e):
                    kinds.add("dns-proxy")
                if k == "fqdn":
                    names |= {f.get("matchName") or f["matchPattern"] for f in e["toFQDNs"]}
        if names and "dns-proxy" not in kinds:
            fail(f"a {lane} pod may reach named hosts but no DNS rule sends its lookups through Cilium's DNS proxy")
        print(f"{lane} pods: {', '.join(sorted(kinds - {'dns-proxy'})) or 'nothing'}"
              + (f"; {len(names)} hosts: {' '.join(sorted(names))}" if names else ""))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
