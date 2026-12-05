"""finish in a run of only some Checks (repo-ci's `only`, docs/direct-route.md
"Checks only the cluster runs"): the pull host owns the commit and has posted
"<name>: needs the cluster" on the Checks it hands over. When the cluster's run
breaks before it marks them pending (a clone that fails on a conflict, say),
finish must still close each of them, or route_gate keeps answering "subset",
the poller starts the run again at every poll, and the pull host waits for a
result that never comes (Codex review of #1264). argo-ci/all stays the pull
host's.

Runs ci-report's real github step (ci-report.yaml) and the ci-scripts helpers
(scripts.yaml) against the VM Lane test's fake GitHub, with no cluster.
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / "engine"
FAKE = ROOT / "tests/argo_ci_vm_lane/fake_github.py"
REPO, SHA = "octo-org/octo-repo", "b" * 40
RUN_URL = "http://argo.example.org/workflows/argo-ci/ci-octo-repo-subset?uid=uid-subset"
NEEDS = "pull-host-1: needs the cluster"


class Loader(yaml.SafeLoader):
    pass


Loader.add_constructor("tag:yaml.org,2002:value", Loader.construct_yaml_str)


def docs(name):
    return [d for d in yaml.load_all((ENGINE / name).read_text(), Loader=Loader) if d]


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SubsetFinish(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        t = Path(cls.tmp.name)
        scripts, app = t / "ci-scripts", t / "github-app"
        scripts.mkdir()
        app.mkdir()
        (app / "token").write_text("test-token")

        def local(text):
            return text.replace("/ci-scripts/", f"{scripts}/").replace("/github-app", str(app))

        cm = next(d for d in docs("scripts.yaml") if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "ci-scripts")
        for k, v in cm["data"].items():
            (scripts / k).write_text(local(v))
        tpl = next(d for d in docs("ci-report.yaml") if d["kind"] == "WorkflowTemplate" and d["metadata"]["name"] == "ci-report")
        github = next(x for x in tpl["spec"]["templates"] if x["name"] == "github")
        cls.step = t / "github-step.sh"
        cls.step.write_text(local(github["script"]["source"]))
        cls.port = free_port()
        cls.fake = subprocess.Popen([sys.executable, str(FAKE), str(cls.port)])
        cls.api = f"http://127.0.0.1:{cls.port}"
        for _ in range(50):
            try:
                urllib.request.urlopen(cls.api + "/user", timeout=1)
                break
            except OSError:
                time.sleep(0.1)

    @classmethod
    def tearDownClass(cls):
        cls.fake.terminate()
        cls.fake.wait()
        cls.tmp.cleanup()

    def setUp(self):
        urllib.request.urlopen(urllib.request.Request(self.api + "/_test/reset", data=b"{}", method="POST"))

    def post(self, context, state, description, target_url=""):
        req = urllib.request.Request(
            f"{self.api}/repos/{REPO}/statuses/{SHA}", method="POST",
            data=json.dumps({"context": context, "state": state, "description": description,
                             "target_url": target_url}).encode(),
            headers={"Authorization": "Bearer test-token", "Content-Type": "application/json"})
        urllib.request.urlopen(req)

    def statuses(self):
        with urllib.request.urlopen(f"{self.api}/_test/statuses/{SHA}") as r:
            return json.load(r)

    def newest(self):
        out = {}
        for s in self.statuses():
            out[s["context"]] = s
        return out

    # repo-ci's finish-only passes its vm run as handoff; with none made, Argo
    # leaves the reference as written.
    NO_VM_RUN = "{{workflow.outputs.parameters.vm-run}}"

    def finish(self, run, failures="[]", only="", handoff=NO_VM_RUN, checks="[]"):
        env = {"PATH": os.environ["PATH"], "HOME": self.tmp.name, "GITHUB_API": self.api,
               "REPO": REPO, "SHA": SHA, "REF": "pull/7/head", "ACTION": "finish", "CHECKS": checks,
               "SANDBOX_CHECKS": "[]", "PUBLISH_CHECKS": "[]", "CHECK": "", "GROUP": "", "RC": "",
               "RUN": run, "WHY": "", "PHASES": "", "FAILURES": failures, "LABELS": "{}",
               "ANNOTATIONS": "{}", "HANDOFF": handoff, "PARENT_URL": "", "ONLY": only,
               "TARGET_URL": RUN_URL, "DIRECT_ROUTE_LOGIN": "", "TMPDIR": self.tmp.name}
        return subprocess.run(["sh", str(self.step)], env=env, capture_output=True, text=True, timeout=60)

    def handed_over(self):
        # The pull host's claim and its hand-over of two Checks; one more it runs itself.
        self.post("argo-ci/all", "pending", "pull-host-1: claimed 13:00:00Z")
        self.post("argo-ci/vault-plan", "pending", NEEDS)
        self.post("argo-ci/openbao-e2e", "pending", NEEDS)
        self.post("argo-ci/lint", "success", "pull-host-1: passed")

    def test_broke_before_marking_closes_the_handed_over_checks(self):
        self.handed_over()
        failures = json.dumps([{"displayName": "clone", "message": "merge conflict with main",
                                "finishedAt": "2026-12-03T13:00:05Z"}])
        r = self.finish("Failed", failures, only="vault-plan openbao-e2e")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        n = self.newest()
        for c in ("argo-ci/vault-plan", "argo-ci/openbao-e2e"):
            self.assertEqual(n[c]["state"], "error", n[c])
            self.assertTrue(n[c]["description"].startswith("Did not finish. CI broke at clone"), n[c])
            self.assertEqual(n[c]["target_url"], RUN_URL)
        # The pull host's own Check and its claim are left alone.
        self.assertEqual(n["argo-ci/lint"]["description"], "pull-host-1: passed")
        self.assertEqual(n["argo-ci/all"]["description"], "pull-host-1: claimed 13:00:00Z")

    def test_finished_run_posts_nothing_more_on_its_checks(self):
        self.handed_over()
        self.post("argo-ci/vault-plan", "success", "passed", RUN_URL)
        self.post("argo-ci/openbao-e2e", "failure", "failed", RUN_URL)
        before = len(self.statuses())
        r = self.finish("Failed", only="vault-plan openbao-e2e")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        n = self.newest()
        self.assertEqual(n["argo-ci/vault-plan"]["state"], "success")
        self.assertEqual(n["argo-ci/openbao-e2e"]["state"], "failure")
        self.assertEqual(n["argo-ci/all"]["description"], "pull-host-1: claimed 13:00:00Z")
        new = [s["context"] for s in self.statuses()[before:]]
        self.assertNotIn("argo-ci/vault-plan", new)
        self.assertNotIn("argo-ci/openbao-e2e", new)

    def test_a_run_that_succeeded_leaves_a_check_with_no_status_alone(self):
        # repo-ci answers each handed-over Check it skips with "Skipped: ...";
        # finish never turns a succeeded run's Check into "CI broke".
        self.handed_over()
        self.post("argo-ci/vault-plan", "success", "passed", RUN_URL)
        before = len(self.statuses())
        r = self.finish("Succeeded", only="vault-plan openbao-e2e")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        new = [s for s in self.statuses()[before:] if s["context"] in ("argo-ci/vault-plan", "argo-ci/openbao-e2e")]
        self.assertEqual(new, [])
        self.assertEqual(self.newest()["argo-ci/openbao-e2e"]["description"], NEEDS)

    def test_a_vm_check_whose_vm_run_was_never_made_is_closed(self):
        # Backup review of #1264: with handoff always "direct-route", the close
        # loop skipped the vm Checks even when create-vm-run failed, and they
        # stayed "Waiting to run" for ever.
        self.handed_over()
        self.post("argo-ci/vault-plan", "success", "passed", RUN_URL)
        self.post("argo-ci/openbao-e2e", "pending", "Waiting to run", RUN_URL)
        failures = json.dumps([{"displayName": "create-vm-run", "message": "admission webhook refused it",
                                "finishedAt": "2026-12-03T13:00:05Z"}])
        r = self.finish("Failed", failures, only="vault-plan openbao-e2e",
                        checks=json.dumps([{"name": "openbao-e2e", "lane": "vm"}]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        n = self.newest()
        self.assertEqual(n["argo-ci/openbao-e2e"]["state"], "error", n["argo-ci/openbao-e2e"])
        self.assertTrue(n["argo-ci/openbao-e2e"]["description"].startswith("Did not finish. CI broke at create-vm-run"))
        self.assertEqual(n["argo-ci/vault-plan"]["state"], "success")
        self.assertEqual(n["argo-ci/all"]["description"], "pull-host-1: claimed 13:00:00Z")

    def test_a_vm_check_handed_to_a_vm_run_is_left_to_it(self):
        self.handed_over()
        self.post("argo-ci/vault-plan", "success", "passed", RUN_URL)
        self.post("argo-ci/openbao-e2e", "pending", "Waiting to run", RUN_URL)
        before = len(self.statuses())
        r = self.finish("Succeeded", only="vault-plan openbao-e2e", handoff="ci-octo-repo-subset-vm",
                        checks=json.dumps([{"name": "openbao-e2e", "lane": "vm"}]))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        new = [s["context"] for s in self.statuses()[before:]]
        self.assertNotIn("argo-ci/openbao-e2e", new)
        self.assertNotIn("argo-ci/all", new)

    def test_argo_ci_all_is_never_posted_with_no_vm_run(self):
        self.handed_over()
        self.post("argo-ci/vault-plan", "success", "passed", RUN_URL)
        self.post("argo-ci/openbao-e2e", "success", "passed", RUN_URL)
        before = len(self.statuses())
        r = self.finish("Succeeded", only="vault-plan openbao-e2e")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("argo-ci/all", [s["context"] for s in self.statuses()[before:]])
        self.assertIn("left to the pull host", r.stdout)

    def test_a_name_that_is_not_a_check_name_is_not_posted(self):
        self.handed_over()
        r = self.finish("Failed", only="vault-plan ../x")
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertNotIn("argo-ci/../x", self.newest())


class FinishOnlyWiring(unittest.TestCase):
    def test_finish_only_hands_its_vm_run_and_only_to_ci_report(self):
        tpl = next(d for d in docs("repo-ci.yaml") if d["kind"] == "WorkflowTemplate")
        on_exit = next(x for x in tpl["spec"]["templates"] if x["name"] == "on-exit")
        step = next(s for group in on_exit["steps"] for s in group if s["name"] == "finish-only")
        p = {x["name"]: x["value"] for x in step["arguments"]["parameters"]}
        self.assertEqual(p["handoff"], "{{workflow.outputs.parameters.vm-run}}")
        self.assertEqual(p["only"], "{{workflow.parameters.only}}")


if __name__ == "__main__":
    unittest.main()
