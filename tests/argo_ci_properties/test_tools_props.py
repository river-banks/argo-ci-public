"""The checks' tools.sh (checks-lib), as rules. Each test names the bug it
would have caught."""
import hashlib
import stat
import tempfile
import unittest
from pathlib import Path

from hypothesis import given, strategies as st

import props


def fetch(fails, content=b'tool', pin=None):
    """Run tools.sh's ci_fetch against a curl that fails its first `fails`
    calls (exit 22, a 504) then serves `content`. Returns (exit code, curl
    calls). `pin` is the sha256 given; default: content's own."""
    pin = pin or hashlib.sha256(content).hexdigest()
    src = props.engine('checks-lib/tools.sh').read_text()
    with tempfile.TemporaryDirectory() as t:
        Path(t, 'content').write_bytes(content)
        curl = Path(t, 'bin', 'curl')
        curl.parent.mkdir()
        curl.write_text('#!/bin/sh\n'
                        f'n=$(($(cat {t}/calls 2>/dev/null || echo 0) + 1)); echo $n >{t}/calls\n'
                        f'[ "$n" -gt {fails} ] || exit 22\n'
                        'while [ $# -gt 0 ]; do [ "$1" = -fsSLo ] && out=$2; shift; done\n'
                        f'cp {t}/content "$out"\n')
        curl.chmod(curl.stat().st_mode | stat.S_IEXEC)
        script = props.function(src, 'ci_fetch') + f'sleep() {{ :; }}\nci_fetch https://x/tool {pin} {t}/out\n'
        r = props.sh(script, env={'PATH': f'{t}/bin:/usr/bin:/bin'})
        calls = int(Path(t, 'calls').read_text()) if Path(t, 'calls').exists() else 0
        return r.returncode, calls


class FetchProperties(unittest.TestCase):
    # #736: ci_fetch tried a tool download once, so one 504 from GitHub's
    # release CDN (curl 22) failed the whole Check (shellcheck, then a 121 MB
    # promtool). It now retries a failed download, 8 tries in all, and never
    # retries a file that fails its sha256: the pin is wrong.
    @given(st.integers(0, 7))
    def test_a_download_that_fails_fewer_than_eight_times_installs(self, fails):
        self.assertEqual(fetch(fails), (0, fails + 1))

    @given(st.integers(0, 7), st.binary(min_size=1, max_size=40))
    def test_a_file_that_fails_its_sha256_is_never_downloaded_again(self, fails, content):
        code, calls = fetch(fails, content, pin='0' * 64)
        self.assertNotEqual(code, 0)
        self.assertEqual(calls, fails + 1)

    @given(st.integers(8, 20))
    def test_a_download_that_keeps_failing_gives_up_after_eight_tries(self, fails):
        code, calls = fetch(fails)
        self.assertNotEqual(code, 0)
        self.assertEqual(calls, 8)


if __name__ == '__main__':
    unittest.main()
