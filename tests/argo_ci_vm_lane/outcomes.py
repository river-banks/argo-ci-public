"""What the maintainer reads off Argo CI's metrics, for Checks on the VM and Sandbox
Lanes and those offered to a Pull Lane host: each attempt's one Outcome,
each Fallback by reason, Time to Start, how often a broken host is retried.

argo_walk.py walks the rendered templates as Argo does; each test scripts
what the pods do and reads what an outsider sees: the metrics emitted, the
pods started, the pauses, and what the report step was given (ci-report
turns an empty rc into "Did not run"). The VM Run gets its parameters the way
repo-ci hands them over, from repo-ci's rendered create-vm-run.

Usage: outcomes.py RENDERED (run.sh outcomes renders and runs it).
"""
import os
import subprocess
import sys
import tempfile
import unittest

import yaml

import argo_walk

RENDERED = sys.argv.pop(1) if __name__ == "__main__" else None
T0 = 1_790_000_000      # repo-ci, the commit's first Run, is made
VM_CREATED = T0 + 600   # its VM Run is made 10 minutes later
NOW = VM_CREATED + 5    # a Check's pod starts
REPO, SHA = "octo-org/octo-repo", "a" * 40


def templates():
    if not hasattr(templates, "cache"):
        templates.cache = argo_walk.load(RENDERED)
    return templates.cache


def label_scope(labels):
    scope = {f"workflow.labels.{k}": v for k, v in labels.items()}
    scope["workflow.labels"] = scope["workflow.labels.json"] = argo_walk.labels_json(labels)
    return scope


def handoff(repo_ci_labels, sandbox_shares=""):
    """The VM Run repo-ci's create-vm-run makes: (parameters, labels)."""
    t = templates()[("repo-ci", "create-vm-run")]
    scope = {"workflow.name": "ci-octo-repo-0123", "workflow.uid": "uid-0", "workflow.creationTimestamp.s": str(T0),
             "workflow.parameters.repo": REPO, "workflow.parameters.sha": SHA, "workflow.parameters.head": SHA,
             "workflow.parameters.ref": "pull/7/head", "workflow.parameters.attempt": "", "workflow.parameters.only": "",
             "inputs.parameters.checks": "[]", "inputs.parameters.sandbox": "[]", "inputs.parameters.publish": "[]",
             "inputs.parameters.tested": SHA, "inputs.parameters.shares": "", "inputs.parameters.base": "",
             "inputs.parameters.sandbox-shares": sandbox_shares, "inputs.parameters.sandbox-default": "", **label_scope(repo_ci_labels)}
    # The manifest is the script's quoted heredoc; the script fills in the
    # priority it read (0 here) and its PriorityClass.
    src = t["script"]["source"]
    manifest = src.split("<<'MANIFEST'\n", 1)[1].split("\nMANIFEST\n", 1)[0]
    manifest = manifest.replace("__PRIORITY_CLASS__", "").replace("__PRIORITY__", "0")
    vm_run = yaml.safe_load(argo_walk.subst(manifest, scope))
    return ({p["name"]: str(p["value"]) for p in vm_run["spec"]["arguments"]["parameters"]},
            vm_run["metadata"]["labels"])


def vm_run(pods, stopped=False, sandbox_shares=""):
    params, labels = handoff({}, sandbox_shares)
    if stopped:
        labels = {**labels, "argo-ci/stopped": "true"}
    defaults = templates()[("repo-ci-vm", None)]["arguments"]["parameters"]
    params = {**{p["name"]: str(p.get("value", "")) for p in defaults}, **params}
    scope = {"workflow.name": "ci-octo-repo-0123-vm", "workflow.uid": "uid-1",
             "workflow.creationTimestamp.s": str(VM_CREATED), **label_scope(labels),
             **{f"workflow.parameters.{k}": v for k, v in params.items()}}
    return argo_walk.Run(templates(), "repo-ci-vm", scope, Pods(pods), shutdown=stopped)


class Pods:
    """Answers each pod from a queue per template, else the usual answer."""

    def __init__(self, scripted):
        self.scripted = {k: list(v) for k, v in scripted.items()}

    def __call__(self, call):
        queue = self.scripted.get(call["template"])
        answer = queue.pop(0) if queue else USUAL.get(call["template"])
        if answer is None:
            raise argo_walk.Unsupported(f"no answer scripted for pod {call['template']}")
        return answer(call) if callable(answer) else answer


def clock(call):
    """A Check's pod writes its Time to Start and feedback from RUN_CREATED."""
    first = int(call["env"]["RUN_CREATED"])
    return {"time-to-start": NOW - first, "feedback": NOW + 60 - first, "moment": "gate"}


def ran(rc="0", phase="Succeeded"):
    return lambda call: {"phase": phase, "outputs": {"rc": rc, **clock(call)} if phase == "Succeeded" else {}}


