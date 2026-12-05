"""Saves the Statuses a scenario posted (from fake_github.py), and judges
them. Usage:

  check.py save OUT           saves each run's Statuses, as posted, in
                              OUT/<run>/statuses.json
  check.py off OUT            judges them: the VM Lane off
  check.py on OUT [OLD_OUT]   judges them: the VM Lane on; with OLD_OUT,
                              also the same Statuses and outputs as the
                              Engine before
  check.py logs OUT           judges them: the VM Lane off and an artifact
                              store named (scenario.sh's LOG_URL)
  check.py sandbox-off OUT    judges them: both Lanes off, Sandbox Checks
                              too
  check.py sandbox OUT RENDER judges them: both Lanes on; RENDER is the
                              Engine's render, for run-sandbox's pod

OUT is scenario.sh's output folder.
"""
import json
import sys
import urllib.request
from pathlib import Path

NOT_AVAILABLE = "VM lane not available"
# The VM Checks each run needs (scenario.sh): every one on the default
# branch; on the PR, those whose paths it touches.
NEEDED = {"branch": {"e2e", "ui", "docs"}, "pr": {"e2e", "ui"}}
VM = {"e2e", "ui", "docs"}
failures = 0


def fail(msg):
    global failures
    failures += 1
    print(f"FAIL {msg}")


def ok(msg):
    print(f"ok    {msg}")


def save(out):
    for run in NEEDED:
        sha = (out / run / "sha").read_text().strip()
        with urllib.request.urlopen(f"http://127.0.0.1:8080/_test/statuses/{sha}") as r:
            (out / run / "statuses.json").write_text(r.read().decode())


def statuses(out, run):
    return json.loads((out / run / "statuses.json").read_text())


def latest(got):
    return {s["context"]: s for s in got}


def short(got):
    return [f"{s['context']} {s['state']} ({s['description']})" for s in got]


def check_off(out):
    for run, needed in NEEDED.items():
        got = statuses(out, run)
        print(f"== {run}: {len(got)} Statuses posted")
        for line in short(got):
            print(f"        {line}")
        for c in sorted(VM):
            mine = [s for s in got if s["context"] == f"argo-ci/{c}"]
            if c in needed:
                if [(s["state"], s["description"]) for s in mine] == [("failure", NOT_AVAILABLE)]:
                    ok(f"{run}: argo-ci/{c} has one failed Status, {NOT_AVAILABLE!r}")
                else:
                    fail(f"{run}: argo-ci/{c} should have one failed {NOT_AVAILABLE!r}, has {short(mine)}")
            elif mine:
                fail(f"{run}: argo-ci/{c} is not needed, but has {short(mine)}")
            else:
                ok(f"{run}: argo-ci/{c} is not needed and has no Status")
        if any(s["context"] == "argo-ci/vm-lane" for s in got):
            fail(f"{run}: the single argo-ci/vm-lane Status is still posted")
        else:
            ok(f"{run}: no argo-ci/vm-lane Status")
        top = latest(got)
        all_ = top.get("argo-ci/all", {})
        if all_.get("state") == "failure":
            ok(f"{run}: argo-ci/all failed: {all_['description']}")
        else:
            fail(f"{run}: argo-ci/all should fail, is {all_.get('state')} ({all_.get('description')})")
        if top.get("argo-ci/lint", {}).get("state") == "success":
            ok(f"{run}: the plain Check argo-ci/lint still ran and passed")
        else:
            fail(f"{run}: argo-ci/lint is {top.get('argo-ci/lint')}")
        handed = json.loads((out / run / "handoff.json").read_text())
        if not handed:
            ok(f"{run}: no VM Run is started")
        else:
            fail(f"{run}: {[c['name'] for c in handed]} are handed on, so a VM Run would start")


