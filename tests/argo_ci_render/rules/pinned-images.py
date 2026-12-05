"""Pinned images: every image the case renders is pinned by digest
(name:tag@sha256:...), so a retagged upstream image can't change what runs.
Images a run fills in from a parameter ({{...}}) are the Checks' own, pinned
in their headers."""
import os
import re
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)


def images(node, where):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "image" and isinstance(v, str):
                yield where, v
            else:
                yield from images(v, where)
    elif isinstance(node, list):
        for v in node:
            yield from images(v, where)


failed = n = 0
for doc in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader):
    if not doc:
        continue
    where = f"{doc.get('kind')} {doc.get('metadata', {}).get('name')}"
    for w, image in images(doc, where):
        if "{{" in image:
            continue
        n += 1
        if not re.search(r":[\w.-]+@sha256:[0-9a-f]{64}$", image):
            print(f"FAIL {w}: {image} is not pinned by tag and digest")
            failed += 1
print(f"{n} images, {failed} not pinned")
sys.exit(1 if failed else 0)