def reason(code):
    """The fallback reason the router's own lines give for a fallback code."""
    src = templates()[("pull-lane-router", "route")]["script"]["source"]
    if "# fallback-reason begin" not in src:
        return {}
    block = src.split("# fallback-reason begin")[1].split("# fallback-reason end")[0]
    out = subprocess.run(["sh", "-c", block + '\nprintf %s "$reason"', "sh", code], capture_output=True, text=True, check=True)
    return {"fallback-reason": out.stdout}


def offer(code=None, rc="0", reoffer="", host=""):
    """One offer to the host: run there with rc, or fell back with a router
    code. reoffer: the router's, "yes" for a Check marked fallback: none.
    host: the router's host-state after a no-claim (busy, busy-cap, gone)."""
    def answer(call):
        # Each offer starts at its own second: its Attempt number's.
        at = {"offered-at": str(NOW + int(call["inputs"].get("attempt") or 0))}
        if code:
            return {"phase": "Succeeded", "outputs": {"fallback": code, "rc": "", "why": f"({code})", "reoffer": reoffer,
                                                      "host-state": host, **at, **reason(code)}}
        return {"phase": "Succeeded", "outputs": {"fallback": "", "rc": rc, "reoffer": reoffer, **at, **clock(call)}}
    return answer


USUAL = {
    "stale-gate": {"phase": "Succeeded", "outputs": {"stale": ""}},
    "source": {"phase": "Succeeded", "outputs": {"urls": "", "secret": "s", "minted": str(NOW), "timeout": "600",
                                                 "deadline": "900"}},
    "github": {"phase": "Succeeded"},
    "run-vm": ran(),
    "run-sandbox": ran(),
    "route": offer(),
}
CHECK = {"name": "lint", "file": "lint.sh", "fetch": ""}
SANDBOX = {**CHECK, "image": "alpine", "services": "[]", "group": "", "shard": "", "shards": ""}
# The second of four shards of a Sandbox Check, as repo-ci's clone makes it.
SHARD = {**SANDBOX, "name": "lint-2of4", "group": "lint", "shard": "2", "shards": "4"}


def outcomes(run):
    return sorted((m["labels"]["lane"], m["labels"]["result"]) for m in run.metrics
                  if m["name"] == "ci_outcomes_total" for _ in range(int(m["value"])))


def fallbacks(run):
    return sorted((m["labels"]["lane"], m["labels"]["reason"]) for m in run.metrics
                  if m["name"] == "ci_fallbacks_total" for _ in range(int(m["value"])))


def pods(run, template):
    return [c for c in run.pods if c["template"] == template]


def reports(run):
    return [c["inputs"] for c in pods(run, "github") if c["inputs"].get("action") == "report"]


def observed(run, name, lane):
    return [m["value"] for m in run.metrics if m["name"] == name and m["labels"]["lane"] == lane]


class Fallbacks(unittest.TestCase):
    def test_routed_sandbox_check_that_fell_back_and_passed_is_one_passed_outcome_and_one_fallback(self):
        run = vm_run({"route": [offer("download")]})
        run.call("routed-check", {**SANDBOX, "runon": "pull-host-1"})
        self.assertEqual(outcomes(run), [("sandbox", "passed")])
        self.assertEqual(fallbacks(run), [("pull-host-1", "download")])
        self.assertEqual(reports(run)[-1]["rc"], "0")

    def test_fallback_reasons_follow_the_pull_lane_table(self):
        for code, want in (("no-claim", "no-claim"), ("download", "download"), ("podman", "image-start"),
                           ("agent-error", "router"), ("router-died", "router")):
            run = vm_run({"route": [offer(code)]})
            run.call("routed-check", {**SANDBOX, "runon": "pull-host-1"})
            self.assertEqual(fallbacks(run), [("pull-host-1", want)], code)

    def test_a_sandbox_run_after_a_fallback_that_errors_is_not_retried(self):
        run = vm_run({"route": [offer("download")], "run-sandbox": [ran(phase="Error")] * 4})
        run.call("routed-check", {**SANDBOX, "runon": "pull-host-1"})
        self.assertEqual(len(pods(run, "run-sandbox")), 1)
        self.assertEqual(outcomes(run), [("sandbox", "broke")])
        self.assertEqual(fallbacks(run), [("pull-host-1", "download")])

    def test_a_sandbox_run_after_no_agent_claimed_it_gets_one_ci_retry(self):
        # pull-host-1-runner#143, 3 Dec: no-claim, then the Sandbox Lane pod was
        # pre-empted on a full cluster. No host ever ran it, so it runs again
        # (#1218).
        run = vm_run({"route": [offer("no-claim")], "run-sandbox": [ran(phase="Error")] * 4})
        run.call("routed-check", {**SANDBOX, "runon": "pull-host-1"})
        self.assertEqual(len(pods(run, "run-sandbox")), 2)
        self.assertEqual(outcomes(run), [("sandbox", "broke")] * 2)
        self.assertEqual(fallbacks(run), [("pull-host-1", "no-claim")])

    def test_a_sandbox_check_never_offered_gets_one_ci_retry(self):
        run = vm_run({"run-sandbox": [ran(phase="Error")] * 4})
        run.call("sandbox-check", SANDBOX)
        self.assertEqual(len(pods(run, "run-sandbox")), 2)
        self.assertEqual(outcomes(run), [("sandbox", "broke")] * 2)


