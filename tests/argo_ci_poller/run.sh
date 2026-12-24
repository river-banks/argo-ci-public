#!/usr/bin/env bash
# Argo CI's poller test: runs github-poller's, ci-rerun's and ci-janitor's real
# scripts (engine) against a fake GitHub API and a fake
# Kubernetes API (fakes.py), all in one container, and checks that the
# Watched Repos are found, not listed: the repos the CI App (or the stopgap
# token) can see that have Checks in the sample ci-checks (ci-checks/).
# Needs only Docker; never touches a cluster or GitHub. With
# ARGO_CI_POLLER_HERE=1 it runs in this shell instead, as any user (python3
# with PyYAML, curl, jq and openssl on PATH; busybox's ash is the shell where
# it is installed, as in the pods). podbox.py gives the scripts their paths
# and ports either way. In this shell, every test means ARGO_CI_POLLER_JOBS
# (default 4) classes at a time, then the tests marked @alone, which compare
# real seconds, one by one. It fails if any test it found did not run
# or was skipped.
#
#   tests/argo_ci_poller/run.sh                       every test
#   tests/argo_ci_poller/run.sh PollerTests           one class (JanitorTests: the janitor), or
#   tests/argo_ci_poller/run.sh RerunTests.test_...   one test
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
# The render test's Python image (tests/argo_ci_render/lib.sh).
PYTHON=python:3.12-alpine@sha256:1b668429b3511ab407d8e00648891631b0b1a4d7e15e3ca70f38ab5b91ad4ab4
PYYAML=PyYAML==6.0.2

# Each module runs in its own process. With a class or test name, only the
# module that has it runs. A name that no module has is an error, as it was
# when unittest got it alone.
for a in "$@"; do
  grep -qE "^class ${a%%.*}\(" "$here"/test_poller.py "$here"/test_janitor.py \
    || { echo "no test class ${a%%.*} in test_poller.py or test_janitor.py" >&2; exit 2; }
done
if [ "${ARGO_CI_POLLER_HERE:-}" = 1 ]; then
  cd "$here"
  if [ $# -eq 0 ]; then
    # Every test: a process per class, a few at a time (each has its own
    # folder and ports), since one after the other takes over ten minutes.
    # Then the tests marked @alone, with nothing of ours beside them.
    # Each line: the module, the log's name and the tests.
    logs=$(mktemp -d)
    # shellcheck disable=SC2064 # $logs is meant to be expanded now
    trap "rm -rf '$logs'" EXIT
    python3 -B - "$logs" <<'PY'
import sys, unittest
from pathlib import Path
sys.path.insert(0, '.')
beside, alone, found = {}, [], 0
for module in ('test_poller', 'test_janitor'):
    for suite in unittest.defaultTestLoader.loadTestsFromName(module):
        for test in suite:
            found += 1
            cls, name = type(test).__name__, test.id().split('.', 1)[1]
            if getattr(getattr(test, test._testMethodName), 'alone', False):
                alone.append(f'{module} {name} {name}\n')
            else:
                beside.setdefault(f'{module} {cls}', []).append(name)
logs = Path(sys.argv[1])
(logs / 'beside').write_text(''.join(f'{k} {" ".join(v)}\n' for k, v in beside.items()))
(logs / 'alone').write_text(''.join(alone))
(logs / 'found').write_text(f'{found}\n')
PY
    for group in beside alone; do
      jobs=1
      [ "$group" = alone ] || jobs=${ARGO_CI_POLLER_JOBS:-4}
      # shellcheck disable=SC2016 # the inner sh expands these
      xargs -P "$jobs" -L 1 sh -c \
        'm=$1 l=$1.$2; shift 2; python3 -B "$m.py" "$@" >"$0/$l.log" 2>&1 && : >"$0/$l.ok"' "$logs" <"$logs/$group" || true
    done
    failed=0
    while read -r module name _; do
      echo "== $module $name"
      cat "$logs/$module.$name.log"
      [ -e "$logs/$module.$name.ok" ] || { echo "FAILED: $module $name" >&2; failed=1; }
    done < <(cat "$logs/beside" "$logs/alone")
    # Each process says "Ran N tests", which counts those it skipped, and
    # "skipped=N" if there were any. A skipped test checked nothing, so it
    # fails the run too.
    found=$(cat "$logs/found")
    ran=$(cat "$logs"/*.log | awk '/^Ran [0-9]+ tests? in / { n += $2 } END { print n + 0 }')
    skipped=$(cat "$logs"/*.log | awk '/^(OK|FAILED) \(.*skipped=/ { sub(/.*skipped=/, ""); n += $0 + 0 } END { print n + 0 }')
    echo "ran $ran of the $found tests found, $skipped of them skipped"
    [ "$ran" = "$found" ] || { echo "FAILED: $found tests found, $ran run" >&2; failed=1; }
    [ "$skipped" = 0 ] || { echo "FAILED: $skipped tests skipped; every test must run" >&2; failed=1; }
    exit "$failed"
  fi
  run() { python3 -B "$@"; }
else
  # The two files take over ten minutes, one test at a time. The hour is only
  # how long a container left behind lives.
  container=$(docker run -d --rm -v "$repo:/repo:ro" --entrypoint sleep "$PYTHON" 3600)
  # shellcheck disable=SC2064 # $container is meant to be expanded now
  trap "docker rm -f '$container' >/dev/null 2>&1 || true" EXIT
  # What the scripts' own `apk add` line installs in the pod, and PyYAML for
  # the test. Only what is missing, so an image that has them needs no network.
  docker exec "$container" sh -c '
    missing=""
    for t in curl jq openssl; do command -v "$t" >/dev/null || missing="$missing $t"; done
    [ -z "$missing" ] || apk add --no-cache -q $missing'
  docker exec "$container" sh -c "python -c 'import yaml' 2>/dev/null \
    || pip install -q --disable-pip-version-check --root-user-action=ignore '$PYYAML'"
  run() { docker exec -w /repo/tests/argo_ci_poller "$container" python -B "$@"; }
fi
for module in test_poller test_janitor; do
  args=()
  for a in "$@"; do
    grep -q "^class ${a%%.*}(" "$here/$module.py" && args+=("$a")
  done
  if [ $# -eq 0 ] || [ ${#args[@]} -gt 0 ]; then
    run "$module.py" ${args[@]+"${args[@]}"}
  fi
done
