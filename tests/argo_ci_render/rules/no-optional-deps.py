"""No optional dependencies: nothing the case renders needs Cilium, Kyverno
or a VM runtime (Kata) unless the case turns on the Engine component that
brings it, so the base applies on a cluster with none of them.

The components a case turns on are the Engine's components/<part> folders
listed under `components:` in its kustomization.yaml, or in that of any
folder it lists under `resources:`. For each part left off:
  cilium   no cilium.io object, and no field that names Cilium
  kyverno  no kyverno.io object, and no field that names Kyverno
  vm-lane  no RuntimeClass, no runtimeClassName anywhere (a pod spec, a
           podSpecPatch, an admission rule), and no field that names Kata,
           outside the Sandbox Lane's own
  sandbox-lane  no runtimeClassName in a Sandbox template (pod label
           argo-ci/lane: sandbox) or in an admission policy or binding
           named for the sandbox, but the base's placeholder (NO_RUNTIME):
           it names no real RuntimeClass, so it needs nothing installed
Words in shell comments inside a script are not references and don't count.
A Kyverno exception is for the VM Lane's pods, so kyverno needs vm-lane.
"""
import os
import re
import sys
from pathlib import Path

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)
# run-sandbox's RuntimeClass while the Sandbox Lane is off (rule sandbox-lane).
NO_RUNTIME = '"runtimeClassName": "argo-ci-no-sandbox-runtime"'
PARTS = ("cilium", "kyverno", "vm-lane", "sandbox-lane")
WORDS = {"cilium": r"cilium", "kyverno": r"kyverno", "vm-lane": r"\bkata\b|runtimeclass",
         "sandbox-lane": r"runtimeclass"}


def chosen(folder, engine, seen=None):
    """The Engine components turned on by the kustomization in folder."""
    seen = seen if seen is not None else set()
    folder = folder.resolve()
    if folder in seen or not (folder / "kustomization.yaml").exists():
        return set()
    seen.add(folder)
    k = yaml.safe_load((folder / "kustomization.yaml").read_text()) or {}
    parts = set()
    for c in k.get("components") or []:
        path = (folder / c).resolve()
        if path.parent == (engine / "components").resolve() and path.name in PARTS:
            parts.add(path.name)
        parts |= chosen(path, engine, seen)
    for r in k.get("resources") or []:
        if (folder / r).is_dir():
            parts |= chosen(folder / r, engine, seen)
    return parts


def fields(node, path=""):
    """(path, key or string value) for every key and string in node."""
    if isinstance(node, dict):
        for k, v in node.items():
            yield f"{path}/{k}", str(k)
            yield from fields(v, f"{path}/{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from fields(v, f"{path}/{i}")
    elif isinstance(node, str):
        yield path, "\n".join(l for l in node.splitlines() if not l.lstrip().startswith("#"))


def sandbox_owned(doc, path):
    """Whether path in doc is the Sandbox Lane's: in a Sandbox template, or an
    admission policy or binding named for the sandbox."""
    if doc.get("kind", "").startswith("ValidatingAdmissionPolicy"):
        return "sandbox" in (doc.get("metadata") or {}).get("name", "")
    parts = path.split("/")
    if doc.get("kind") == "WorkflowTemplate" and parts[1:3] == ["spec", "templates"] and len(parts) > 3:
        t = doc["spec"]["templates"][int(parts[3])]
        return ((t.get("metadata") or {}).get("labels") or {}).get("argo-ci/lane") == "sandbox"
    return False


def name(doc):
    m = doc.get("metadata") or {}
    return f"{doc.get('kind')} {m.get('namespace', '')}/{m.get('name')}"


def main():
    engine = Path(os.environ["ENGINE_DIR"])
    on = chosen(Path(os.environ["CASE_DIR"]), engine)
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    failures = 0

    def fail(msg):
        nonlocal failures
        failures += 1
        print(f"FAIL {msg}")

    if "kyverno" in on and "vm-lane" not in on:
        fail("components/kyverno is on without components/vm-lane: its exception is for the VM Lane's pods")
    for part in PARTS:
        if part in on:
            continue
        for d in docs:
            api = str(d.get("apiVersion", ""))
            if (part == "cilium" and api.startswith("cilium.io/")) or \
                    (part == "kyverno" and api.startswith("kyverno.io/")) or \
                    (part == "vm-lane" and d.get("kind") == "RuntimeClass"):
                fail(f"{name(d)} needs {part}, which this case doesn't turn on")
                continue
            for path, text in fields(d):
                if (part == "sandbox-lane") != sandbox_owned(d, path):
                    continue
                if part == "sandbox-lane":
                    text = text.replace(NO_RUNTIME, "")
                if re.search(WORDS[part], text, re.IGNORECASE):
                    fail(f"{name(d)} {path} names {part}, which this case doesn't turn on")
    off = [p for p in PARTS if p not in on]
    print(f"components on: {', '.join(sorted(on)) or 'none'}; "
          + (f"checked that nothing needs {', '.join(off)}" if off else "all optional parts on"))
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