class Shards(unittest.TestCase):
    """A sharded Sandbox Check (`# argo-ci shards: N`): each shard runs split
    (CI_SHARD, CI_SHARDS) wherever it runs, and reports under its group, so
    ci-report joins the shards into argo-ci/<group>."""

    def rule(self, lane, runon, shards, publish=""):
        """repo-ci clone's shards rule: (exit code, shards kept, output)."""
        src = templates()[("repo-ci", "clone")]["script"]["source"]
        self.assertIn("# shards-rule begin", src)
        block = src.split("# shards-rule begin")[1].split("# shards-rule end")[0]
        out = subprocess.run(["sh", "-c", 'field() { printf %s "$SHARDS"; }\n' + block + '\nprintf "kept=%s" "$shards"'],
                             env={"PATH": "/usr/bin:/bin", "file": "lint.sh", "name": "lint", "lane": lane,
                                  "runon": runon, "publish": publish, "SHARDS": shards},
                             capture_output=True, text=True)
        return out.returncode, out.stdout.rsplit("kept=", 1)[-1], out.stdout + out.stderr

    def test_the_clone_keeps_shards_on_a_routed_or_unrouted_sandbox_check(self):
        self.assertEqual(self.rule("sandbox", "pull-host-1", "4")[:2], (0, "4"))
        self.assertEqual(self.rule("sandbox", "", "4")[:2], (0, "4"))

    def test_the_clone_keeps_shards_on_a_routed_vm_check_only(self):
        self.assertEqual(self.rule("vm", "pull-host-1-vm", "3")[:2], (0, "3"))
        rc, kept, out = self.rule("vm", "", "3")
        self.assertEqual((rc, kept), (0, ""))
        self.assertIn("running it whole", out)

    def test_the_clone_runs_a_publishing_vm_check_whole_even_on_a_routed_lane(self):
        # vm-publish-check always takes the cluster's one VM and carries no
        # group, shard or shards, so its shards would never join: argo-ci/<name>
        # would stay pending until finish closed it as an error (argo-ci #16).
        rc, kept, out = self.rule("vm", "pull-host-1-vm", "3", publish="library/app")
        self.assertEqual((rc, kept), (0, ""))
        self.assertIn("running it whole", out)

    def test_the_clone_refuses_shards_on_a_plain_check_or_out_of_range(self):
        self.assertEqual(self.rule("plain", "", "3")[0], 1)
        self.assertEqual(self.rule("sandbox", "pull-host-1", "9")[0], 1)

    def test_a_shard_the_host_ran_is_offered_split_and_reports_under_its_group(self):
        run = vm_run({})
        run.call("routed-check", {**SHARD, "runon": "pull-host-1"})
        [route] = pods(run, "route")
        self.assertEqual((route["inputs"]["shard"], route["inputs"]["shards"]), ("2", "4"))
        [report] = reports(run)
        self.assertEqual((report["check"], report["group"]), ("lint-2of4", "lint"))

    def test_a_shard_that_fell_back_still_runs_split_and_reports_under_its_group(self):
        run = vm_run({"route": [offer("download")]})
        run.call("routed-check", {**SHARD, "runon": "pull-host-1"})
        [pod] = pods(run, "run-sandbox")
        self.assertEqual((pod["env"].get("CI_SHARD"), pod["env"].get("CI_SHARDS")), ("2", "4"))
        [report] = reports(run)
        self.assertEqual((report["check"], report["group"]), ("lint-2of4", "lint"))

    def test_a_sandbox_check_runs_the_same_with_or_without_a_share_of_the_lane(self):
        # Every input passes through the share's templates (#50).
        for shares in ("", REPO):
            with self.subTest(shares=shares):
                run = vm_run({"route": [offer("download")]}, sandbox_shares=shares)
                run.call("routed-check", {**SHARD, "runon": "pull-host-1"})
                run.call("sandbox-place", SHARD)
                self.assertEqual([(p["env"].get("CI_SHARD"), p["env"].get("CI_SHARDS")) for p in pods(run, "run-sandbox")],
                                 [("2", "4")] * 2)
                self.assertEqual([(r["check"], r["group"], r.get("attempt-bump")) for r in reports(run)],
                                 [("lint-2of4", "lint", "1"), ("lint-2of4", "lint", "0")])

    def test_a_shard_never_offered_runs_split_and_reports_under_its_group(self):
        run = vm_run({})
        run.call("sandbox-check", SHARD)
        [pod] = pods(run, "run-sandbox")
        self.assertEqual((pod["env"].get("CI_SHARD"), pod["env"].get("CI_SHARDS")), ("2", "4"))
        self.assertEqual(reports(run)[-1]["group"], "lint")

    def test_a_check_run_whole_reports_no_group(self):
        run = vm_run({"route": [offer("download")]})
        run.call("routed-check", {**SANDBOX, "runon": "pull-host-1"})
        self.assertEqual(reports(run)[-1].get("group", ""), "")


