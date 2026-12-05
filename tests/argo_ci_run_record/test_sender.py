"""The Engine's sender against the real service: a pull-host-1 result, sent by record.sh with the fields the
pull lane router sends, is stored (#833).

The deployed image refused these with a 400 because it was built before the service learned
download_seconds and pull_seconds. To check a deployed image's code, run this file with
RUN_RECORD_SOURCE set to the run-record/ folder of the commit it was built from."""
import subprocess
import tempfile
from pathlib import Path

import yaml

from support import HEAD, ServiceTest

SCRIPTS = Path(__file__).resolve().parents[2] / 'engine/scripts.yaml'


class RouterResultTests(ServiceTest):
    def send_like_the_router(self, *fields):
        """Sources record.sh and calls record_event as the router's rec does; returns the sender's complaints."""
        with tempfile.TemporaryDirectory() as tmp:
            record = Path(tmp) / 'record.sh'
            record.write_text(yaml.safe_load(SCRIPTS.read_text())['data']['record.sh'])
            r = subprocess.run(
                ['sh', '-c', f'set -eu\n. {record}\nrecord_event "$@"', 'sh', *fields,
                 'repo=octo-org/octo-repo', 'pr=7', f'head={HEAD}', 'check=lint', 'run=run-1', 'attempt=1',
                 'lane=pull-host-1', 'host=pull-host-1'],
                capture_output=True, text=True, timeout=60,
                env={'PATH': '/usr/bin:/bin', 'RECORD_SEND': '1', 'RECORD_URL': self.base, 'RECORD_ATTEMPTS': '1',
                     'RECORD_FAILURES_FILE': str(Path(tmp) / 'failures')})
            return r.stderr.strip()

    def test_a_passed_check_with_its_getting_ready_times_is_stored(self):
        self.assertEqual(self.send_like_the_router('passed', 'download_seconds=1.5', 'pull_seconds=0'), '')
        e = self.entry()
        self.assertEqual((e['state'], e['host']), ('Passed', 'pull-host-1'))
        self.assertEqual((e['attempts'][0]['download_seconds'], e['attempts'][0]['pull_seconds']), (1.5, 0.0))

    def test_a_failed_check_with_its_getting_ready_times_is_stored(self):
        self.assertEqual(self.send_like_the_router('failed', 'reason_text=FAIL: test_x',
                                                   'download_seconds=3.2', 'pull_seconds=0'), '')
        e = self.entry()
        self.assertEqual((e['state'], e['reason']['text'], e['host']), ('Failed', 'FAIL: test_x', 'pull-host-1'))
        self.assertEqual((e['attempts'][0]['download_seconds'], e['attempts'][0]['pull_seconds']), (3.2, 0.0))

    def test_a_fallback_after_the_agent_answered_is_stored_as_broke(self):
        self.assertEqual(self.send_like_the_router(
            'broke', 'reason_text=fell back to the Sandbox Lane (download): the host could not download the source',
            'download_seconds=41.5', 'pull_seconds=2'), '')
        self.assertEqual(self.entry()['state'], 'Broke')