def check_on(out, old):
    for run, needed in NEEDED.items():
        got = statuses(out, run)
        print(f"== {run}: {len(got)} Statuses posted")
        for line in short(got):
            print(f"        {line}")
        if any(s["description"] == NOT_AVAILABLE or s["context"] == "argo-ci/vm-lane" for s in got):
            fail(f"{run}: a VM-lane Status is posted with the VM Lane on")
        else:
            ok(f"{run}: no {NOT_AVAILABLE!r} or argo-ci/vm-lane Status")
        handed = {c["name"] for c in json.loads((out / run / "vm.json").read_text())}
        if handed == needed:
            ok(f"{run}: the VM Run gets {', '.join(sorted(handed))}")
        else:
            fail(f"{run}: the VM Run gets {sorted(handed)}, not {sorted(needed)}")
        top = latest(got)
        if top.get("argo-ci/all", {}).get("state") == "pending":
            ok(f"{run}: argo-ci/all is left to the VM Run")
        else:
            fail(f"{run}: argo-ci/all is {top.get('argo-ci/all')}, not left to the VM Run")
        if old:
            old_got = statuses(old, run)
            keep = ("context", "state", "description", "target_url")
            if [[s[k] for k in keep] for s in got] == [[s[k] for k in keep] for s in old_got]:
                ok(f"{run}: the same {len(got)} Statuses, in order, as the Engine before")
            else:
                fail(f"{run}: the Statuses differ from the Engine before:\n  before {short(old_got)}\n"
                     f"  now    {short(got)}")
            differ = [f for f in ("checks.json", "plain.json", "vm.json", "handoff.json", "tested")
                      if (out / run / f).read_text() != (old / run / f).read_text()]
            if differ:
                fail(f"{run}: the setup step's {', '.join(differ)} differ from the Engine before")
            else:
                ok(f"{run}: the setup step's outputs (the Checks picked, by Lane) are the Engine's before")


LOG_URL = "https://logs.example.org/ci-logs"


def check_logs(out):
    for run in NEEDED:
        got = statuses(out, run)
        print(f"== {run}: {len(got)} Statuses posted")
        for s in got:
            print(f"        {s['context']} {s['state']} {s['target_url']}")
        run_link = f"http://argo.example.org/workflows/argo-ci/{run}?uid=uid-{run}"
        log_link = f"{LOG_URL}/{run}/{run}-lint-pod/main.log#argo-ci-run=uid-{run}"
        lint = [s for s in got if s["context"] == "argo-ci/lint" and s["state"] != "pending"]
        if [s["target_url"] for s in lint] == [log_link]:
            ok(f"{run}: argo-ci/lint links to its archived log, {log_link}")
        else:
            fail(f"{run}: argo-ci/lint should link to {log_link}, has {[s['target_url'] for s in lint]}")
        broken = [s for s in got if s["context"] == "argo-ci/broken"]
        if [(s["state"], s["target_url"]) for s in broken] == [("error", run_link)]:
            ok(f"{run}: a Check that did not run (no exit code) keeps the run's link")
        else:
            fail(f"{run}: argo-ci/broken should be one error linking to {run_link}, has {short(broken)}")
        others = [s for s in got if s not in lint + broken and s["target_url"] != run_link]
        if others:
            fail(f"{run}: these should keep the run's link: {short(others)}")
        else:
            ok(f"{run}: every other Status keeps the run's link")
        all_ = latest(got).get("argo-ci/all", {})
        if all_.get("state") == "failure" and "lint" in all_.get("description", "").split(": ", 1)[-1].split(", "):
            ok(f"{run}: argo-ci/all still counts the log-linked Status: {all_['description']}")
        else:
            fail(f"{run}: argo-ci/all doesn't count argo-ci/lint: {all_.get('state')} ({all_.get('description')})")


SANDBOX_NEEDED = {"branch": {"api", "jobs"}, "pr": {"api"}}
SANDBOX_OFF = "Sandbox lane not available"


def check_sandbox_off(out):
    check_off(out)
    for run, needed in SANDBOX_NEEDED.items():
        got = statuses(out, run)
        for c in sorted({"api", "jobs"}):
            mine = [(s["state"], s["description"]) for s in got if s["context"] == f"argo-ci/{c}"]
            if c in needed and mine == [("failure", SANDBOX_OFF)]:
                ok(f"{run}: argo-ci/{c} has one failed Status, {SANDBOX_OFF!r}")
            elif c not in needed and not mine:
                ok(f"{run}: argo-ci/{c} is not needed and has no Status")
            else:
                fail(f"{run}: argo-ci/{c} has {mine}")
        all_ = latest(got).get("argo-ci/all", {})
        if all_.get("state") == "failure" and "api" in all_.get("description", ""):
            ok(f"{run}: argo-ci/all fails and names api: {all_['description']}")
        else:
            fail(f"{run}: argo-ci/all should fail naming api, is {all_}")


def item_text(value):
    """What Argo puts for {{item.<key>}}: the value's compact JSON, and for a
    string that JSON without its outer quotes, so a string's own quotes stay
    escaped (Item.String in Argo's item.go)."""
    text = json.dumps(value, separators=(",", ":"))
    return text[1:-1] if isinstance(value, str) else text


