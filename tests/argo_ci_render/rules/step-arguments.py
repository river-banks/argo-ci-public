"""Step arguments: each step that calls a template of its own workflow
passes every input that template needs, and nothing it doesn't take.

An input with no value of its own must come from the caller; Argo refuses
the step at run time otherwise, after the run has started, so a Check
would break on every attempt (#230: run-sandbox's source step left out
name). A templateRef or a template another object holds is not checked.
"""
import os
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)


def calls(template):
    for group in template.get("steps") or []:
        for step in group or []:
            yield step
    for task in (template.get("dag") or {}).get("tasks") or []:
        yield task


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    problems, checked = [], 0
    for doc in docs:
        if doc.get("kind") not in ("WorkflowTemplate", "ClusterWorkflowTemplate", "CronWorkflow"):
            continue
        spec = doc["spec"].get("workflowSpec", doc["spec"])
        templates = {t["name"]: t for t in spec.get("templates") or []}
        for t in templates.values():
            for step in calls(t):
                callee = templates.get(step.get("template"))
                if callee is None:
                    continue
                checked += 1
                wants = (callee.get("inputs") or {}).get("parameters") or []
                needed = {p["name"] for p in wants if "value" not in p and "default" not in p and "valueFrom" not in p}
                known = {p["name"] for p in wants}
                given = {p["name"] for p in (step.get("arguments") or {}).get("parameters") or []}
                where = f"{doc['metadata']['name']}/{t['name']} step {step.get('name')} -> {callee['name']}"
                for name in sorted(needed - given):
                    problems.append(f"{where}: missing input {name}")
                for name in sorted(given - known):
                    problems.append(f"{where}: unknown input {name}")
    for p in problems:
        print(f"FAIL {p}")
    print(f"{checked} steps checked, {len(problems)} problems")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
