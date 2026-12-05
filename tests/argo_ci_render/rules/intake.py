"""Intake: remote hosts can push metrics and logs, and the push token can
read nothing.

The Intake is on when the case renders a Deployment ci-intake (the Engine's
components/intake). Then, in the namespace the Overlay names (intake-namespace
in expect.yaml, if it says):
  - the nginx.conf it runs serves exactly two push paths, /api/v1/write and
    /loki/api/v1/push, each refusing a request without the push token (401)
    and any method but POST (403) before it forwards anything, and answers
    404 to every other path. Each forwards to the one store URL the Overlay
    names (intake-metrics-url, intake-logs-url) and drops the Authorization
    header; nothing else is forwarded. Requests are tried against that
    config, token or no token: only a POST to a push path with the token
    gets through, and no GET, query or other path does;
  - the pod reloads nginx when the token Secret changes, so a token made
    after the pod started, or rotated, is accepted;
  - the token comes from the Secret the Overlay names (intake-token-secret),
    optional, so a missing Secret refuses every push instead of stopping the
    pod; no Secret with data is rendered in the namespace, so the token is
    never in git;
  - the pod runs with no API token, as a ServiceAccount no Role or
    ClusterRole is bound to, non-root, with a read-only root and no extra
    capabilities, and mounts nothing but its config, the token Secret and
    an emptyDir;
  - an HTTPRoute for the host (intake-host) on the Gateway
    (intake-gateway, intake-gateway-namespace) sends only those two paths,
    exactly, to the Service.
With the Intake off nothing here is checked.
"""
import os
import re
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)
PUSH = {"/api/v1/write": "intake-metrics-url", "/loki/api/v1/push": "intake-logs-url"}
failures = 0


def fail(msg):
    global failures
    failures += 1
    print(f"FAIL {msg}")


def block(text, start):
    """The text between the { that opens at or after start and its match."""
    i = text.index("{", start)
    depth = 0
    for j in range(i, len(text)):
        depth += {"{": 1, "}": -1}.get(text[j], 0)
        if depth == 0:
            return text[i + 1:j], j + 1
    raise ValueError("unbalanced braces")


def locations(conf):
    """[(modifier, path, body)] for every location in the server."""
    out, pos = [], 0
    for m in re.finditer(r"\blocation\s+(=\s+|~\*?\s+|\^~\s+)?(\S+)\s*\{", conf):
        if m.start() < pos:
            continue
        body, pos = block(conf, m.start())
        out.append(((m.group(1) or "").strip(), m.group(2), body))
    return out


