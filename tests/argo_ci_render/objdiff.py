"""Diffs two kustomize renders object by object, with layout ignored.

Usage: objdiff.py OLD.yaml NEW.yaml

Objects are matched by apiVersion, kind, namespace and name, and compared as
data, so file split, document order, key order, comments and YAML style don't
count; any other change does. Prints a unified diff per changed object and
exits 1 if any object was added, removed or changed.
"""
import difflib
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader (libyaml's where installed, for speed), but a bare `=`
    (kustomize writes `matchType: =`) is a string."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)


def load(path):
    objects = {}
    for doc in yaml.load_all(open(path), Loader=Loader):
        if doc is None:
            continue
        meta = doc.get("metadata") or {}
        key = (doc.get("apiVersion"), doc.get("kind"), meta.get("namespace") or "", meta.get("name"))
        if key in objects:
            sys.exit(f"{path}: {key} appears twice")
        objects[key] = doc
    return objects


def show(key):
    api, kind, ns, name = key
    return f"{kind} {ns + '/' if ns else ''}{name} ({api})"


class Dumper(yaml.SafeDumper):
    """Writes multi-line strings (scripts in ConfigMaps and templates) as
    blocks, so a diff shows the lines that changed, not one long string."""


Dumper.add_representer(str, lambda d, s: d.represent_scalar(
    "tag:yaml.org,2002:str", s, style="|" if "\n" in s else None))


def dump(doc):
    return yaml.dump(doc, Dumper=Dumper, sort_keys=True, default_flow_style=False,
                     width=100000).splitlines(keepends=True)


def main(old_path, new_path):
    old, new = load(old_path), load(new_path)
    changed = 0
    for key in sorted(set(old) | set(new), key=lambda k: tuple(str(p) for p in k)):
        if key not in new:
            print(f"removed: {show(key)}")
        elif key not in old:
            print(f"added:   {show(key)}")
        elif old[key] != new[key]:
            print(f"changed: {show(key)}")
            sys.stdout.writelines(difflib.unified_diff(dump(old[key]), dump(new[key]), "before", "after"))
        else:
            continue
        changed += 1
    print(f"{len(old)} objects before, {len(new)} after, {changed} differ")
    return 1 if changed else 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
