"""Properties of github.sh's gh_api, every call the Engine makes to GitHub:
how it waits out GitHub's rate limits, and what it notes about GitHub's
health for the run's dependency signals.

Each property names the bug it would have caught (bugs.tsv); prove.py runs
it on the code from just before that bug's fix and expects it to fail."""
import tempfile
import time
import unittest
from pathlib import Path

from hypothesis import example, given, strategies as st

import props

# A fake curl. It answers with the next of the answers in $STATE (the last
# one again once they run out) and behaves as curl does with the flags
# gh_api has used: -D (headers to a file), -o (body to a file, else stdout),
# -w '%{http_code}', -f (fail with 22 on a 4xx/5xx and print no body). An
# answer with code 000 is a dead connection (curl exits 7).
FAKE_CURL = r'''#!/bin/sh
n=$(cat "$STATE/n" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$STATE/n"
k=$n; [ -e "$STATE/c$k" ] || k=$(cat "$STATE/last")
f=0 h= b= w=
while [ $# -gt 0 ]; do
  case "$1" in
    -X|-H|-d) shift ;;
    -D) h=$2; shift ;;
    -o) b=$2; shift ;;
    -w) w=$2; shift ;;
    --*) ;;
    -*f*) f=1 ;;
  esac
  shift
done
code=$(cat "$STATE/c$k")
if [ "$code" = 000 ]; then
  [ -n "$w" ] && printf 000
  echo "curl: (7) Failed to connect" >&2; exit 7
fi
[ -n "$h" ] && cp "$STATE/h$k" "$h"
if [ "$f" = 1 ] && [ "$code" -ge 400 ]; then
  echo "curl: (22) The requested URL returned error: $code" >&2; exit 22
fi
if [ -n "$b" ]; then cp "$STATE/b$k" "$b"; else cat "$STATE/b$k"; fi
[ -n "$w" ] && printf '%s' "$code"
exit 0
'''


def gh_api(answers, method='GET', path='/x', body='', shell=None):
    """Runs gh_api against ANSWERS, [(code, {header: value}, body)].
    Returns (exit code, stdout, stderr, [seconds slept], calls made, what
    it noted for github-api or '')."""
    scripts = props.docs(props.engine('scripts.yaml'))[0]['data']
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        (tmp / 'curl').write_text(FAKE_CURL)
        (tmp / 'curl').chmod(0o755)
        for i, (code, headers, text) in enumerate(answers, 1):
            (tmp / f'c{i}').write_text(str(code))
            (tmp / f'h{i}').write_text(''.join(f'{k}: {v}\r\n' for k, v in headers.items()))
            (tmp / f'b{i}').write_text(text)
        (tmp / 'last').write_text(str(len(answers)))
        # dep-reason.sh first, as the poller sources it, so the notes are kept.
        script = (scripts.get('dep-reason.sh', '') + '\nDEP_NOTES=$STATE/notes\n' + scripts['github.sh']
                  + '\nsleep() { echo "$1" >> "$STATE/slept"; }\nTOKEN=t\nAPI=https://api.github.test\n'
                  + 'gh_api "$@"\n')
        r = props.sh(script, method, path, *([body] if body else []), shell=shell,
                     env={'PATH': f'{tmp}:/usr/bin:/bin', 'STATE': str(tmp), 'HOME': str(tmp)})
        slept = (tmp / 'slept').read_text().split() if (tmp / 'slept').exists() else []
        calls = int((tmp / 'n').read_text()) if (tmp / 'n').exists() else 0
        notes = (tmp / 'notes').read_text() if (tmp / 'notes').exists() else ''
        noted = ''
        for line in notes.splitlines():
            if line.split()[:1] == ['github-api']:
                noted = line.split(None, 1)[1].strip() if len(line.split()) > 1 else ''
        return r.returncode, r.stdout, r.stderr, slept, calls, noted


# --- what GitHub can answer -------------------------------------------------

messages = st.one_of(
    st.sampled_from(['', 'You have exceeded a secondary rate limit', 'API rate limit exceeded for installation',
                     'Not Found', 'Resource not accessible by integration', 'Bad credentials',
                     'Repository is empty.', 'No commit found for SHA: abc', 'Server Error']),
    st.text(st.characters(min_codepoint=32, max_codepoint=126, exclude_characters='"\\'), max_size=30))


@st.composite
def headers(draw):
    h = {}
    if draw(st.booleans()):
        h[draw(st.sampled_from(['Retry-After', 'retry-after']))] = draw(st.one_of(
            st.integers(0, 100000).map(str), st.sampled_from(['soon', '-5', ''])))
    if draw(st.booleans()):
        h['X-RateLimit-Remaining'] = draw(st.sampled_from(['0', '0', '1', '4999']))
    if draw(st.booleans()):
        h['X-RateLimit-Reset'] = str(int(time.time()) + draw(st.integers(-3600, 100000)))
    return h


def answer(codes):
    return st.tuples(st.sampled_from(codes), headers(), messages.map(lambda m: '{"message":"%s"}' % m))