class VMReoffers(unittest.TestCase):
    VM = {**CHECK, "image": "golden.qcow2", "runon": "pull-host-1-vm"}

    def test_a_host_that_never_takes_it_gets_three_offers_with_growing_pauses_then_ci_broke(self):
        run = vm_run({"route": [offer("no-claim")] * 20})
        run.call("routed-vm-check", self.VM)
        self.assertEqual(len(pods(run, "route")), 3)
        self.assertEqual([s for _, s in run.pauses], [30, 60])
        self.assertEqual(outcomes(run), [("pull-host-1-vm", "broke")])
        self.assertEqual(fallbacks(run), [("pull-host-1-vm", "no-claim")] * 2)
        [report] = reports(run)
        self.assertEqual(report["rc"], "")  # ci-report: error "Did not run", which rerun.yaml retries once
        self.assertIn("no-claim", report["phases"])
        self.assertIn("3 offers", report["phases"])

    def test_re_offered_twice_then_passed_is_one_passed_outcome_and_two_fallbacks(self):
        run = vm_run({"route": [offer("no-claim"), offer("no-claim"), offer(rc="0")]})
        run.call("routed-vm-check", self.VM)
        self.assertEqual(len(pods(run, "route")), 3)
        self.assertEqual(outcomes(run), [("pull-host-1-vm", "passed")])
        self.assertEqual(fallbacks(run), [("pull-host-1-vm", "no-claim")] * 2)
        self.assertEqual(reports(run)[-1]["rc"], "0")

    def test_the_cap_comes_from_the_overlay_through_the_handoff(self):
        params, _ = handoff({})
        self.assertEqual(params.get("vm-reoffer-cap"), "3")
        self.assertEqual(params.get("vm-busy-wait-seconds"), "3600")


class BusyHost(unittest.TestCase):
    """#1271: a Check with no other place to run (a vm check, or one marked
    `# argo-ci fallback: none`) whose host is alive but full (its Agent holds
    claimed Jobs) is offered again past vm-reoffer-cap, 30s apart, until the
    Overlay's vm-busy-wait-seconds from its first offer. Only then, or when
    the host holds no claimed Job, is it "Did not run", saying which."""
    ROUTED = {**SANDBOX, "runon": "pull-host-1"}
    VM = {**CHECK, "image": "golden.qcow2", "runon": "pull-host-1-vm"}

    def test_a_busy_host_keeps_it_past_the_cap_until_it_claims_it(self):
        run = vm_run({"route": [offer("no-claim", reoffer="yes")] * 2
                      + [offer("no-claim", reoffer="yes", host="busy")] * 3 + [offer(rc="0", reoffer="yes")]})
        run.call("routed-check", self.ROUTED)
        self.assertEqual(len(pods(run, "route")), 6)
        self.assertEqual(pods(run, "run-sandbox"), [])
        self.assertEqual([s for _, s in run.pauses], [30, 60, 30, 30, 30])
        self.assertEqual(outcomes(run), [("pull-host-1", "passed")])
        self.assertEqual(fallbacks(run), [("pull-host-1", "no-claim")] * 5)
        self.assertEqual([r["rc"] for r in reports(run)], ["0"])

    def test_every_re_offer_counts_the_wait_from_the_first_offer(self):
        run = vm_run({"route": [offer("no-claim", reoffer="yes")] * 2
                      + [offer("no-claim", reoffer="yes", host="busy")] + [offer(reoffer="yes")]})
        run.call("routed-check", self.ROUTED)
        routes = [c["inputs"] for c in pods(run, "route")]
        first = str(NOW + int(routes[0]["attempt"]))
        self.assertEqual(len({r["attempt"] for r in routes}), 4)  # each offer its own offered-at
        self.assertEqual({r.get("since") for r in routes[1:]}, {first})
        self.assertEqual({r.get("wait-seconds") for r in routes[1:]}, {"3600"})
        self.assertEqual(routes[0].get("since", ""), "")  # the first offer never waits

    def test_a_host_busy_the_whole_wait_is_did_not_run_saying_so(self):
        run = vm_run({"route": [offer("no-claim", reoffer="yes")] * 2
                      + [offer("no-claim", reoffer="yes", host="busy")] * 2
                      + [offer("no-claim", reoffer="yes", host="busy-cap")] + [offer()] * 3})
        run.call("routed-check", self.ROUTED)
        self.assertEqual(len(pods(run, "route")), 5)
        self.assertEqual(outcomes(run), [("pull-host-1", "broke")])
        self.assertEqual(fallbacks(run), [("pull-host-1", "no-claim")] * 4)
        [report] = reports(run)
        self.assertEqual(report["rc"], "")
        self.assertTrue(report["why"].startswith("Did not run: pull-host-1 stayed busy"), report["why"])
        self.assertIn("busy and took it in none of 5 offers", report["phases"])

    def test_a_host_with_no_agent_working_is_did_not_run_at_the_cap_saying_so(self):
        run = vm_run({"route": [offer("no-claim", reoffer="yes")] * 2
                      + [offer("no-claim", reoffer="yes", host="gone")] + [offer()] * 3})
        run.call("routed-check", self.ROUTED)
        self.assertEqual(len(pods(run, "route")), 3)
        self.assertEqual(outcomes(run), [("pull-host-1", "broke")])
        [report] = reports(run)
        self.assertEqual(report["rc"], "")
        self.assertTrue(report["why"].startswith("Did not run: no Agent on pull-host-1 is working"), report["why"])
        self.assertIn("holds no claimed Job", report["phases"])

    def test_a_busy_vm_host_keeps_a_vm_check_too(self):
        run = vm_run({"route": [offer("no-claim")] * 2 + [offer("no-claim", host="busy")] + [offer(rc="1")]})
        run.call("routed-vm-check", self.VM)
        self.assertEqual(len(pods(run, "route")), 4)
        self.assertEqual(outcomes(run), [("pull-host-1-vm", "failed")])
        self.assertEqual(reports(run)[-1]["rc"], "1")

    def test_a_hung_run_still_stops_at_once_whatever_the_host(self):
        run = vm_run({"route": [offer("no-claim", reoffer="yes"), offer("no-result", reoffer="stop", host="busy")] + [offer()] * 3})
        run.call("routed-check", self.ROUTED)
        self.assertEqual(len(pods(run, "route")), 2)
        self.assertIn("would not help", reports(run)[-1]["phases"])

    def host_state(self, claimed_jobs, since="1000", wait="600", now=1500, claimed=""):
        """The router's host-state after an unclaimed offer, with the lane
        list answering claimed_jobs (None: the list failed)."""
        src = templates()[("pull-lane-router", "route")]["script"]["source"]
        self.assertIn("# host-state begin", src)
        block = src.split("# host-state begin")[1].split("# host-state end")[0]
        with tempfile.TemporaryDirectory() as d:
            block = block.replace("/tmp/host-state", f"{d}/host-state")
            n = "" if claimed_jobs is None else str(claimed_jobs)
            stub = f"lane_claimed() {{ printf %s '{n}'; }}\ndate() {{ echo {now}; }}\n: >{d}/host-state\n"
            env = {"PATH": "/usr/bin:/bin", "SINCE": since, "WAIT_SECONDS": wait, "claimed": claimed}
            subprocess.run(["sh", "-c", stub + block], env=env, check=True)
            with open(f"{d}/host-state") as f:
                return f.read().strip()

    def test_the_router_tells_busy_from_gone(self):
        self.assertEqual(self.host_state(3), "busy")                 # 100 s of the wait left
        self.assertEqual(self.host_state(3, now=1600), "busy-cap")   # the wait is used up
        self.assertEqual(self.host_state(0), "gone")
        self.assertEqual(self.host_state(None), "")                  # could not tell: the old cap
        self.assertEqual(self.host_state(3, since=""), "")           # a first offer never waits
        self.assertEqual(self.host_state(3, claimed="1"), "")        # it was claimed after all
        self.assertEqual(self.host_state(3, wait="soon"), "busy-cap")
        self.assertEqual(self.host_state(3, wait="0"), "busy-cap")   # 0: stop at the cap, as before


