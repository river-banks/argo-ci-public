"""ci-watch counts every waiting Run and VM Run of the CI templates in the
Backlog and the Wait, whether the poller started it or a person did (#200).

ci-watch.sh's scrape() runs against a stub Kubernetes API that serves
tests/fixtures/ci-watch/workflows.json and applies label selectors the way
the API server does, with ci-watch's settings from watch.yaml.
"""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / 'engine'
FIXTURE = ROOT / 'tests/fixtures/ci-watch/workflows.json'
NOW = 1792141200  # 2026-10-16T09:00:00Z

# The stub API: argv is kube()'s, the URL last. Workflows come from the
# fixture, filtered by the URL's labelSelector (exists, =, !=); metadata
# only when asked for PartialObjectMetadataList. Everything else is empty.
API_STUB = r'''
import json, sys, urllib.parse
args, url = sys.argv[2:], sys.argv[-1]
q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
items = []
if "/workflows" in url:
    items = json.load(open(sys.argv[1]))["items"]
    for term in (q.get("labelSelector") or [""])[0].split(","):
        if not term:
            continue
        def keep(labels, term=term):
            if "!=" in term:
                k, v = term.split("!=")
                return labels.get(k) != v
            if "=" in term:
                k, v = term.split("=")
                return labels.get(k) == v
            return term in labels
        items = [i for i in items if keep(i["metadata"].get("labels") or {})]
    if any("PartialObjectMetadataList" in a for a in args):
        items = [{"metadata": i["metadata"]} for i in items]
print(json.dumps({"items": items} if "/configmaps/" not in url else {"data": {}}))
'''


def watch_env():
    """ci-watch's literal settings from its Deployment in watch.yaml."""
    deploy = next(d for d in yaml.safe_load_all((ENGINE / 'watch.yaml').read_text())
                  if d and d['kind'] == 'Deployment')
    env = deploy['spec']['template']['spec']['containers'][0]['env']
    return {e['name']: e['value'] for e in env if 'value' in e}


def scrape(fixture):
    script = (ENGINE / 'watch/ci-watch.sh').read_text()
    body = re.search(r'^PAGE=.*?^scrape\(\) \{\n.*?^\}\n', script, re.S | re.M)[0]
    with tempfile.TemporaryDirectory() as d:
        Path(d, 'api.py').write_text(API_STUB)
        Path(d, 'workflows.json').write_text(json.dumps(fixture))
        stub = f'kube() {{ {sys.executable} {d}/api.py {d}/workflows.json "$@"; }}\n' \
               f'date() {{ echo {NOW}; }}\n'
        env = {**os.environ, **watch_env(), 'NAMESPACE': 'argo-ci', 'LIMITS': '',
               'STATE': str(Path(d, 'idle.json')), 'LAST_OK': str(Path(d, 'last-ok.json')), 'SVC_STATE': str(Path(d, 'svc.json')), 'DONE_STATE': str(Path(d, 'done.json')),
               'CRON_COMPONENTS': 'github-poller=poller ci-janitor=janitor', 'API': 'https://api'}
        out = subprocess.run(['sh', '-c', stub + body + 'scrape'], env=env, text=True,
                             capture_output=True, check=True).stdout
    return dict(line.rsplit(' ', 1) for line in out.splitlines() if not line.startswith('#'))


def fixture(drop=()):
    doc = json.loads(FIXTURE.read_text())
    doc['items'] = [i for i in doc['items'] if i['metadata']['name'] not in drop]
    return doc


class BacklogTests(unittest.TestCase):
    def test_hand_submitted_run_counts_in_the_backlog(self):
        with_hand = scrape(fixture())
        without = scrape(fixture(drop=['ci-by-hand']))
        self.assertEqual(with_hand['argo_ci_runs{phase="Pending"}'], '3')
        self.assertEqual(without['argo_ci_runs{phase="Pending"}'], '2')
        self.assertEqual(with_hand['argo_ci_vm_runs{phase="Pending"}'], '1')

    def test_oldest_hand_submitted_run_sets_the_wait(self):
        m = scrape(fixture())
        self.assertEqual(m['argo_ci_oldest_pending_seconds'], '3600')
        self.assertEqual(m['argo_ci_oldest_vm_pending_seconds'], '1800')
        self.assertEqual(scrape(fixture(drop=['ci-by-hand']))['argo_ci_oldest_pending_seconds'], '600')

    def test_runs_of_other_workflows_and_finished_runs_dont_count(self):
        m = scrape(fixture(drop=['ci-poller-run', 'ci-by-hand', 'ci-earlier-by-hand-vm']))
        self.assertEqual(m['argo_ci_runs{phase="Pending"}'], '0')
        self.assertEqual(m['argo_ci_runs{phase="Running"}'], '0')
        self.assertEqual(m['argo_ci_oldest_pending_seconds'], '0')


if __name__ == '__main__':
    unittest.main()
