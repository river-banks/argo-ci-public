"""Reuse headers: only a Check whose result depends on the code tree alone
may reuse a passing result.

  # argo-ci reuse: tree

repo-ci's clone step skips such a Check when an earlier commit of the same PR
passed it with the same files under its paths, script and image (#545). A
reused pass hides anything the Check would have found outside the tree, so:

  - the value is `tree`, the only one the Engine knows (any other is ignored);
  - no VM Check: it boots a machine and a cluster, whose faults a reused pass
    would hide;
  - no Check with a Service, or with e2e in its own name (not its repo's): an
    end-to-end Check tests a running system, not the tree;
  - no Check with a fetch line: it reads another repo, and the Engine never
    reuses it, so the header would only mislead.

Prints the Checks that reuse, so a reader sees the list per case.
"""
import os
import re
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)
E2E = re.compile(r"(^|[._-])e2e([._-]|$)", re.IGNORECASE)


def field(script, key):
    return [m.group(1).strip() for m in re.finditer(rf"^# argo-ci {re.escape(key)}:(.*)$", script, re.M)]


def why_not(key, script):
    """Why this Check may not reuse a result, or None if it may."""
    if (field(script, "lane") or [""])[0] == "vm":
        return "a VM Check never reuses a result"
    if field(script, "service"):
        return "a Check with a Service is end-to-end and never reuses a result"
    # key is <owner>.<repo>.<name>.sh; only the Check's own name counts.
    if E2E.search(key.split(".", 2)[-1]):
        return "an end-to-end Check (e2e in its name) never reuses a result"
    if field(script, "fetch"):
        return "a Check with a fetch line reads another repo, so the Engine never reuses it"
    return None


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    checks = next((d.get("data") or {} for d in docs if d.get("kind") == "ConfigMap"
                   and d["metadata"]["name"] == "ci-checks"), {})
    failures, reused = 0, []
    for key, script in sorted(checks.items()):
        # Read as the Engine does (sed 's/^# argo-ci reuse: *//'), so a value
        # the Engine would not match, such as "tree " with a trailing space, fails.
        values = re.findall(r"^# argo-ci reuse: *(.*)$", script, re.M)
        if not values:
            continue
        if values != ["tree"]:
            print(f"FAIL {key}: reuse must be one line `# argo-ci reuse: tree`, not {values}")
            failures += 1
            continue
        reason = why_not(key, script)
        if reason:
            print(f"FAIL {key}: says `reuse: tree`, but {reason}")
            failures += 1
            continue
        reused.append(key)
    print(f"{len(reused)} Checks reuse a passing result for an unchanged tree: {' '.join(reused) or 'none'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