class NoSandboxFallback(unittest.TestCase):
    """A routed sandbox Check marked `# argo-ci fallback: none` (#1124): the
    Sandbox Lane's download has no git history, so such a Check fails or
    times out there whatever the PR changed. A no-claim offers it to the host
    again, as a vm check is, and it never runs in the cluster."""
    ROUTED = {**SANDBOX, "runon": "pull-host-1"}

    def test_a_host_that_never_takes_it_gets_three_offers_then_did_not_run(self):
        run = vm_run({"route": [offer("no-claim", reoffer="yes")] * 20})
        run.call("routed-check", self.ROUTED)
        self.assertEqual(len(pods(run, "route")), 3)
        self.assertEqual(pods(run, "run-sandbox"), [])
        self.assertEqual([s for _, s in run.pauses], [30, 60])
        self.assertEqual(outcomes(run), [("pull-host-1", "broke")])
        self.assertEqual(fallbacks(run), [("pull-host-1", "no-claim")] * 2)
        [report] = reports(run)
        self.assertEqual(report["rc"], "")  # "Did not run", which rerun.yaml retries once
        self.assertIn("3 offers", report["phases"])

    def test_claimed_on_the_second_offer_is_the_hosts_result(self):
        run = vm_run({"route": [offer("no-claim", reoffer="yes"), offer(rc="1", reoffer="yes")]})
        run.call("routed-check", self.ROUTED)
        self.assertEqual(len(pods(run, "route")), 2)
        self.assertEqual(pods(run, "run-sandbox"), [])
        self.assertEqual(outcomes(run), [("pull-host-1", "failed")])
        self.assertEqual(reports(run)[-1]["rc"], "1")

    def test_the_re_offer_carries_the_checks_services_and_shard(self):
        svc = '[{"name": "db", "image": "postgres", "env": [], "command": []}]'
        run = vm_run({"route": [offer("no-claim", reoffer="yes"), offer(reoffer="yes")]})
        run.call("routed-check", {**SHARD, "runon": "pull-host-1", "services": svc})
        second = pods(run, "route")[1]["inputs"]
        self.assertEqual((second["services"], second["shard"], second["shards"]), (svc, "2", "4"))
        self.assertEqual(reports(run)[-1]["group"], "lint")

    def test_a_hung_run_is_did_not_run_at_once_not_offered_again(self):
        # Backup review on #1212: no-result costs timeout + 10 min an offer,
        # holding the route slot; another offer would only repeat it.
        run = vm_run({"route": [offer("no-result", reoffer="stop")] * 5})
        run.call("routed-check", self.ROUTED)
        self.assertEqual(len(pods(run, "route")), 1)
        self.assertEqual(pods(run, "run-sandbox"), [])
        self.assertEqual(run.pauses, [])
        [report] = reports(run)
        self.assertEqual(report["rc"], "")
        self.assertIn("no-result", report["phases"])
        self.assertEqual(outcomes(run), [("pull-host-1", "broke")])
        self.assertEqual(fallbacks(run), [])

    def test_a_re_offer_that_hangs_stops_there(self):
        run = vm_run({"route": [offer("no-claim", reoffer="yes"), offer("no-result", reoffer="stop")] + [offer()] * 3})
        run.call("routed-check", self.ROUTED)
        self.assertEqual(len(pods(run, "route")), 2)
        self.assertEqual(pods(run, "run-sandbox"), [])
        [report] = reports(run)
        self.assertEqual(report["rc"], "")
        self.assertIn("would not help: no-result", report["phases"])
        self.assertEqual(outcomes(run), [("pull-host-1", "broke")])
        self.assertEqual(fallbacks(run), [("pull-host-1", "no-claim")])

    def reoffer_after(self, code):
        """The router's reoffer after fallback CODE, for a fallback: none Check."""
        src = templates()[("pull-lane-router", "route")]["script"]["source"]
        self.assertIn("# reoffer-stop begin", src)
        block = src.split("# reoffer-stop begin")[1].split("# reoffer-stop end")[0]
        with tempfile.TemporaryDirectory() as d:
            with open(f"{d}/reoffer", "w") as f:
                f.write("yes\n")
            block = block.replace("/tmp/reoffer", f"{d}/reoffer")
            subprocess.run(["sh", "-c", f"set -- {code}\n{block}"], env={"PATH": "/usr/bin:/bin"}, check=True)
            with open(f"{d}/reoffer") as f:
                return f.read().strip()

    def test_only_reasons_a_later_offer_may_not_hit_are_offered_again(self):
        for code in ("no-claim", "refused", "download", "podman", "agent-error", "router-died", "no-link"):
            self.assertEqual(self.reoffer_after(code), "yes", code)
        for code in ("no-result", "bad-timeout", "bad-services", "no-tools"):
            self.assertEqual(self.reoffer_after(code), "stop", code)

    def test_a_check_without_the_header_still_falls_back_to_the_sandbox_lane(self):
        run = vm_run({"route": [offer("no-claim")]})
        run.call("routed-check", self.ROUTED)
        self.assertEqual(len(pods(run, "route")), 1)
        self.assertEqual(len(pods(run, "run-sandbox")), 1)

    def reoffer(self, header):
        """The router's reoffer for a Check file with this header line."""
        src = templates()[("pull-lane-router", "route")]["script"]["source"]
        self.assertIn("# reoffer begin", src)
        block = src.split("# reoffer begin")[1].split("# reoffer end")[0]
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(f"{d}/ci-checks")
            with open(f"{d}/ci-checks/x.sh", "w") as f:
                f.write(f"# argo-ci lane: sandbox\n{header}\nset -eu\n")
            block = block.replace("/ci-checks/", f"{d}/ci-checks/").replace("/tmp/reoffer", f"{d}/reoffer")
            subprocess.run(["sh", "-c", block], env={"PATH": "/usr/bin:/bin", "FILE": "x.sh"}, check=True)
            with open(f"{d}/reoffer") as f:
                return f.read().strip()

    def test_the_router_reads_the_header(self):
        self.assertEqual(self.reoffer("# argo-ci fallback: none"), "yes")
        self.assertEqual(self.reoffer("# argo-ci fallback:none "), "yes")
        self.assertEqual(self.reoffer("# argo-ci history: full"), "")
        self.assertEqual(self.reoffer("# fallback: none"), "")

    def rule(self, lane, runon, value, routed=None):
        """repo-ci clone's fallback rule: its exit code and output (and, with
        routed, the lane it found unrouted). routed: runon after run-on-lanes."""
        src = templates()[("repo-ci", "clone")]["script"]["source"]
        self.assertIn("# fallback-rule begin", src)
        block = src.split("# fallback-rule begin")[1].split("# fallback-rule end")[0]
        fields = 'field() { case "$1" in fallback) printf %s "$FB" ;; run-on) printf %s "$RUNON" ;; esac; }\n'
        out = subprocess.run(["sh", "-c", fields + block + '\nprintf "unrouted=%s" "$unrouted"'],
                             capture_output=True, text=True,
                             env={"PATH": "/usr/bin:/bin", "file": "x.sh", "lane": lane, "RUNON": runon, "FB": value,
                                  "runon": runon if routed is None else routed})
        if routed is not None:
            return out.returncode, out.stdout.rsplit("unrouted=", 1)[-1]
        return out.returncode, out.stdout + out.stderr

    def test_the_clone_takes_none_only_on_a_routed_sandbox_check(self):
        self.assertEqual(self.rule("sandbox", "pull-host-1", "none")[0], 0)
        self.assertEqual(self.rule("sandbox", "pull-host-1", "")[0], 0)
        self.assertEqual(self.rule("vm", "", "")[0], 0)
        rc, out = self.rule("sandbox", "", "none")
        self.assertEqual(rc, 1)
        self.assertIn("needs a sandbox check with run-on", out)
        self.assertEqual(self.rule("vm", "pull-host-1", "none")[0], 1)
        rc, out = self.rule("sandbox", "pull-host-1", "sometimes")
        self.assertEqual(rc, 1)
        self.assertIn("fallback must be none", out)

    def test_an_unrouted_lane_leaves_it_not_run_rather_than_in_the_sandbox_lane(self):
        # Codex on #1212: with pull-host-1 out of run-on-lanes, runon is cleared and
        # the Check would go straight to sandbox-check.
        self.assertEqual(self.rule("sandbox", "pull-host-1", "none", routed=""), (0, "pull-host-1"))
        self.assertEqual(self.rule("sandbox", "pull-host-1", "none", routed="pull-host-1"), (0, ""))
        self.assertEqual(self.rule("sandbox", "pull-host-1", "", routed=""), (0, ""))


