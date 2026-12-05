"""Alerts: every Argo CI alert is valid and tested.

On every case:
  - every rendered PrometheusRule passes `promtool check rules`;
  - each Engine group (a PrometheusRule labelled argo-ci/rules: <group>)
    has promtool tests in the Engine's observability/rules/<group>.test.yaml
    (the real Engine's, for a case whose own engine/ folder has none), and
    each of its alerts has a test there where it fires (exp_alerts not
    empty) and one where it doesn't (exp_alerts: []). A group's tests may
    span more files, <group>.<part>.test.yaml, each run on its own: one
    with its own evaluation_interval, for tests spanning days (promtool
    evaluates every rule in the file's rule_files once per interval). Rules
    an Overlay adds, without the label, are only checked.
Where a group renders in namespace argo-ci (the Engine alone, platform), its
tests also run, with `promtool test rules`, against that rendered group:
each test file's rule_files names <group>.yaml. Elsewhere they're skipped,
since the tests' input series carry namespace="argo-ci". A case may bring
its own observability/rules/<group>.test.yaml, run instead of the Engine's
on it: for a group whose rules hold an Overlay value the Engine's tests
can't name (alert-integration). A case's rules without the label (its own
PrometheusRule, such as platform's Speed Baseline) run the case's
observability/rules/<PrometheusRule name>.test.yaml when there is one.
Annotations are
stripped before the run, since they hold Overlay links, so tests don't use
exp_annotations.
"""
import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

sys.path.insert(0, os.environ["RENDER_TEST_DIR"])
import obslib  # noqa: E402

TEST_NAMESPACE = "argo-ci"
fail = obslib.fail

rules_dir = obslib.engine_file("observability/rules")


def group_of(path):
    """backlog for backlog.test.yaml and backlog.weekly.test.yaml."""
    return path.name[:-len(".test.yaml")].split(".", 1)[0]


tests = {}
for p in sorted(rules_dir.glob("*.test.yaml")):
    tests.setdefault(group_of(p), []).append(p)
groups = obslib.prometheus_rules()
engine_groups = {g: pr for g, pr in groups.items()
                 if "argo-ci/rules" in (pr["metadata"].get("labels") or {})}


def promtool(args, cwd, *files):
    """Runs promtool, or reuses its result for the same arguments and file
    contents from an earlier case in this run: most cases render the same
    rules, and each promtool run costs a second or more in the Sandbox.
    Cases run side by side, so the first to need a result holds a lock on
    it while promtool runs and the others wait for it rather than run the
    same tests again: the Engine, platform and the samples render the same
    groups and all start at once."""
    key = hashlib.sha256(json.dumps(args).encode())
    for f in files:
        path = Path(cwd) / f
        key.update(b"\0" + f.encode() + b"\0" + (path.read_bytes() if path.exists() else b""))
    if not os.environ.get("RENDER_CACHE"):
        r = subprocess.run(["promtool", *args], cwd=cwd, capture_output=True, text=True)
        return [r.returncode, r.stdout + r.stderr]
    cache = Path(os.environ["RENDER_CACHE"]) / f"promtool-{key.hexdigest()}.json"
    with open(cache.with_suffix(".lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if cache.exists():
            return json.loads(cache.read_text())
        r = subprocess.run(["promtool", *args], cwd=cwd, capture_output=True, text=True)
        result = [r.returncode, r.stdout + r.stderr]
        # Publish by rename so a reader never sees half a file.
        tmp = cache.with_name(f"{cache.name}.{os.getpid()}")
        tmp.write_text(json.dumps(result))
        os.replace(tmp, cache)
        return result


def tested(path):
    """(alerts with a firing test, alerts with a quiet test) in one file."""
    fires, quiet = set(), set()
    for t in yaml.safe_load(path.read_text()).get("tests") or []:
        for a in t.get("alert_rule_test") or []:
            (fires if a.get("exp_alerts") else quiet).add(a["alertname"])
    return fires, quiet


count = 0
for group, alert, _ in obslib.alerts():
    count += 1
    if group not in engine_groups:
        continue
    if group not in tests:
        fail(f"{alert} ({group}): no {group}.test.yaml in {rules_dir}")
        continue
    fires, quiet = set(), set()
    for path in tests[group]:
        f, q = tested(path)
        fires |= f
        quiet |= q
    if alert not in fires:
        fail(f"{alert} ({group}): no promtool test in {group}.test.yaml where it fires")
    if alert not in quiet:
        fail(f"{alert} ({group}): no promtool test in {group}.test.yaml where it stays quiet (exp_alerts: [])")

with tempfile.TemporaryDirectory() as tmp:
    work = Path(tmp)
    for group, pr in groups.items():
        f = work / f"{group}.yaml"
        spec_groups = (pr.get("spec") or {}).get("groups") or []
        f.write_text(yaml.safe_dump({"groups": spec_groups}, sort_keys=False))
        rc, out = promtool(["check", "rules", f.name], work, f.name)
        if rc:
            fail(f"{group}: promtool check rules: {out.strip()}")
        for g in spec_groups:
            for rule in g.get("rules") or []:
                rule.pop("annotations", None)
        f.write_text(yaml.safe_dump({"groups": spec_groups}, sort_keys=False))
    for group, path in ((g, p) for g, ps in tests.items() for p in ps):
        if group not in engine_groups:
            fail(f"{path.name}: no rendered PrometheusRule labelled argo-ci/rules: {group}")
            continue
        ns = engine_groups[group]["metadata"].get("namespace")
        if ns != TEST_NAMESPACE:
            print(f"skip {path.name}: namespace {ns}, tests assume {TEST_NAMESPACE}")
            continue
        own = Path(os.environ["CASE_DIR"]) / "observability" / "rules" / path.name
        if own.exists():
            print(f"{path.name}: the case's own, {own}")
            path = own
        shutil.copy(path, work / path.name)
        rule_files = (yaml.safe_load(path.read_text()) or {}).get("rule_files") or []
        rc, out = promtool(["test", "rules", path.name], work, path.name, *rule_files)
        if rc:
            names = sorted(set(re.findall(r"alertname:\s*(\w+)", out)))
            fail(f"{path.name}: promtool test rules failed for {', '.join(names) or 'the file'}")
            for line in out.splitlines():
                if line.strip():
                    print(f"    {line}")
    # An Overlay's own rules (no argo-ci/rules label, such as its Speed
    # Baseline, ADR 0023) run its own <PrometheusRule name>.test.yaml.
    case_rules = Path(os.environ["CASE_DIR"]) / "observability" / "rules"
    for own in sorted(case_rules.glob("*.test.yaml")) if case_rules.is_dir() else []:
        group = group_of(own)
        if group in tests:
            continue
        if group not in groups or group in engine_groups:
            fail(f"{own.name}: no rendered Overlay PrometheusRule named {group}")
            continue
        shutil.copy(own, work / own.name)
        rule_files = (yaml.safe_load(own.read_text()) or {}).get("rule_files") or []
        rc, out = promtool(["test", "rules", own.name], work, own.name, *rule_files)
        if rc:
            fail(f"{own.name}: promtool test rules failed")
            for line in out.splitlines():
                if line.strip():
                    print(f"    {line}")

print(f"{count} alerts in {len(groups)} groups ({len(engine_groups)} Engine), {len(tests)} test files")
obslib.done()
