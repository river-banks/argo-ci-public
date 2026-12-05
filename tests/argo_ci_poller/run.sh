#!/usr/bin/env bash
# Argo CI's poller test: runs github-poller's, ci-rerun's and ci-janitor's real
# scripts (engine) against a fake GitHub API and a fake
# Kubernetes API (fakes.py), all in one container, and checks that the
# Watched Repos are found, not listed: the repos the CI App (or the stopgap
# token) can see that have Checks in the sample ci-checks (ci-checks/).
# Needs only Docker; never touches a cluster or GitHub.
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

# kubernetes.default.svc is the fake Kubernetes API, inside the container.
container=$(docker run -d --rm --add-host kubernetes.default.svc:127.0.0.1 \
  -v "$repo:/repo:ro" --entrypoint sleep "$PYTHON" 1800)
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
# Each module serves its own fake Kubernetes on port 443, so each runs in its
# own process. With a class or test name, only the module that has it runs.
# A name that no module has is an error, as it was when unittest got it alone.
for a in "$@"; do
  grep -qE "^class ${a%%.*}\(" "$here"/test_poller.py "$here"/test_janitor.py \
    || { echo "no test class ${a%%.*} in test_poller.py or test_janitor.py" >&2; exit 2; }
done
for module in test_poller test_janitor; do
  args=()
  for a in "$@"; do
    grep -q "^class ${a%%.*}(" "$here/$module.py" && args+=("$a")
  done
  if [ $# -eq 0 ] || [ ${#args[@]} -gt 0 ]; then
    docker exec -w /repo/tests/argo_ci_poller "$container" python -B "$module.py" ${args[@]+"${args[@]}"}
  fi
done