class Handoff(unittest.TestCase):
    def test_the_vm_run_carries_the_push_time_of_its_first_run(self):
        _, labels = handoff({"argo-ci/pushed-at": "1789999990"})
        self.assertEqual(labels.get("argo-ci/pushed-at"), "1789999990")

    def test_a_first_run_with_no_push_time_still_hands_over(self):
        _, labels = handoff({})
        self.assertIn(labels.get("argo-ci/pushed-at", ""), ("", None))

    def test_the_vm_run_does_not_mark_again_what_its_parent_marked_pending(self):
        # CI speed 24 (#969): repo-ci's clone marks every Check pending, so
        # the vm run's own pending step (one more pod before the first
        # route) is skipped.
        params, _ = handoff({})
        self.assertEqual(params.get("pending-posted"), "1")
        first = templates()[("repo-ci-vm", "vm-checks")]["steps"][0][0]
        self.assertEqual(first["name"], "pending")
        self.assertEqual(first.get("when"), "'{{workflow.parameters.pending-posted}}' == ''")


class Stopped(unittest.TestCase):
    def test_a_check_the_stale_gate_superseded_is_stopped_not_broke(self):
        run = vm_run({"stale-gate": [{"phase": "Succeeded", "outputs": {"stale": "bbbbbbb"}}]})
        run.call("vm-check", CHECK)
        self.assertEqual(outcomes(run), [("vm", "stopped")])
        self.assertEqual(pods(run, "run-vm"), [])
        self.assertTrue(reports(run)[-1]["why"].startswith("superseded by "))

    def test_a_run_the_poller_stopped_is_stopped_not_broke(self):
        run = vm_run({"run-vm": [ran(phase="Failed")]}, stopped=True)
        run.call("vm-check", CHECK)
        self.assertEqual(outcomes(run), [("vm", "stopped")])

    def test_a_routed_offer_on_a_stopped_run_is_stopped_not_broke(self):
        run = vm_run({"route": [{"phase": "Failed"}]}, stopped=True)
        run.call("routed-check", {**SANDBOX, "runon": "pull-host-1"})
        self.assertEqual(outcomes(run), [("pull-host-1", "stopped")])

    def test_a_routed_offer_killed_before_its_outputs_were_saved_is_still_stopped(self):
        # 23 Nov 2026 (#824): 11 of 44 route pods in stopped Runs ended with no
        # output parameters, and Argo dropped every metric naming one.
        run = vm_run({"route": [{"phase": "Failed", "outputs": None}]}, stopped=True)
        run.call("routed-check", {**SANDBOX, "runon": "pull-host-1"})
        self.assertEqual(outcomes(run), [("pull-host-1", "stopped")])

    def test_a_routed_offer_whose_pod_died_without_outputs_counts_as_one_that_saved_them(self):
        def run_with(route):
            run = vm_run({"route": [route]})
            run.call("routed-check", {**SANDBOX, "runon": "pull-host-1"})
            return outcomes(run)
        self.assertIn(("pull-host-1", "broke"), run_with({"phase": "Error"}))
        self.assertEqual(run_with({"phase": "Error", "outputs": None}), run_with({"phase": "Error"}))


