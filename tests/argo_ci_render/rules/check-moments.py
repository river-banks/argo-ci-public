"""Check moments: a Check in ci-checks that says

  # argo-ci moment: baseline|fast|gate

may not outrun its moment's time budget (baseline 2 minutes, fast 5, gate 15;
no line means gate, which is not held to the budget). A baseline or fast
Check needs `# argo-ci timeout: <minutes>` (a VM or Sandbox Check) no bigger
than its budget, so the timeout stops it before it can slow the fast path.
The budgets are scripts.yaml's moment_budget; repo-ci's setup step refuses the
same Checks with check_moment.
"""
import os
import re
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)
BUDGET = {"baseline": 2, "fast": 5, "gate": 15}


def field(script, key):
    return [m.group(1).strip() for m in re.finditer(rf"^# argo-ci {re.escape(key)}:(.*)$", script, re.M)]


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    checks = next((d.get("data") or {} for d in docs if d.get("kind") == "ConfigMap"
                   and d["metadata"]["name"] == "ci-checks"), {})
    failures = n = 0

    def fail(msg):
        nonlocal failures
        failures += 1
        print(f"FAIL {msg}")

    for key, script in sorted(checks.items()):
        moment = (field(script, "moment") or ["gate"])[0]
        if moment not in BUDGET:
            fail(f"{key}: moment {moment!r} is not baseline, fast or gate")
            continue
        if moment == "gate":
            continue
        n += 1
        timeout = (field(script, "timeout") or [""])[0]
        if not timeout.isdigit():
            fail(f"{key}: a {moment} Check needs an argo-ci timeout within its {BUDGET[moment]} minute budget")
        elif int(timeout) > BUDGET[moment]:
            fail(f"{key}: timeout {timeout} minutes is over the {moment} budget of {BUDGET[moment]} minutes")
    print(f"{n} baseline or fast Checks, {failures} problems")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
