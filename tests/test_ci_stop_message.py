"""A run told to Stop (the poller's argo-ci/stopped label, the janitor's
argo-ci/janitor-stopped or argo-ci/preempted annotation) has nothing in
workflow.failures, so finish must read those to say "Stopped before it
finished" and not "CI broke: see the run"."""
import re
import subprocess
import unittest
from pathlib import Path
import yaml

ENGINE = Path(__file__).resolve().parents[1] / 'engine'


class Loader(yaml.SafeLoader):
    pass


Loader.add_constructor('tag:yaml.org,2002:value', Loader.construct_yaml_str)


def load(name):
    return yaml.load((ENGINE / name).read_text(), Loader=Loader)


def finish_source():
    github = next(t for t in load('ci-report.yaml')['spec']['templates'] if t['name'] == 'github')
    return github['script']['source']


def stopped(labels='{}', annotations='{}'):
    src = finish_source()
    fn = re.search(r'stopped_on_purpose\(\) \{.*?\n *\}\n', src, re.S)[0]
    r = subprocess.run(['sh', '-c', fn + '\nstopped_on_purpose'], capture_output=True,
                       env={'PATH': '/usr/bin:/bin', 'LABELS': labels, 'ANNOTATIONS': annotations})
    return r.returncode == 0


class StopMessageTests(unittest.TestCase):
    def test_poller_label_means_stopped(self):
        self.assertTrue(stopped(labels='{"argo-ci/stopped":"true","x":"y"}'))

    def test_janitor_annotations_mean_stopped(self):
        self.assertTrue(stopped(annotations='{"argo-ci/janitor-stopped":"1792083600"}'))
        self.assertTrue(stopped(annotations='{"argo-ci/preempted":"1792083600"}'))

    def test_plain_run_is_not_stopped(self):
        self.assertFalse(stopped(labels='{"a":"b"}', annotations='{"c":"d"}'))
        self.assertFalse(stopped(labels='', annotations='not json'))

    def test_both_exit_handlers_pass_labels_and_annotations(self):
        for name in ('repo-ci.yaml', 'repo-ci-vm.yaml'):
            handler = next(t for t in load(name)['spec']['templates'] if t['name'] == 'on-exit')
            params = {p['name']: p['value'] for p in handler['steps'][0][0]['arguments']['parameters']}
            self.assertEqual(params['labels'], '{{workflow.labels}}', name)
            self.assertEqual(params['annotations'], '{{workflow.annotations}}', name)


if __name__ == '__main__':
    unittest.main()
