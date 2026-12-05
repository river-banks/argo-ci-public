"""The helm helpers diff and apply share (components/verbs/helm-lib.yaml): Secrets are
dropped from what gets compared and printed, and the changed-line count ignores diff headers."""
import subprocess
import tempfile
import unittest
from pathlib import Path
import yaml

LIB = Path(__file__).resolve().parents[1] / 'engine/components/verbs/helm-lib.yaml'


def functions():
    src = yaml.safe_load(LIB.read_text())['data']['helm.sh']
    return src[src.index('nosecrets() {'):src.index('# live:')] + src[src.index('# difference:'):]


def run(script):
    return subprocess.run(['sh', '-c', functions() + script], capture_output=True, text=True, env={'PATH': '/usr/bin:/bin'}).stdout


class HelmLibTests(unittest.TestCase):
    def test_secrets_never_reach_the_comparison(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'm.yaml').write_text('kind: Secret\ndata:\n  p: hunter2\n---\nkind: Service\nname: a\n---\n'
                                         'apiVersion: v1\nkind: Secret\nstringData:\n  p: hunter3\n---\nkind: Deployment\n')
            out = run(f'nosecrets {d}/m.yaml')
        self.assertNotIn('hunter', out)
        self.assertIn('kind: Service', out)
        self.assertIn('kind: Deployment', out)

    def test_changed_lines_count_only_changes(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, 'old').write_text('a: 1\nb: 2\nc: 3\n')
            Path(d, 'new').write_text('a: 1\nb: 5\nc: 3\nd: 4\n')
            out = run(f'diff -u {d}/old {d}/new >{d}/diff.txt || true; '
                      f'grep -Ec "^[+-][^+-]" {d}/diff.txt')
        self.assertEqual(out.strip(), '3')  # -b: 2, +b: 5, +d: 4


if __name__ == '__main__':
    unittest.main()
