"""A pod of the polling CronWorkflows that sits on a node whose network
isn't ready must not use up the whole run (18 Oct 2026: six polls in a row
each waited out the 10 minutes). Their one working step each has its own
deadline, below the run's, and a retry that avoids the nodes earlier tries
ran on. (The hourly Canary's clone step is held to it too.) The poller's start step, which makes a run, has a deadline and the
control priority class too, since one start stuck Pending for CPU held up
every later poll (8 Nov 2026).
"""
import os
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)

STEPS = {"github-poller": "find", "ci-rerun": "rerun", "ci-canary": "clone"}
START = {"github-poller": "start"}


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    problems, checked = [], 0
    for doc in docs:
        cron, step = doc.get("kind") == "CronWorkflow", STEPS.get(doc.get("metadata", {}).get("name"))
        if not cron or not step:
            continue
        spec = doc["spec"]["workflowSpec"]
        run_deadline = spec.get("activeDeadlineSeconds") or 0
        t = next((t for t in spec.get("templates") or [] if t.get("name") == step), None)
        where = f"{doc['metadata']['name']}/{step}"
        checked += 1
        if t is None:
            problems.append(f"{where}: no such template")
            continue
        deadline = t.get("activeDeadlineSeconds")
        if not isinstance(deadline, int) or deadline >= run_deadline:
            problems.append(f"{where}: needs its own activeDeadlineSeconds below the run's ({run_deadline}), not {deadline!r}")
        retry = t.get("retryStrategy") or {}
        if not retry.get("limit"):
            problems.append(f"{where}: no retryStrategy limit")
        if "nodeAntiAffinity" not in (retry.get("affinity") or {}):
            problems.append(f"{where}: retries aren't kept off the nodes earlier tries ran on (retryStrategy.affinity.nodeAntiAffinity)")
        start = START.get(doc["metadata"]["name"])
        if start:
            st = next((t for t in spec.get("templates") or [] if t.get("name") == start), None)
            if st is None:
                problems.append(f"{doc['metadata']['name']}/{start}: no such template")
                continue
            sd = st.get("activeDeadlineSeconds")
            if not isinstance(sd, int) or sd >= run_deadline:
                problems.append(f"{doc['metadata']['name']}/{start}: needs its own activeDeadlineSeconds below the run's ({run_deadline}), not {sd!r}")
            if "priorityClassName" not in st:
                problems.append(f"{doc['metadata']['name']}/{start}: no priorityClassName, so it can sit Pending for CPU at priority 0")
    if not checked:
        problems.append("no polling CronWorkflow found")
    for p in problems:
        print(f"FAIL {p}")
    print(f"{checked} templates checked, {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
