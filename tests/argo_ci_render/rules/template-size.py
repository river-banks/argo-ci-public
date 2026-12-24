"""No Argo template is too big for the pod it runs in. Argo hands each
template to its pod's init container as one environment variable,
ARGO_TEMPLATE, written by Go's JSON encoder, which turns <, > and & into six
bytes each. Linux refuses an environment variable of 128 KiB or more. Past
that (MaxEnvVarLen, 131072 bytes, in Argo v3.7's workflowpod.go) the
controller makes a ConfigMap for it instead, and where it may not (the
chart's default) the step errors before its pod starts: v0.3.4's find step
stopped every poll that way (#42). The limit here is lower, for what Argo
fills in at run time (parameters, the pod's own fields).

A script that brings a template near it belongs in a file of its own, mounted
from a ConfigMap, as engine/poller/find.sh is.
"""
import json
import os
import sys

import yaml

LIMIT = 120000
ARGO_KINDS = ("Workflow", "WorkflowTemplate", "ClusterWorkflowTemplate", "CronWorkflow")
# What Go's encoding/json escapes in a string that Python's json does not.
GO_ESCAPES = {ord(c): f"\\u{ord(c):04x}" for c in "<>&\u2028\u2029"}


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)


def go_size(value):
    """The bytes of VALUE as Go's json.Marshal writes it."""
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return len(text.translate(GO_ESCAPES).encode())


def templates(doc):
    spec = doc.get("spec") or {}
    if doc.get("kind") == "CronWorkflow":
        spec = spec.get("workflowSpec") or {}
    return spec.get("templates") or []


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    sizes = sorted(((go_size(t), f"{d['kind']} {d['metadata'].get('name') or d['metadata'].get('generateName')}/{t.get('name')}")
                    for d in docs if d.get("kind") in ARGO_KINDS for t in templates(d)), reverse=True)
    big = [(n, where) for n, where in sizes if n > LIMIT]
    for n, where in big:
        print(f"FAIL {where} marshals to {n} bytes, over {LIMIT}: move its script to a mounted file")
    if not sizes:
        print("FAIL no Argo template found")
        return 1
    print(f"{len(sizes)} templates measured; the largest is {sizes[0][1]}, {sizes[0][0]} bytes")
    return 1 if big else 0


if __name__ == "__main__":
    sys.exit(main())