def request(conf, token_ok, method, path):
    """What the config does with a request: ('refused', status), ('forward',
    url) or ('answer', status). nginx's own order: the exact location if
    there is one, else the longest prefix; in it the rewrite-phase if,
    then limit_except."""
    locs = locations(conf)
    exact = [l for l in locs if l[0] == "=" and l[1] == path]
    prefix = sorted((l for l in locs if l[0] == "" and path.startswith(l[1])), key=lambda l: -len(l[1]))
    loc = (exact or prefix or [None])[0]
    if loc is None:
        return "answer", 404
    body = loc[2]
    check = re.search(r"if\s*\(\s*\$intake_push_ok\s*=\s*0\s*\)\s*\{\s*return\s+(\d+)\s*;\s*\}", body)
    if check and not token_ok:
        return "refused", int(check.group(1))
    m = re.search(r"limit_except\s+([^{]+)\{\s*deny\s+all\s*;\s*\}", body)
    if m and method not in m.group(1).split() + (["HEAD"] if "GET" in m.group(1).split() else []):
        return "refused", 403
    ret = re.search(r"\breturn\s+(\d+)", re.sub(r"if\s*\([^)]*\)\s*\{[^}]*\}", "", body))
    if ret:
        return "answer", int(ret.group(1))
    p = re.search(r"proxy_pass\s+(\S+);", body)
    return ("forward", p.group(1)) if p else ("answer", 200)


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    expect = (yaml.safe_load(open(os.environ["EXPECT"])) or {}) if os.environ.get("EXPECT") else {}

    def find(kind, name=None):
        return [d for d in docs if d.get("kind") == kind and name in (None, d["metadata"].get("name"))]

    deploy = next(iter(find("Deployment", "ci-intake")), None)
    if deploy is None:
        print("no Intake: nothing to check")
        return 0
    ns = deploy["metadata"]["namespace"]
    if expect.get("intake-namespace") and ns != expect["intake-namespace"]:
        fail(f"the Intake runs in namespace {ns!r}, not {expect['intake-namespace']!r}")
    for d in docs:
        if (d.get("metadata") or {}).get("namespace") == ns and d.get("kind") == "Secret" \
                and (d.get("data") or d.get("stringData")):
            fail(f"Secret {ns}/{d['metadata']['name']} holds data in git: the token must come from outside")
    if not any(d.get("kind") == "Namespace" and d["metadata"]["name"] == ns for d in docs):
        fail(f"no Namespace {ns}")

    # nginx.conf
    cm_name = next((v["configMap"]["name"] for v in deploy["spec"]["template"]["spec"].get("volumes", [])
                    if v.get("name") == "nginx" and "configMap" in v), None)
    cm = next((d for d in find("ConfigMap", cm_name) if d["metadata"].get("namespace") == ns), None)
    conf = ((cm or {}).get("data") or {}).get("nginx.conf")
    if not conf:
        fail("the Intake's pod mounts no ConfigMap holding nginx.conf")
        return 1
    conf = "\n".join(l.split("#", 1)[0] for l in conf.splitlines())
    locs = locations(conf)
    paths = sorted(l[1] for l in locs if l[0] == "=" and l[1] != "/healthz")
    if paths != sorted(PUSH):
        fail(f"the Intake serves exact paths {paths}, not just {sorted(PUSH)}")
    for mod, path, body in locs:
        if path in PUSH:
            want = expect.get(PUSH[path])
            urls = re.findall(r"proxy_pass\s+(\S+);", body)
            if len(urls) != 1 or (want and urls[0] != want):
                fail(f"{path} forwards to {urls}, not just {want}")
            if not re.search(r"proxy_set_header\s+Authorization\s+\"\"\s*;", body):
                fail(f"{path} passes the push token on to the store (no proxy_set_header Authorization \"\")")
        elif "proxy_pass" in body:
            fail(f"location {path} forwards requests: only the push paths may")
    if not any(m == "" and p == "/" and re.search(r"return\s+404\s*;", b) for m, p, b in locs):
        fail("the Intake does not answer 404 to every other path (location / { return 404; })")
    if not re.search(r"map\s+\$http_authorization\s+\$intake_push_ok\s*\{\s*default\s+0\s*;", conf):
        fail("the push token check does not default to refusing (map ... default 0)")
    if len(re.findall(r"proxy_pass", conf)) != 2:
        fail("the config forwards somewhere besides the two stores")
    if re.search(r"\b(allow|auth_basic\s+off|satisfy\s+any)\b", conf):
        fail("the config has an allow, auth_basic off or satisfy any, which can let a request skip the token")

    # What a request gets. Only a POST to a push path with the token is
    # forwarded; a token never reads.
    tried = 0
    for path in list(PUSH) + ["/", "/api/v1/query", "/api/v1/query_range", "/api/v1/series", "/api/v1/labels",
                              "/api/v1/status/config", "/api/v1/admin/tsdb/delete_series", "/federate",
                              "/loki/api/v1/query", "/loki/api/v1/query_range", "/loki/api/v1/tail",
                              "/loki/api/v1/delete", "/loki/api/v1/push/", "/api/v1/write/x", "//api/v1/query"]:
        for method in ("GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"):
            for token in (True, False):
                got = request(conf, token, method, path)
                tried += 1
                forwards = got[0] == "forward"
                should = path in PUSH and method == "POST" and token
                if forwards != should:
                    fail(f"{method} {path} {'with' if token else 'without'} the token: {got}, "
                         f"{'should' if should else 'must not'} be forwarded")
                if path in PUSH and not token and got != ("refused", 401):
                    fail(f"{method} {path} without the token is {got}, not refused with 401")
                if path in PUSH and token and method != "POST" and got != ("refused", 403):
                    fail(f"{method} {path} with the token is {got}, not refused with 403")
                if forwards and got[1] != expect.get(PUSH[path]) and expect.get(PUSH[path]):
                    fail(f"{path} goes to {got[1]}, not {expect[PUSH[path]]}")

    # The pod and its identity.
    spec = deploy["spec"]["template"]["spec"]
    sa = spec.get("serviceAccountName", "default")
    if spec.get("automountServiceAccountToken") is not False:
        fail("the Intake's pod mounts an API token (automountServiceAccountToken is not false)")
    if not any(d["metadata"]["name"] == sa and d["metadata"].get("namespace") == ns
               and d.get("automountServiceAccountToken") is False for d in find("ServiceAccount")):
        fail(f"no ServiceAccount {sa} with automountServiceAccountToken false in {ns}")
    for b in find("RoleBinding") + find("ClusterRoleBinding"):
        for s in b.get("subjects") or []:
            if s.get("kind") == "ServiceAccount" and s.get("name") == sa and s.get("namespace") == ns:
                fail(f"{b['kind']} {b['metadata']['name']} gives the Intake's ServiceAccount a role")
            if s.get("kind") == "Group" and s.get("name", "").startswith("system:serviceaccounts") \
                    and s.get("name") in ("system:serviceaccounts", f"system:serviceaccounts:{ns}"):
                fail(f"{b['kind']} {b['metadata']['name']} gives every ServiceAccount (the Intake's too) a role")
    pod_sc = spec.get("securityContext") or {}
    for c in spec["containers"]:
        sc = c.get("securityContext") or {}
        if not (pod_sc.get("runAsNonRoot") or sc.get("runAsNonRoot")):
            fail(f"container {c['name']} may run as root")
        if sc.get("readOnlyRootFilesystem") is not True:
            fail(f"container {c['name']} has a writable root filesystem")
        if sc.get("privileged") or sc.get("allowPrivilegeEscalation") is not False:
            fail(f"container {c['name']} is privileged or may escalate")
        if (sc.get("capabilities") or {}).get("drop") != ["ALL"]:
            fail(f"container {c['name']} keeps capabilities (drop must be [ALL])")
    # nginx reads the token only when it loads its config: the pod has to
    # reload it when the Secret changes, or a token made after the pod
    # started (or rotated) is never accepted.
    script = " ".join(str(a) for c in spec["containers"] for a in (c.get("args") or []))
    if "nginx -s reload" not in script or "/etc/intake/token" not in script:
        fail("the Intake does not reload nginx when the token Secret changes (nginx -s reload)")
    secret = expect.get("intake-token-secret")
    for v in spec.get("volumes", []):
        if "secret" in v:
            s = v["secret"]
            if secret and s.get("secretName") != secret:
                fail(f"the pod mounts Secret {s.get('secretName')!r}, not the token's {secret!r}")
            if s.get("optional") is not True:
                fail("the token Secret is not optional: a missing Secret would stop the pod instead of refusing pushes")
        elif not ({"configMap", "emptyDir"} & set(v)):
            fail(f"volume {v['name']} is neither the config, the token nor scratch space")
    if spec.get("hostNetwork") or spec.get("hostPID") or spec.get("hostIPC"):
        fail("the Intake's pod shares the host's network, PIDs or IPC")

    # The route.
    svc = next((d for d in find("Service", "ci-intake") if d["metadata"].get("namespace") == ns), None)
    if svc is None:
        fail(f"no Service ci-intake in {ns}")
    routes = [d for d in find("HTTPRoute") if d["metadata"].get("namespace") == ns]
    if len(routes) != 1:
        fail(f"{len(routes)} HTTPRoutes in {ns}, not 1")
    for r in routes:
        rs = r["spec"]
        if expect.get("intake-host") and rs.get("hostnames") != [expect["intake-host"]]:
            fail(f"the route's hostnames are {rs.get('hostnames')}, not {[expect['intake-host']]}")
        gw = [(p.get("name"), p.get("namespace")) for p in rs.get("parentRefs", [])]
        if expect.get("intake-gateway") and gw != [(expect["intake-gateway"], expect.get("intake-gateway-namespace"))]:
            fail(f"the route attaches to {gw}, not the Overlay's gateway")
        matches = [(m["path"].get("type"), m["path"].get("value")) for rule in rs.get("rules", [])
                   for m in rule.get("matches", [])]
        if sorted(matches) != sorted(("Exact", p) for p in PUSH):
            fail(f"the route sends {matches}, not exactly the two push paths")
        for rule in rs.get("rules", []):
            for b in rule.get("backendRefs", []):
                if b.get("name") != "ci-intake" or b.get("namespace") not in (None, ns):
                    fail(f"the route sends traffic to {b}, not Service ci-intake")
            if not rule.get("matches"):
                fail("a route rule has no match, so it would send every path")
    if not failures:
        print(f"Intake in {ns}: {tried} requests tried, only a token-bearing POST to the two push paths "
              "is forwarded; the pod has no API access; the token is never in git")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
