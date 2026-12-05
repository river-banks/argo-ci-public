"""CEL functions: every CEL expression the case renders calls only functions
the platform cluster's API server has.

The API server refuses a whole ValidatingAdmissionPolicy whose CEL calls a
function it doesn't know, and Argo CD's sync of the app then fails on every
retry: flatten() in argo-ci-release-secrets-only-in-release-pods (#1206) held
the argo-ci app at an old commit on 3 Dec 2026, and every argo-ci change after
it waited.

KNOWN is the CEL environment Kubernetes 1.32 gives a new expression. Its
compatibility version is 1.31, so the libraries added in 1.32 (two-variable
comprehensions: transformList, transformMap) and later (ext.Lists: flatten,
sort, sortBy, distinct, slice, range, first, last) are not in it. It was
listed from k8s.io/apiserver v0.32.0, environment.MustBaseEnvSet(
DefaultCompatibilityVersion(), true).Env(NewExpressions).Functions(), plus
CEL's macros. When the cluster moves to a new Kubernetes minor
(clusters/platform/nodes.yaml), list it again and change KUBERNETES: the
rule fails until the two agree.

Checked: in admission policies (ValidatingAdmissionPolicy,
MutatingAdmissionPolicy), every expression, messageExpression and
valueExpression; in webhook configurations, the matchConditions; in a CRD,
the rules and messageExpressions of x-kubernetes-validations. A function is
a name followed by "(" outside string literals, so a known name called with
the wrong arguments is not caught: the API server's own check is the full one.
"""
import os
import re
import sys
from pathlib import Path

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)

KUBERNETES = "1.32"
KNOWN = set("""
add all allowed asApproximateFloat asInteger bool bytes charAt check cidr compareTo
contains containsCIDR containsIP double duration dyn endsWith error errored exists exists_one
family fieldSelector filter find findAll format format.byte format.date format.datetime
format.dns1035Label format.dns1035LabelPrefix format.dns1123Label format.dns1123LabelPrefix
format.dns1123Subdomain format.dns1123SubdomainPrefix format.labelValue format.named
format.qualifiedName format.uri format.uuid getDate getDayOfMonth getDayOfWeek getDayOfYear
getEscapedPath getFullYear getHost getHostname getHours getMilliseconds getMinutes getMonth getPort
getQuery getScheme getSeconds group has hasValue in indexOf int ip ip.isCanonical isCIDR
isGlobalUnicast isGreaterThan isIP isInteger isLessThan isLinkLocalMulticast isLinkLocalUnicast
isLoopback isQuantity isSorted isURL isUnspecified join labelSelector lastIndexOf lowerAscii map
masked matches max min name namespace optional.none optional.of optional.ofNonZeroValue or orValue
path prefixLength quantity reason replace resource serviceAccount sets.contains sets.equivalent
sets.intersects sign size split startsWith string strings.quote sub subresource substring sum
timestamp trim type uint upperAscii url validate value
""".split())
# A qualified function (format.dns1123Label) is called by its last part too.
KNOWN |= {n.rsplit(".", 1)[1] for n in KNOWN if "." in n}

POLICIES = {"ValidatingAdmissionPolicy", "MutatingAdmissionPolicy"}
WEBHOOKS = {"ValidatingWebhookConfiguration", "MutatingWebhookConfiguration"}
STRING = re.compile(r"""'''.*?'''|\"\"\".*?\"\"\"|'(?:\\.|[^'\\])*'|"(?:\\.|[^"\\])*\"""", re.S)
CALL = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(")


def expressions(node, where, keys):
    """(path, text) for every string under a key in keys, anywhere in node."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k in keys and isinstance(v, str):
                yield f"{where}.{k}", v
            else:
                yield from expressions(v, f"{where}.{k}", keys)
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from expressions(v, f"{where}[{i}]", keys)


def crd_rules(node, where):
    """x-kubernetes-validations rules and messageExpressions in a CRD."""
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "x-kubernetes-validations":
                yield from expressions(v, f"{where}.{k}", {"rule", "messageExpression"})
            else:
                yield from crd_rules(v, f"{where}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from crd_rules(v, f"{where}[{i}]")


def cel(doc):
    kind = doc.get("kind")
    if kind in POLICIES:
        return expressions(doc.get("spec"), "spec", {"expression", "messageExpression", "valueExpression"})
    if kind in WEBHOOKS:
        return ((p, t) for i, w in enumerate(doc.get("webhooks") or [])
                for p, t in expressions(w.get("matchConditions"), f"webhooks[{i}].matchConditions", {"expression"}))
    if kind == "CustomResourceDefinition":
        return crd_rules(doc.get("spec"), "spec")
    return ()


fails = []
talconfig = Path(os.environ["RENDER_TEST_DIR"]).parents[1] / "clusters" / "platform" / "talconfig.yaml"
if talconfig.exists():
    m = re.search(r"(?m)^kubernetesVersion:\s*v?(\d+\.\d+)", talconfig.read_text())
    if m and m.group(1) != KUBERNETES:
        fails.append(f"FAIL the cluster runs Kubernetes {m.group(1)} ({talconfig.name}) but KNOWN lists "
                     f"{KUBERNETES}'s CEL functions: list them again (see this rule's docstring)")

for doc in yaml.load_all(Path(os.environ["RENDERED"]).read_text(), Loader=Loader):
    if not isinstance(doc, dict):
        continue
    name = f"{doc.get('kind')}/{(doc.get('metadata') or {}).get('name')}"
    for where, text in cel(doc):
        for fn in sorted(set(CALL.findall(STRING.sub("''", text))) - KNOWN):
            fails.append(f"FAIL {name} {where}: {fn}() is not a CEL function on Kubernetes {KUBERNETES}; "
                         f"the API server refuses the object")

for line in fails:
    print(line)
sys.exit(1 if fails else 0)
