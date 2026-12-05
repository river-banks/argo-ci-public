#!/usr/bin/env bash
# The CI App wizard's redirect parsing (parse_redirect in
# engine/setup/github-app.sh), and where stage 3's
# handoff folder goes (handoff_dir). Fast: needs only bash, no Docker, no
# fake GitHub. cases.sh runs it too.
#
#   tests/argo_ci_setup/redirect_test.sh
set -uo pipefail

here=$(cd "$(dirname "$0")" && pwd)
# shellcheck source=../../engine/setup/github-app.sh
. "$here/../../engine/setup/github-app.sh"
set +e
failures=0
state=0123456789abcdef0123456789abcdef

# accepts DESC TEXT CODE: parse_redirect takes TEXT, giving CODE.
accepts() {
  if parse_redirect "$2" "$state" && [[ "$CODE" == "$3" ]]; then
    echo "ok    $1"
  else
    echo "FAIL  $1 (code '$CODE', error '$REDIRECT_ERROR')"
    failures=$((failures + 1))
  fi
}
# refuses DESC TEXT WHY: parse_redirect refuses TEXT, saying WHY.
refuses() {
  if ! parse_redirect "$2" "$state" && [[ -z "$CODE" && "$REDIRECT_ERROR" == *"$3"* ]]; then
    echo "ok    $1"
  else
    echo "FAIL  $1 (code '$CODE', error '$REDIRECT_ERROR')"
    failures=$((failures + 1))
  fi
}
# dir_is DESC WANT ENV...: handoff_dir prints WANT with ENV set.
dir_is() {
  local desc=$1 want=$2 got
  shift 2
  got=$(env -u SSH_CONNECTION -u SSH_TTY -u ARGO_CI_SETUP_HANDOFF -u XDG_STATE_HOME HOME=/h "$@" \
    bash -c ". '$here/../../engine/setup/github-app.sh'; handoff_dir")
  if [[ "$got" == "$want" ]]; then echo "ok    $desc"; else echo "FAIL  $desc (got '$got')"; failures=$((failures + 1)); fi
}

accepts "the whole address" "http://127.0.0.1:9/argo-ci-app-created?code=abc123_-X&state=$state" abc123_-X
accepts "state first" "http://127.0.0.1:9/argo-ci-app-created?state=$state&code=abc" abc
accepts "the listener's query" "?code=abc&state=$state" abc
accepts "a bare query" "code=abc&state=$state" abc
accepts "a pasted line with spaces and a CR" "  http://x/?code=abc&state=$state"$'\r\n' abc
accepts "a fragment after the query" "http://x/?code=abc&state=$state#top" abc
accepts "the bare code" "abc123" abc123
accepts "the bare code with a newline" $'abc123\n' abc123
refuses "another run's state" "http://x/?code=abc&state=not-the-wizards" "state doesn't match"
refuses "no state" "http://x/?code=abc" "state doesn't match"
refuses "an empty state" "http://x/?code=abc&state=" "state doesn't match"
refuses "two states" "http://x/?code=abc&state=$state&state=$state" "state doesn't match"
refuses "no code" "http://x/?state=$state" "no code="
refuses "an empty code" "http://x/?code=&state=$state" "no code="
refuses "two codes" "http://x/?code=a&code=b&state=$state" "no code="
refuses "a code with odd characters" "http://x/?code=a%2Fb&state=$state" "no code="
refuses "nothing" "" "no code="
if parse_redirect "http://x/?code=abc&state=" ""; then
  echo "FAIL  an empty wanted state matches an empty one"; failures=$((failures + 1))
else
  echo "ok    an empty wanted state matches nothing"
fi

dir_is "local, unset: the listener" ""
dir_is "over SSH: the default handoff folder" /h/.local/state/argo-ci/handoff SSH_CONNECTION="1.2.3.4 5 6.7.8.9 22"
dir_is "a tty over SSH too" /h/.local/state/argo-ci/handoff SSH_TTY=/dev/pts/1
dir_is "under XDG_STATE_HOME" /x/argo-ci/handoff SSH_TTY=/dev/pts/1 XDG_STATE_HOME=/x
dir_is "a folder given" /some/dir ARGO_CI_SETUP_HANDOFF=/some/dir
dir_is "off over SSH: the listener" "" ARGO_CI_SETUP_HANDOFF=off SSH_TTY=/dev/pts/1

if (( failures )); then
  echo "$failures redirect checks failed"
  exit 1
fi
echo "all redirect checks passed"
