"""Writes out, from a render of the Engine, what the scenario runs:
repo-ci's setup step (clone.sh, the clone template's script), its github
step (github-step.sh), the github.sh helpers from ConfigMap ci-scripts, and
the image those steps run in (image).

Usage: extract.py RENDERED OUT_DIR
"""
import sys
from pathlib import Path

import yaml


class Loader(yaml.SafeLoader):
    pass


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)

rendered, out = sys.argv[1], Path(sys.argv[2])
docs = [d for d in yaml.load_all(open(rendered), Loader=Loader) if d]
repo_ci = next(d for d in docs if d["kind"] == "WorkflowTemplate" and d["metadata"]["name"] == "repo-ci")
scripts = next(d for d in docs if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "ci-scripts")
ci_report = next(d for d in docs if d["kind"] == "WorkflowTemplate" and d["metadata"]["name"] == "ci-report")
templates = {t["name"]: t for t in repo_ci["spec"]["templates"]}
templates["github"] = next(t for t in ci_report["spec"]["templates"] if t["name"] == "github")
out.mkdir(parents=True, exist_ok=True)
(out / "clone.sh").write_text(templates["clone"]["script"]["source"])
(out / "github-step.sh").write_text(templates["github"]["script"]["source"])
(out / "github.sh").write_text(scripts["data"]["github.sh"])
(out / "image").write_text(templates["clone"]["script"]["image"] + "\n")
print(f"{out}: clone.sh, github-step.sh, github.sh; image {templates['clone']['script']['image']}")
