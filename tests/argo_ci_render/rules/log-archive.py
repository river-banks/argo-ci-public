"""Log archive: full Check logs go to the Overlay's artifact store, for both
Lanes, or nowhere.

The Engine's two run templates are repo-ci (the clone and the Plain Lane's
run-plain) and repo-ci-vm (the VM Lane's run-vm). With no store named
(components/log-archive off), neither archives anything: no archiveLogs, no
artifactRepositoryRef, so runs behave as before. With one named, both:
  - archive every step's log (spec.archiveLogs true, and no template
    turns it off), run-plain and run-vm among them;
  - name the same store, a key of ConfigMap artifact-repositories (Argo's
    own name for it), filled in (log-store in argo-ci-overlay), the
    expected one if expect.yaml says log-store;
  - and if the case renders that ConfigMap, the key is in it, with Argo's
    default key format ({{workflow.name}}/{{pod.name}}), so each log is at
    <log-url>/<run>/<pod>/main.log;
  - link each Check's Status to that log: the github step gets LOG_URL
    (log-url in argo-ci-overlay, filled in, the expected one if expect.yaml
    says log-url) and the Check's pod name (POD, input pod), which run-plain
    and run-vm output from the downward API, and the reports pass on.
Without a store, none of that is there either.
"""
import posixpath
import os
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)
RUNS = {"repo-ci": "run-plain", "repo-ci-vm": "run-vm"}
STORE_CONFIGMAP = "artifact-repositories"