def patched_pod(render, services):
    """run-sandbox's containers as Argo makes the pod: its podSpecPatch, with
    the Check's Services filled in as Argo fills {{item.services}}, merged
    into the template's container by name (a strategic merge, as Argo's
    ApplyPodSpecPatch does)."""
    import yaml

    class Loader(yaml.SafeLoader):
        pass
    Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)
    docs = [d for d in yaml.load_all(open(render), Loader=Loader) if d]
    vm = next(d for d in docs if d["kind"] == "WorkflowTemplate" and d["metadata"]["name"] == "repo-ci-vm")
    t = next(t for t in vm["spec"]["templates"] if t["name"] == "run-sandbox")
    patch = json.loads(t["podSpecPatch"].replace("{{inputs.parameters.services}}", item_text(services)))
    containers = {"main": dict(t["container"], name="main")}
    for c in patch.get("containers", []):
        containers[c["name"]] = {**containers.get(c["name"], {}), **c}
    return containers


def check_sandbox(out, render):
    for run, needed in SANDBOX_NEEDED.items():
        got = statuses(out, run)
        print(f"== {run}: {len(got)} Statuses posted")
        for line in short(got):
            print(f"        {line}")
        if any("not available" in s["description"] for s in got):
            fail(f"{run}: a lane-not-available Status is posted with both Lanes on")
        else:
            ok(f"{run}: no lane-not-available Status")
        sandbox = json.loads((out / run / "sandbox.json").read_text())
        handed = {c["name"] for c in json.loads((out / run / "handoff.json").read_text())}
        if {c["name"] for c in sandbox} == needed and handed == needed | NEEDED[run]:
            ok(f"{run}: the VM Run gets {', '.join(sorted(handed))}, of which {', '.join(sorted(needed))} are Sandbox Checks")
        else:
            fail(f"{run}: the VM Run gets {sorted(handed)}, sandbox {[c['name'] for c in sandbox]}")
        if latest(got).get("argo-ci/all", {}).get("state") == "pending":
            ok(f"{run}: argo-ci/all is left to the VM Run")
        else:
            fail(f"{run}: argo-ci/all is {latest(got).get('argo-ci/all')}")
        api = next(c for c in sandbox if c["name"] == "api")
        if api["image"].startswith("mirror.example.org/hub/library/python:3.12-alpine@sha256:"):
            ok(f"{run}: api's image goes through the mirror: {api['image'][:50]}...")
        else:
            fail(f"{run}: api's image is {api['image']}")
        try:
            pod = patched_pod(render, api["services"])
        except json.JSONDecodeError as e:
            fail(f"{run}: run-sandbox's podSpecPatch is not JSON once Argo fills in api's Services: {e}")
            continue
        want = {"service-db": (5432, "mirror.example.org/hub/library/postgres:16.4@sha256:e62f",
                               {"POSTGRES_HOST_AUTH_METHOD": "trust", "PGDATA": "/tmp/pgdata"},
                               ["docker-entrypoint.sh", "postgres"]),
                "service-cache": (6379, "mirror.example.org/quay/octo/cache:1.0@sha256:0000", {},
                                  ["cache-server", "--port", "6379"])}
        if sorted(pod) == sorted(["main", *want]):
            ok(f"{run}: run-sandbox's pod has main and one container per Service: {', '.join(sorted(want))}")
        else:
            fail(f"{run}: run-sandbox's pod has {sorted(pod)}")
        for name, (port, image, env, command) in want.items():
            c = pod.get(name, {})
            sc = c.get("securityContext") or {}
            got_env = {e["name"]: e["value"] for e in c.get("env", [])}
            if [p["containerPort"] for p in c.get("ports", [])] == [port] and c.get("image", "").startswith(image) \
                    and got_env == env and c.get("command") == command and sc.get("allowPrivilegeEscalation") is False \
                    and sc.get("capabilities", {}).get("drop") == ["ALL"] and c.get("resources", {}).get("limits"):
                ok(f"{run}: {name} is on port {port}, {image[:40]}..., env {sorted(env)}, command {command}, locked down, with limits")
            else:
                fail(f"{run}: {name} is {c}")
    rc = (out / "bad-header" / "rc").read_text().strip()
    log = (out / "bad-header" / "log").read_text()
    if rc == "1" and "must be pinned" in log:
        ok("the setup step refuses a Service image with no digest: "
           + next(l for l in log.splitlines() if "must be pinned" in l))
    else:
        fail(f"a Service image with no digest: rc {rc}, log {log[-300:]}")


def main(args):
    mode, out = args[0], Path(args[1])
    if mode == "save":
        save(out)
        return 0
    if mode == "off":
        check_off(out)
    elif mode == "logs":
        check_logs(out)
    elif mode == "sandbox-off":
        check_sandbox_off(out)
    elif mode == "sandbox":
        check_sandbox(out, args[2])
    else:
        check_on(out, Path(args[2]) if len(args) > 2 else None)
    print(f"{failures} checks failed" if failures else "all checks passed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