class CloneRetry(unittest.TestCase):
    """repo-ci's clone gets one retry, but not when the PR has moved past its
    commit: that fails the same way every try, and a retry only holds a pod
    of the argo-ci quota (#837)."""

    def moved_past(self, head):
        """clone's moved-past lines, run under sh: (exit code, stderr)."""
        src = templates()[("repo-ci", "clone")]["script"]["source"]
        self.assertIn("# moved-past begin", src)
        block = src.split("# moved-past begin")[1].split("# moved-past end")[0]
        out = subprocess.run(["sh", "-c", block], env={"PATH": "/usr/bin:/bin", "n": "7", "SHA": SHA, "head": head},
                             capture_output=True, text=True)
        return out.returncode, out.stderr

    def clone_pods(self, *answers):
        scope = {"workflow.name": "ci-octo-repo-0123", "workflow.uid": "uid-0", "workflow.creationTimestamp.s": str(T0),
                 "workflow.parameters.repo": REPO, "workflow.parameters.sha": SHA,
                 "workflow.parameters.ref": "pull/7", "workflow.parameters.attempt": "", "workflow.parameters.only": "",
                 "workflow.parameters.vm-lane": ""}
        run = argo_walk.Run(templates(), "repo-ci", scope, Pods({"clone": list(answers)}))
        run.call("clone", {})
        return len(pods(run, "clone"))

    def test_a_clone_the_pr_moved_past_is_not_retried(self):
        rc, err = self.moved_past("b" * 40)
        self.assertIn("has moved past", err)
        self.assertNotEqual(rc, 0)
        self.assertEqual(self.clone_pods(*[{"phase": "Failed", "exitCode": rc}] * 2), 1)

    def test_a_clone_on_the_pr_head_goes_on(self):
        self.assertEqual(self.moved_past(SHA)[0], 0)

    def test_a_clone_that_failed_otherwise_gets_its_one_retry(self):
        for rc in (1, 128):
            self.assertEqual(self.clone_pods(*[{"phase": "Failed", "exitCode": rc}] * 3), 2, rc)

    def test_a_clone_pod_that_ended_with_no_exit_code_gets_its_one_retry(self):
        self.assertEqual(self.clone_pods(*[{"phase": "Error"}] * 3), 2)