def main():
    docs = [d for d in yaml.load_all(open(os.environ["RENDERED"]), Loader=Loader) if d]
    expect = (yaml.safe_load(open(os.environ["EXPECT"])) or {}) if os.environ.get("EXPECT") else {}
    failures = 0

    def fail(msg):
        nonlocal failures
        failures += 1
        print(f"FAIL {msg}")

    runs = {d["metadata"]["name"]: d for d in docs
            if d.get("kind") == "WorkflowTemplate" and d["metadata"]["name"] in RUNS}
    missing = sorted(set(RUNS) - set(runs))
    if missing:
        fail(f"no WorkflowTemplate {', '.join(missing)}")
        return 1

    def archived(spec):
        return spec.get("archiveLogs") or spec.get("artifactRepositoryRef") or any(
            "archiveLogs" in t or (t.get("archiveLocation") or {}) for t in spec.get("templates", []))

    def tmpl(run, name):
        return next((t for t in runs[run]["spec"].get("templates", []) if t["name"] == name), {})

    github = next((t for d in docs if d.get("kind") == "WorkflowTemplate" and d["metadata"]["name"] == "ci-report"
                   for t in d["spec"].get("templates", []) if t["name"] == "github"), {})
    env = {e["name"]: e.get("value") for e in (github.get("script") or {}).get("env", [])}
    linked = "LOG_URL" in env or any(p["name"] == "pod" for r, t in RUNS.items()
                                     for p in (tmpl(r, t).get("outputs") or {}).get("parameters", []))
    on = {n for n, d in runs.items() if archived(d["spec"])}
    if not on:
        print("no artifact store: neither run archives logs, as before")
        if "log-store" in expect:
            fail(f"expect.yaml wants log store {expect['log-store']!r}, but no run archives logs")
        if linked:
            fail("no artifact store, but Statuses are set up to link to archived logs")
        return 1 if failures else 0

    # Each Check's Status links to its archived log.
    url = env.get("LOG_URL") or ""
    if not url or "$(" in url:
        fail(f"the github step's LOG_URL is not filled in: {url!r}")
    elif expect.get("log-url") and url != expect["log-url"]:
        fail(f"LOG_URL is {url!r}, not {expect['log-url']!r}")
    if env.get("POD") != "{{inputs.parameters.pod}}" or not any(
            p["name"] == "pod" and p.get("default") == "" for p in (github.get("inputs") or {}).get("parameters", [])):
        fail("the github step doesn't take the Check's pod (input pod, default empty, as env POD)")
    for run, name in RUNS.items():
        t = tmpl(run, name)
        out = next((p for p in (t.get("outputs") or {}).get("parameters", []) if p["name"] == "pod"), None)
        path = ((out or {}).get("valueFrom") or {}).get("path", "")
        mount = next((m for m in (t.get("container") or {}).get("volumeMounts", [])
                      if path and m["mountPath"] == posixpath.dirname(path)), None)
        vol = next((v for v in runs[run]["spec"].get("volumes", []) if mount and v["name"] == mount["name"]), {})
        items = (vol.get("downwardAPI") or {}).get("items", [])
        if not any(i.get("path") == posixpath.basename(path)
                   and (i.get("fieldRef") or {}).get("fieldPath") == "metadata.name" for i in items):
            fail(f"{run}/{name} doesn't output its pod name (downward API metadata.name) as parameter pod")
    for run, check in (("repo-ci", "plain-check"), ("repo-ci-vm", "vm-check")):
        report = next((st for group in tmpl(run, check).get("steps", []) for st in group
                       if st["name"] == "report"), {})
        args = {a["name"]: a.get("value") for a in (report.get("arguments") or {}).get("parameters", [])}
        if args.get("pod") != "{{steps.run.outputs.parameters.pod}}":
            fail(f"{run}/{check}'s report doesn't pass on its Check's pod: {args.get('pod')!r}")

    keys = set()
    for n, d in sorted(runs.items()):
        spec = d["spec"]
        names = {t["name"]: t for t in spec.get("templates", [])}
        if RUNS[n] not in names:
            fail(f"{n} has no {RUNS[n]} template")
        if spec.get("archiveLogs") is not True:
            fail(f"{n} doesn't archive its steps' logs (spec.archiveLogs)")
        off = [t["name"] for t in spec.get("templates", []) if t.get("archiveLogs") is False]
        if off:
            fail(f"{n}: {', '.join(off)} turn log archiving off")
        ref = spec.get("artifactRepositoryRef") or {}
        if ref.get("configMap") != STORE_CONFIGMAP:
            fail(f"{n}'s artifactRepositoryRef doesn't name ConfigMap {STORE_CONFIGMAP}: {ref}")
        key = ref.get("key") or ""
        if not key or "$(" in key:
            fail(f"{n}'s log store key is not filled in: {key!r}")
        keys.add(key)
    if len(keys) > 1:
        fail(f"the two runs name different stores: {sorted(keys)}")
    key = next(iter(keys))
    if expect.get("log-store") and key != expect["log-store"]:
        fail(f"the log store is {key!r}, not {expect['log-store']!r}")
    ns = runs["repo-ci"]["metadata"].get("namespace")
    store = next((d for d in docs if d.get("kind") == "ConfigMap" and d["metadata"]["name"] == STORE_CONFIGMAP
                  and d["metadata"].get("namespace") == ns), None)
    if store is not None and key not in (store.get("data") or {}):
        fail(f"ConfigMap {ns}/{STORE_CONFIGMAP} has no key {key!r}")
    elif store is not None:
        repo = yaml.safe_load(store["data"][key]) or {}
        formats = {v.get("keyFormat") for v in repo.values() if isinstance(v, dict)}
        if not formats <= {None, "{{workflow.name}}/{{pod.name}}"}:
            fail(f"store {key!r} sets keyFormat {sorted(map(str, formats))}: the Status links "
                 "assume Argo's default, {{workflow.name}}/{{pod.name}}")
    if not failures:
        print(f"both Lanes ({', '.join(f'{n}/{t}' for n, t in RUNS.items())}) archive their logs "
              f"to {STORE_CONFIGMAP} key {key!r}" + ("" if store is None else ", which the case renders")
              + f"; each Check's Status links to {url}/<run>/<pod>/main.log")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
