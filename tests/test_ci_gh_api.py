"""github.sh's gh_api: waits out GitHub's rate limits and logs why a call failed."""
from pathlib import Path
import subprocess
import tempfile
import unittest
import yaml

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / 'engine/scripts.yaml'

# A fake curl: answers with the next of RESPONSES (code, headers, body),
# written where gh_api's -D, -o and -w ask for them.
FAKE_CURL = r'''#!/bin/sh
n=$(cat "$STATE/n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$STATE/n"
while [ $# -gt 0 ]; do
  case "$1" in -D) h=$2; shift ;; -o) b=$2; shift ;; esac
  shift
done
cp "$STATE/h$n" "$h"; cp "$STATE/b$n" "$b"; cat "$STATE/c$n"
'''


def gh_api(responses, *args, noted=False):
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'curl').write_text(FAKE_CURL)
        (tmp / 'curl').chmod(0o755)
        for i, (code, headers, body) in enumerate(responses, 1):
            (tmp / f'c{i}').write_text(str(code))
            (tmp / f'h{i}').write_text(''.join(f'{k}: {v}\r\n' for k, v in headers.items()))
            (tmp / f'b{i}').write_text(body)
        script = yaml.safe_load(SCRIPTS.read_text())['data']['github.sh']
        if noted:
            # dep-reason.sh sourced first, as the poller does; print what it noted.
            lib = yaml.safe_load(SCRIPTS.read_text())['data']['dep-reason.sh']
            script = lib + '\nDEP_NOTES=$STATE/notes\n' + script
        script += '\nsleep() { echo "slept $1" >> "$STATE/slept"; }\nTOKEN=t\ngh_api "$@"\n'
        if noted:
            script += '_rc=$?; cat "$STATE/notes"; exit $_rc\n'
        result = subprocess.run(['sh', '-c', script, 'sh', *args], capture_output=True, text=True,
                                env={'PATH': f'{tmp}:/usr/bin:/bin', 'STATE': str(tmp)})
        slept = (tmp / 'slept').read_text().split('\n')[:-1] if (tmp / 'slept').exists() else []
        calls = int((tmp / 'n').read_text())
        return result, slept, calls


class GhApiTests(unittest.TestCase):
    def test_success_prints_the_answer(self):
        r, slept, calls = gh_api([(200, {}, '{"login":"ci"}')], 'GET', '/user')
        self.assertEqual((r.returncode, r.stdout, slept, calls), (0, '{"login":"ci"}', [], 1))

    def test_waits_out_a_secondary_rate_limit(self):
        r, slept, calls = gh_api([
            (403, {'Retry-After': '7'}, '{"message":"You have exceeded a secondary rate limit"}'),
            (201, {}, '{}')], 'POST', '/repos/o/r/statuses/abc', '{"state":"success"}')
        self.assertEqual((r.returncode, slept, calls), (0, ['slept 7'], 2))
        self.assertIn('HTTP 403 (You have exceeded a secondary rate limit', r.stderr)

    def test_waits_for_the_reset_when_calls_are_used_up_capped_at_a_minute(self):
        r, slept, calls = gh_api([
            (403, {'X-RateLimit-Remaining': '0', 'X-RateLimit-Reset': '9999999999'}, '{}'),
            (200, {}, '[]')], 'GET', '/x')
        self.assertEqual((r.returncode, slept, calls), (0, ['slept 60'], 2))

    def test_rate_limit_message_alone_waits_a_minute(self):
        r, slept, calls = gh_api([
            (429, {}, '{"message":"API rate limit exceeded"}'), (200, {}, '[]')], 'GET', '/x')
        self.assertEqual((r.returncode, slept), (0, ['slept 60']))

    def test_gives_up_after_three_tries(self):
        limited = (403, {'Retry-After': '1'}, '{"message":"secondary rate limit"}')
        r, slept, calls = gh_api([limited] * 3, 'GET', '/x')
        self.assertEqual((r.returncode, slept, calls), (22, ['slept 1', 'slept 1'], 3))
        self.assertIn('GitHub GET /x: HTTP 403: secondary rate limit', r.stderr)

    def test_other_failures_log_code_and_message_without_waiting(self):
        r, slept, calls = gh_api([(403, {'X-RateLimit-Remaining': '4000'},
                                   '{"message":"Resource not accessible by integration"}')], 'GET', '/x')
        self.assertEqual((r.returncode, r.stdout, slept, calls), (22, '', [], 1))
        self.assertIn('HTTP 403: Resource not accessible by integration', r.stderr)

    def test_an_answer_about_one_object_notes_the_dependency_up(self):
        # The run's dependency notes: a 409 (empty repo) or 422 means GitHub
        # is reachable, a 403 or a dead connection does not.
        for code, note in [(409, 'github-api ok'), (422, 'github-api ok'), (404, 'github-api ok'),
                           (403, 'github-api forbidden_403'), (502, 'github-api server_5xx')]:
            with self.subTest(code=code):
                r, _, _ = gh_api([(code, {}, '{"message":"m"}')], 'GET', '/x', noted=True)
                self.assertEqual((r.returncode, r.stdout.strip()), (22, note))


if __name__ == '__main__':
    unittest.main()