ok_answer = answer([200, 201, 204])
any_answer = answer([200, 201, 401, 403, 403, 404, 409, 410, 422, 429, 429, 500, 502, 503, '000'])


def rate_limited(a):
    """gh_api's rules: a 403 or 429 that carries Retry-After, or says the
    hour's calls are used up and when they reset, or says 'rate limit'."""
    code, h, text = a
    h = {k.lower(): v for k, v in h.items()}
    if code not in (403, 429):
        return False
    return bool(h.get('retry-after')) or (h.get('x-ratelimit-remaining') == '0' and 'x-ratelimit-reset' in h) \
        or 'rate limit' in text.lower()


@st.composite
def limited_answer(draw):
    """A 403 or 429 with at least one of the three rate-limit signs."""
    code, h, text = draw(answer([403, 429]))
    sign = draw(st.sampled_from(['retry-after', 'used-up', 'message']))
    if sign == 'retry-after':
        h['Retry-After'] = draw(st.one_of(st.integers(0, 100000).map(str), st.just('soon')))
    elif sign == 'used-up':
        h['X-RateLimit-Remaining'] = '0'
        h['X-RateLimit-Reset'] = str(int(time.time()) + draw(st.integers(-3600, 100000)))
    else:
        text = '{"message":"%s"}' % draw(st.sampled_from(['API rate limit exceeded', 'secondary rate limit']))
    return code, h, text


class RateLimitProperties(unittest.TestCase):
    """gh_api against GitHub's rate limits (#225)."""

    @given(st.lists(limited_answer(), min_size=1, max_size=2), ok_answer, st.sampled_from(props.shells()))
    def test_a_rate_limited_answer_is_waited_out_then_the_call_succeeds(self, limited, ok, shell):
        # #225: a burst of status posts met GitHub's secondary rate limit; the
        # 403 failed the vm Check outright and the whole VM run started again.
        rc, out, err, slept, calls, _ = gh_api(limited + [ok], 'POST', '/repos/o/r/statuses/abc',
                                               '{"state":"success"}', shell=shell)
        self.assertEqual(rc, 0, f'{limited} then {ok[0]}: exit {rc}\n{err}')
        self.assertEqual(out, ok[2])
        self.assertEqual(calls, len(limited) + 1)
        self.assertEqual(len(slept), len(limited))

    @given(st.lists(any_answer, min_size=1, max_size=5), st.sampled_from(props.shells()))
    @example([(429, {'Retry-After': '1'}, '{"message":"rate limit"}')], props.shells()[0])
    def test_at_most_three_tries_and_a_minute_a_wait_and_waits_only_on_a_rate_limit(self, answers, shell):
        # A step has a deadline: however GitHub answers, gh_api tries at most
        # three times, sleeps 1..60 s a time, and only after a rate limit.
        rc, out, err, slept, calls, _ = gh_api(answers, shell=shell)
        want_calls, want_rc = 0, 22
        # The fake repeats its last answer once the list runs out.
        for i, a in enumerate((answers + answers[-1:] * 3)[:3], 1):
            want_calls = i
            if a[0] in (200, 201, 204):
                want_rc = 0
                break
            if not (rate_limited(a) and i < 3):
                break
        self.assertEqual((rc, calls), (want_rc, want_calls), f'{answers}\n{err}')
        self.assertEqual(len(slept), want_calls - 1, f'{answers}: slept {slept}')
        for s in slept:
            self.assertTrue(1 <= int(s) <= 60, f'{answers}: slept {s}')
        if rc:
            self.assertEqual(out, '', 'a failed call prints no answer')


class HealthNoteProperties(unittest.TestCase):
    """What gh_api notes about GitHub for the run's dependency signals."""

    @given(answer([404, 409, 410, 422]), st.sampled_from(props.shells()))
    def test_an_answer_about_one_object_never_marks_github_down(self, a, shell):
        # #787: an empty repo's 409 or a gone commit's 422 noted github-api
        # down, so the board said GitHub was unreachable while it was up.
        rc, _, err, _, _, noted = gh_api([a], shell=shell)
        self.assertEqual(rc, 22)
        self.assertEqual(noted, 'ok', f'{a}\n{err}')

    @given(answer([401, 500, 502, 503, '000']), st.sampled_from(props.shells()))
    def test_a_refused_credential_or_a_broken_github_is_never_noted_ok(self, a, shell):
        rc, _, err, _, _, noted = gh_api([a], shell=shell)
        self.assertEqual(rc, 22)
        self.assertNotIn(noted, ('', 'ok'), f'{a}\n{err}')

    @given(ok_answer, st.sampled_from(props.shells()))
    def test_a_2xx_answer_is_noted_ok(self, a, shell):
        rc, out, _, _, _, noted = gh_api([a], shell=shell)
        self.assertEqual((rc, out, noted), (0, a[2], 'ok'))


if __name__ == '__main__':
    unittest.main()
