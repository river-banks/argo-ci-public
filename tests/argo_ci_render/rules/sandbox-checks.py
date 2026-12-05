"""Sandbox Checks: each Check in ci-checks that says `lane: sandbox` can run
there.

  # argo-ci lane: sandbox
  # argo-ci image: <image>:<tag>@sha256:<digest>
  # argo-ci service: <name> <image>:<tag>@sha256:<digest> <port>
  # argo-ci service-env: <name> KEY=value ...
  # argo-ci service-command: <name> <word> ...

  - its image is pinned by tag and digest;
  - each Service has a name, a pinned image and a port, and no two share a
    name or a port;
  - each service-env line names one of its Services;
  - each Service has exactly one service-command line, with a command;
  - it calls no Docker helper (ci_run, ci_postgres): the Sandbox Lane has
    no Docker, so such a Check belongs in the VM Lane;
  - only Sandbox Checks declare Services.
The run's setup step (repo-ci.yaml, clone) reads the same header lines.
"""
import os
import re
import sys

import yaml


class Loader(getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
    """SafeLoader, libyaml's where installed: much faster on a big render."""


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)
PINNED = re.compile(r"^[a-z0-9][a-z0-9./_-]*:[\w.-]+@sha256:[0-9a-f]{64}$")
NAME = re.compile(r"^[a-z0-9]([a-z0-9-]{0,30}[a-z0-9])?$")
DOCKER = re.compile(r"(^|[^\w-])(ci_run|ci_postgres)($|[^\w-])")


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
        if key == "tools.sh":
            continue
        lane = (field(script, "lane") or [""])[0]
        services = [s.split() for s in field(script, "service")]
        if lane != "sandbox":
            if services:
                fail(f"{key}: only a Sandbox Check can have Services (lane {lane!r})")
            continue
        n += 1
        image = (field(script, "image") or [""])[0]
        if not PINNED.match(image):
            fail(f"{key}: image {image!r} is not pinned by tag and digest")
        names, ports = set(), set()
        for s in services:
            if len(s) != 3:
                fail(f"{key}: service line {' '.join(s)!r} is not <name> <image> <port>")
                continue
            name, img, port = s
            if not NAME.match(name):
                fail(f"{key}: Service name {name!r} is not lower-case letters, digits and -")
            if not PINNED.match(img):
                fail(f"{key}: Service {name} image {img!r} is not pinned by tag and digest")
            if not port.isdigit() or not 0 < int(port) < 65536:
                fail(f"{key}: Service {name} port {port!r} is not a port")
            if name in names or port in ports:
                fail(f"{key}: Service {name} on {port} repeats a name or port")
            names.add(name)
            ports.add(port)
        for env in field(script, "service-env"):
            words = env.split()
            if not words or words[0] not in names:
                fail(f"{key}: service-env {env!r} names no Service of this Check")
            for w in words[1:]:
                if not re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
                    fail(f"{key}: service-env {w!r} is not KEY=value")
        commanded = set()
        for cmd in field(script, "service-command"):
            words = cmd.split()
            if not words or words[0] not in names:
                fail(f"{key}: service-command {cmd!r} names no Service of this Check")
            elif words[0] in commanded:
                fail(f"{key}: Service {words[0]} has two service-command lines")
            elif len(words) < 2:
                fail(f"{key}: service-command for {words[0]} gives no command")
            commanded.update(words[:1])
        for name in sorted(names - commanded):
            fail(f"{key}: Service {name} has no service-command line")
        body = "\n".join(l for l in script.splitlines() if not l.lstrip().startswith("#"))
        if DOCKER.search(body):
            fail(f"{key}: a Sandbox Check calls a Docker helper (ci_run or ci_postgres); "
                 "the Sandbox Lane has no Docker, so it belongs in the VM Lane")
    print(f"{n} Sandbox Checks, {failures} problems")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