class TimeToStart(unittest.TestCase):
    """From the commit's first Run (repo-ci, made 600 s before the VM Run)."""

    def check(self, template, inputs, lane, scripted=None):
        run = vm_run(scripted or {})
        run.call(template, inputs)
        for name in ("ci_time_to_start_seconds", "ci_check_feedback_seconds"):
            values = observed(run, name, lane)
            self.assertEqual(len(values), 1, (name, lane))
            self.assertGreaterEqual(values[0], 600, (name, lane))
        return run

    def test_vm_lane(self):
        run = self.check("vm-check", CHECK, "vm")
        self.assertEqual(outcomes(run), [("vm", "passed")])

    def test_sandbox_lane(self):
        self.check("sandbox-check", SANDBOX, "sandbox")

    def test_pull_lane(self):
        self.check("routed-check", {**SANDBOX, "runon": "pull-host-1"}, "pull-host-1")


class StepsOutputs(unittest.TestCase):
    """A steps template's outputs (#1266), as routed-offer declares them:
    a named step's output, else the default, else the template errors."""

    G = {"workflow.name": "ci-octo-repo-0123"}

    def walk(self, default, skip):
        out = {"name": "rc", "valueFrom": {"parameter": "{{steps.check.outputs.parameters.rc}}"}}
        if default is not None:
            out["valueFrom"]["default"] = default
        ts = {
            ("w", "offer"): {"name": "offer", "outputs": {"parameters": [out]}, "steps": [[
                {"name": "check", "template": "pod", "when": "'yes' == 'no'" if skip else "'yes' == 'yes'"}]]},
            ("w", "pod"): {"name": "pod", "script": {"source": "true"}, "outputs": {"parameters": [
                {"name": "rc", "valueFrom": {"path": "/tmp/rc"}}]}},
        }
        pods = lambda call: {"phase": "Succeeded", "outputs": {"rc": "0"}}
        return argo_walk.Run(ts, "w", self.G, pods).call("offer", {})

    def test_a_step_that_ran_gives_its_output(self):
        node = self.walk("9", skip=False)
        self.assertEqual((node.phase, node.outputs), ("Succeeded", {"rc": "0"}))

    def test_a_skipped_step_gives_the_default(self):
        node = self.walk("9", skip=True)
        self.assertEqual((node.phase, node.outputs), ("Succeeded", {"rc": "9"}))

    def test_a_skipped_step_with_no_default_errors(self):
        self.assertEqual(self.walk(None, skip=True).phase, "Error")

    def test_an_output_not_from_a_parameter_is_unsupported(self):
        ts = {("w", "offer"): {"name": "offer", "steps": [], "outputs": {"parameters": [
            {"name": "rc", "valueFrom": {"expression": "1"}}]}}}
        with self.assertRaises(argo_walk.Unsupported):
            argo_walk.Run(ts, "w", self.G, lambda c: None).call("offer", {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
