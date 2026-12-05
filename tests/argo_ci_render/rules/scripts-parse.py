"""Every shell script the case renders parses: each Argo `script` template
whose command is a shell, and each ConfigMap key ending in .sh (the libraries
steps source, and the per-repo Checks). `sh -n` (`bash -n` for a bash
script) only reads the script and runs nothing. A ConfigMap key is parsed with
`bash -n`: some Checks use bash syntax (app's active-contracts uses mapfile
and <<<) and their image picks the shell, so the rule can't know it is sh. A
quote slip fails both. A quote slip in a comment inside a quoted jq or awk program ends
the quote, and the step then dies before it does anything. On 29 Nov 2026 an
apostrophe in a jq comment of the poller's find step stopped every poll for
over an hour (#1052, fixed in #1062). The unit tests that run that script were
not in any Check, so only a rule here catches it before a merge.
"""
import os
import subprocess
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)

ARGO_KINDS = ("Workflow", "WorkflowTemplate", "ClusterWorkflowTemplate", "CronWorkflow")
SHELLS = {"sh": "sh", "ash": "sh", "dash": "sh", "bash": "bash"}


def templates(doc):
    spec = doc.get("spec") or {}
    if doc.get("kind") == "CronWorkflow":
        spec = spec.get("workflowSpec") or {}
    return spec.get("templates") or []


def scripts(doc):
    """(where, shell, source) for each shell script in doc."""
    m = doc.get("metadata") or {}
    name = f"{doc.get('kind')} {m.get('namespace', '')}/{m.get('name')}"
    if doc.get("kind") in ARGO_KINDS:
        for t in templates(doc):
            s = t.get("script") or {}
            if not isinstance(s.get("source"), str):
                continue
            cmd = s.get("command") or ["sh"]
            shell = SHELLS.get(os.path.basename(str(cmd[0])))
            if shell:
                yield f"{name} template {t.get('name')}", shell, s["source"]
    elif doc.get("kind") == "ConfigMap":
        for key, value in (doc.get("data") or {}).items():
            if key.endswith(".sh") and isinstance(value, str):
                yield f"{name} key {key}", "bash", value


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    failures = checked = 0
    for doc in docs:
        for where, shell, source in scripts(doc):
            checked += 1
            try:
                r = subprocess.run([shell, "-n"], input=source, capture_output=True, text=True)
            except FileNotFoundError:
                print(f"FAIL {shell} is not installed here, so {where} can't be parse-checked")
                return 1
            if r.returncode != 0:
                failures += 1
                err = " ".join(r.stderr.split())[:300]
                print(f"FAIL {where}: {shell} -n says: {err}")
    print(f"{checked} shell scripts parse-checked, {failures} failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
