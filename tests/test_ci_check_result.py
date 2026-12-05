"""check-result.sh keeps a passing Check's `case-seconds NAME SECONDS` lines in
the run's log output, which rebalances a sharded Check. A log with CRLF line
ends (5 Nov 2026: three shards passed and the run's log output was empty)
still yields them."""
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml

ENGINE = Path(__file__).resolve().parents[1] / 'engine'


def kept(check_log):
    script = yaml.safe_load((ENGINE / 'scripts.yaml').read_text())['data']['check-result.sh']
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / 'check.log').write_text(check_log, newline='')
        subprocess.run(['sh', '-c', script.replace('/tmp/', f'{tmp}/'), 'sh', '0'], check=True)
        return (tmp / 'log').read_text()


class CaseSecondsTests(unittest.TestCase):
    def test_lines_are_kept_and_others_dropped(self):
        self.assertEqual(kept('x\ncase-seconds a-b 12\ncase-seconds c 3\nrun.sh: all passed\n'),
                         'case-seconds a-b 12\ncase-seconds c 3\n')

    def test_crlf_line_ends_still_match(self):
        self.assertEqual(kept('x\r\ncase-seconds a 12\r\ncase-seconds b 3 \r\ndone\r\n'),
                         'case-seconds a 12\ncase-seconds b 3\n')

    def test_console_prefix_on_the_first_line_is_stripped(self):
        self.assertEqual(kept('x\n[  422.982856] ci-vm-run[1088]: case-seconds a 12\ncase-seconds b 3\n'),
                         'case-seconds a 12\ncase-seconds b 3\n')

    def test_anything_before_the_console_prefix_is_ignored(self):
        self.assertEqual(kept('x\n\x1b[0m\x00[  9.5] ci-vm-run[1087]: case-seconds a 12\n'
                              'junk [ 3.1] ci-vm-run[2]: case-seconds b 3 \n'),
                         'case-seconds a 12\ncase-seconds b 3\n')

    def test_nothing_printed_keeps_nothing(self):
        self.assertEqual(kept('all fine\n'), '')


if __name__ == '__main__':
    unittest.main()
