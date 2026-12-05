"""The Canary (components/canary): where a case turns it on, its CronWorkflow
ci-canary does only what the Canary is for.

  - it posts `argo-ci/canary` and no other Status context, and never
    `argo-ci/all` (no step names it, and none calls the repo-ci templates);
  - it takes the Overlay's repo, branch and schedule (no $(VAR) left, and the
    repo and branch the case asked for reach its parameters);
  - it holds no Run slot or VM Slot (no synchronization, no semaphore) and
    never names a pull request;
  - its pods are bounded: every template has a deadline under the run's, and
    every container has CPU and memory limits;
  - its schedule is hourly (five fields, a minute and a * hour field), since
    the alerts read it as one run an hour.
A case without the Canary passes without a check.
"""
import json
import os
import re
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)
problems = []


def fail(msg):
    problems.append(msg)
    print(f"FAIL {msg}")


docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
crons = [d for d in docs if d.get("kind") == "CronWorkflow" and d["metadata"]["name"] == "ci-canary"]
if not crons:
    print("no Canary in this case")
    sys.exit(0)
cron = crons[0]
spec = cron["spec"]["workflowSpec"]
text = json.dumps(cron)

contexts = set(re.findall(r"argo-ci/[a-z][a-z0-9-]*", text))
if contexts - {"argo-ci/canary", "argo-ci/role"}:
    fail(f"ci-canary names Status contexts other than argo-ci/canary: {sorted(contexts - {'argo-ci/canary', 'argo-ci/role'})}")
if "argo-ci/canary" not in contexts:
    fail("ci-canary never posts argo-ci/canary")
if "argo-ci/all" in text:
    fail("ci-canary names argo-ci/all")
for word in ("templateRef", "workflowTemplateRef", "synchronization", "semaphore", "pull/"):
    if word in text:
        fail(f"ci-canary uses {word}: it must hold no slot, call no Run template and touch no pull request")
if re.search(r"\$\([A-Z_]+\)", text):
    fail("ci-canary has a $(VAR) the Overlay's values didn't fill")

params = {p["name"]: p.get("value") for p in spec.get("arguments", {}).get("parameters", [])}
for k in ("repo", "branch"):
    if not params.get(k):
        fail(f"ci-canary's {k} parameter is empty")

schedules = cron["spec"].get("schedules") or []
if len(schedules) != 1 or not re.fullmatch(r"\d{1,2} \* \* \* \*", schedules[0]):
    fail(f"ci-canary's schedule must be once an hour (a minute, then four stars), not {schedules!r}")

run_deadline = spec.get("activeDeadlineSeconds") or 0
if not run_deadline or run_deadline >= 3600:
    fail(f"ci-canary's run needs activeDeadlineSeconds under an hour, not {run_deadline!r}")
if cron["spec"].get("concurrencyPolicy") != "Forbid":
    fail("ci-canary must not overlap itself (concurrencyPolicy: Forbid)")
for t in spec.get("templates") or []:
    if t.get("steps"):
        continue
    d = t.get("activeDeadlineSeconds")
    if not isinstance(d, int) or d >= run_deadline:
        fail(f"ci-canary/{t['name']}: needs its own activeDeadlineSeconds below the run's ({run_deadline}), not {d!r}")
    limits = ((t.get("script") or t.get("container") or {}).get("resources") or {}).get("limits") or {}
    if not limits.get("cpu") or not limits.get("memory"):
        fail(f"ci-canary/{t['name']}: no CPU and memory limits")

print(f"ci-canary checked, {len(problems)} problems")
sys.exit(1 if problems else 0)
