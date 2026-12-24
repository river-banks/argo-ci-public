"""Outcome labels: Argo custom metrics carry only the Outcome's labels.

On every case, every custom metric of every rendered Workflow, CronWorkflow
or WorkflowTemplate (at workflow level and on each template) may use only
the labels repo, check, lane, branch, result, install and moment (ADR 0012). A PR number,
commit or run name in a label would make a new series per run and grow
the controller's memory for ever.

Where the case renders the CI templates repo-ci and repo-ci-vm, each
declares the metrics in metrics/outcomes.txt (less the controller's
argo_workflows_ prefix). Every step of an attempt that can end it records
an Outcome (ATTEMPT_STEPS): the step that runs the check counts each result
(passed, failed, broke, stopped) once; a step before it counts only those
it can end with (broke, stopped), so an attempt that ends there still
counts. A result may have two counters on one step only when one counts
a pod that did not succeed ('{{status}}' != 'Succeeded') and the other one
that did ('{{status}}' == 'Succeeded'), so an attempt still counts once. A
counter for a pod that did not succeed names no output: a pod killed before
its outputs were saved has none, and Argo drops any metric that names a
missing one (#824). The Pull Lane router's route, an offer to a host, counts each
result too, and is the one template that counts a Fallback
(ci_fallbacks_total), the one metric with the label reason (ADR 0022). A name keeps one help text and one set of labels wherever it is
declared: the controller refuses a metric whose help changes, and a
dashboard summing over a label one template lacks would miss its runs.
The goal's measurements (spec #1243, MEASURES) may carry a few labels more,
the ones pull-host-1's Agent uses too (engine/docs/logs.md, "One ruler for both
routes"). Each value is a literal from that label's fixed set, or the one
step output named for it, whose own values the step's tests pin
(tests/test_ci_report_measures.py); never a workflow value such as a name,
a commit or a time.
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, os.environ["RENDER_TEST_DIR"])
import obslib  # noqa: E402
import yaml  # noqa: E402

ALLOWED = {"repo", "check", "lane", "branch", "result", "install", "moment", "path"}
# Time to Start and Time to Feedback (ticket #366) say which Install they came
# from, so one Prometheus can hold several Installs' numbers.
INSTALL_METRICS = {"ci_time_to_start_seconds", "ci_time_to_feedback_seconds", "ci_check_feedback_seconds",
                   "ci_time_to_notice_seconds", "ci_time_to_feedback_from_push_seconds",
                   "ci_check_attempts_total", "ci_flaky_runs_total"}
# The goal's measurements (spec #1243): each extra label -> (its literal
# values, the step output that may fill it instead). vm and superseded are
# true or false, route cluster (or direct, from the Agent), attempt first,
# asked or unasked, since the day (YYYY-MM-DD) a Check joined the flaky list.
BOOL = {"true", "false"}
ROUTES = {"cluster", "direct"}
MEASURES = {"ci_time_to_feedback_from_push_seconds": {"vm": (BOOL, "feedback-vm"), "route": (ROUTES, None),
                                                      "superseded": (BOOL, "feedback-superseded")},
            "ci_check_attempts_total": {"route": (ROUTES, None),
                                        "attempt": ({"first", "asked", "unasked"}, "attempt")},
            "ci_flaky_runs_total": {"since": (set(), "flaky-since")}}
# Metrics that may also carry the label `phase` (a fixed list), declared
# beside the Outcome metrics on the VM and Sandbox Lanes' templates and kept
# in metrics/phases.txt.
PHASED = {l.split("#", 1)[0].strip()[len("argo_workflows_"):]
          for l in (Path(os.environ["RENDER_TEST_DIR"]) / "metrics" / "phases.txt").read_text().splitlines()
          if l.split("#", 1)[0].strip()}
RESULTS = {"passed", "failed", "broke", "stopped"}
# Report to GitHub (metrics/report.txt): not an Outcome, so it has its own
# label (action: which part of the report) and results (ok, failed). It is
# declared once, on ci-report's github template (both Lanes' runs call it).
POSTS = "ci_github_posts_total"
POST_RESULTS = {"ok", "failed"}
# Run Record events the Engine could not send (metrics/record.txt, ADR 0018):
# not an Outcome either. One name, one help and one label (step: which step
# lost them), declared by every step that sends, each from its own
# record-failures output.
RECORD = "ci_record_send_failures_total"
# The cluster poller's own split (#893, metrics/speed-s2.txt): not an
# Outcome either. Each carries one extra label from a fixed list, and only
# github-poller's find step declares them.
POLLER = {"ci_poller_phase_seconds": ("phase", {"setup", "prefetch", "statuses", "loop", "not_offered",
                                                "cleanup", "write_back"}),
          "ci_poller_github_requests_total": ("code", {"200", "304", "other"}),
          "ci_poller_repos": ("state", {"watched", "polled", "zero_prs"}),
          "ci_poller_stale_prs": (None, set()),
          # #34: idle polls (nothing new, the loop skipped) against full passes.
          "ci_poller_polls_total": ("path", {"idle", "full"})}
POLLER_STEP = ("github-poller", "find")
# For each CI template, the steps of an attempt of a Check: the one that
# runs it, and any before it that can end the attempt.
ATTEMPT_STEPS = {"repo-ci": {"run-plain": RESULTS},
                 "repo-ci-vm": {"stale-gate": {"stopped"}, "source": {"broke", "stopped"}, "run-vm": RESULTS,
                                "run-sandbox": RESULTS},
                 "pull-lane-router": {"route": RESULTS}}
# The CI templates, which declare every metric in metrics/outcomes.txt but
# the Fallback counter, the router's alone.
RUNS = ("repo-ci", "repo-ci-vm")
FALLBACKS = "ci_fallbacks_total"
FALLBACK_STEP = ("pull-lane-router", "route")
ROUTES = "ci_pull_routes_total"
FAILED_POD = "'{{status}}' != 'Succeeded'"
SUCCEEDED_POD = "'{{status}}' == 'Succeeded'"
PREFIX = "argo_workflows_"
fail = obslib.fail


def declared():
    """(object name, template name or "", metric) for every custom metric."""
    for d in obslib.docs():
        if d.get("kind") not in ("Workflow", "CronWorkflow", "WorkflowTemplate", "ClusterWorkflowTemplate"):
            continue
        spec = d.get("spec") or {}
        spec = spec.get("workflowSpec", spec)
        for m in (spec.get("metrics") or {}).get("prometheus") or []:
            yield d["metadata"]["name"], "", m
        for t in spec.get("templates") or []:
            for m in (t.get("metrics") or {}).get("prometheus") or []:
                yield d["metadata"]["name"], t.get("name", ""), m


lines = (Path(os.environ["RENDER_TEST_DIR"]) / "metrics" / "outcomes.txt").read_text().splitlines()
wanted = {l.split("#", 1)[0].strip()[len(PREFIX):] for l in lines if l.split("#", 1)[0].strip()}

seen, by_object, by_template, reported = {}, {}, {}, set()
for obj, tmpl, m in declared():
    where = f"{obj}/{tmpl}" if tmpl else obj
    keys = [label.get("key") for label in m.get("labels") or []]
    allowed = (ALLOWED | ({"action"} if m.get("name") == POSTS else set()) | ({"step"} if m.get("name") == RECORD else set())
               | ({"reason"} if m.get("name") == FALLBACKS else set())
               | set(MEASURES.get(m.get("name"), {}))
               | ({POLLER[m["name"]][0]} - {None} if m.get("name") in POLLER else set()))
    if m.get("name") in POLLER:
        if (obj, tmpl) != POLLER_STEP:
            fail(f"{where}: {m['name']} is declared on {'/'.join(POLLER_STEP)} only")
        extra, values = POLLER[m["name"]]
        for label in m.get("labels") or []:
            if label.get("key") == extra and label.get("value") not in values:
                fail(f"{where}: {m['name']} {extra}={label.get('value')}; only {', '.join(sorted(values))}")
    for label in m.get("labels") or []:
        values, output = MEASURES.get(m.get("name"), {}).get(label.get("key"), (None, None))
        if values is not None and label.get("value") not in values \
                and (output is None or label.get("value") != f"{{{{outputs.parameters.{output}}}}}"):
            only = sorted(values) + ([f"{{{{outputs.parameters.{output}}}}}"] if output else [])
            fail(f"{where}: {m['name']} {label.get('key')}={label.get('value')}; only {', '.join(only)}")
    for k in sorted(set(keys) - allowed - ({"phase"} if m.get("name") in PHASED else set())):
        fail(f"{where}: metric {m.get('name')} has label {k}; only {', '.join(sorted(ALLOWED))} are allowed")
    if m.get("name") == FALLBACKS and (obj, tmpl) != FALLBACK_STEP:
        fail(f"{where}: {FALLBACKS} is declared on {'/'.join(FALLBACK_STEP)} only")
    if m.get("name") in INSTALL_METRICS | {FALLBACKS}:
        value = [label.get("value") for label in m.get("labels") or [] if label.get("key") == "install"]
        if len(value) != 1 or not value[0] or "$(" in value[0]:
            fail(f"{where}: metric {m.get('name')} needs an install label holding the Install's name, has {value}")
    shape = (m.get("help"), frozenset(keys) - {"result"})
    first, first_shape = seen.setdefault(m.get("name"), (where, shape))
    if first_shape != shape and (where, m.get("name")) not in reported:
        reported.add((where, m.get("name")))
        fail(f"{where}: metric {m.get('name')} has another help or labels than in {first}")
    by_object.setdefault(obj, []).append(m)
    by_template.setdefault((obj, tmpl), []).append(m)

rendered = {d["metadata"]["name"] for d in obslib.docs() if d.get("kind") == "WorkflowTemplate"}
for obj, steps in ATTEMPT_STEPS.items():
    if obj not in rendered:
        continue
    if obj not in by_object:
        fail(f"{obj} declares no Outcome metrics")
        continue
    if obj in RUNS:
        names = {m["name"] for m in by_object[obj]} - PHASED - {POSTS, RECORD}
        for name in sorted(wanted - names - {FALLBACKS}):
            fail(f"{obj} doesn't declare {name} (metrics/outcomes.txt)")
        for name in sorted(names - wanted):
            fail(f"{obj} declares {name}, which metrics/outcomes.txt doesn't list")
    for m in by_object[obj]:
        if m["name"] == POSTS:
            results = sorted(label.get("value") for label in m.get("labels") or [] if label.get("key") == "result")
            fail(f"{obj}: {POSTS} is declared on ci-report's github template only, {results}")
        if "counter" in m and m["name"] not in PHASED | {RECORD, FALLBACKS, ROUTES}:
            results = [label.get("value") for label in m.get("labels") or [] if label.get("key") == "result"]
            if len(results) != 1 or results[0] not in RESULTS:
                fail(f"{obj}: counter {m['name']} has result {results}, not one of {', '.join(sorted(RESULTS))}")
    for tmpl, results in steps.items():
        by_result = {}
        for m in by_template.get((obj, tmpl), []):
            if m["name"] != "ci_outcomes_total":
                continue
            when = str(m.get("when", ""))
            if FAILED_POD in when and "outputs." in yaml.safe_dump(m):
                fail(f"{obj}/{tmpl}: an Outcome counter for a pod that did not succeed names an output")
            for label in m.get("labels") or []:
                if label.get("key") == "result":
                    by_result.setdefault(label["value"], []).append(when)
        counted = sorted(by_result)
        if counted != sorted(results):
            fail(f"{obj}/{tmpl}: Outcome counters cover results {counted}, not each of "
                 f"{', '.join(sorted(results))} once")
        for result, whens in sorted(by_result.items()):
            arms = sorted((FAILED_POD in w, SUCCEEDED_POD in w) for w in whens)
            if len(whens) > 1 and arms != [(False, True), (True, False)]:
                fail(f"{obj}/{tmpl}: {len(whens)} Outcome counters for {result}, not one, nor one for a pod "
                     "that did not succeed and one for a pod that did")

if FALLBACK_STEP[0] in rendered:
    if sum(m["name"] == FALLBACKS for m in by_template.get(FALLBACK_STEP, [])) != 1:
        fail(f"{'/'.join(FALLBACK_STEP)} declares {FALLBACKS} other than once")
    if FALLBACKS not in wanted:
        fail(f"metrics/outcomes.txt doesn't list {FALLBACKS}")

if "ci-report" in rendered:
    posts = sorted(label["value"] for m in by_template.get(("ci-report", "github"), []) if m["name"] == POSTS
                   for label in m.get("labels") or [] if label.get("key") == "result")
    if posts != sorted(POST_RESULTS):
        fail(f"ci-report/github: {POSTS} covers results {posts}, not each of {', '.join(sorted(POST_RESULTS))} once")
else:
    fail("no WorkflowTemplate ci-report")

print(f"{sum(len(v) for v in by_object.values())} custom metrics in {len(by_object)} objects; "
      f"labels {', '.join(sorted(ALLOWED))}")
obslib.done()
