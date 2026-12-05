#!/usr/bin/env bash
# Argo CI's Performance Review test: runs the Review's real scripts
# (engine/performance/) against a fake Prometheus and a
# fake GitHub API (fakes.py), and checks the report, the rollup and the
# issue they produce for scripted weeks. Needs only Docker; never touches a
# cluster, Prometheus or GitHub. With ARGO_CI_PERFORMANCE_HERE=1 it runs in
# this shell instead (python3 with PyYAML, curl and jq on PATH).
#
#   tests/argo_ci_performance/run.sh                    every test
#   tests/argo_ci_performance/run.sh ReviewTests        one class, or
#   tests/argo_ci_performance/run.sh ReviewTests.test_...   one test
#
# Tests live here and in folders beside it (speed/: the speed section; trust/: the trust and Double Run
# sections); a name picks
# every test whose full name contains it (unittest's -k), wherever it lives.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
# The render test's Python image (tests/argo_ci_render/lib.sh).
PYTHON=python:3.12-alpine@sha256:1b668429b3511ab407d8e00648891631b0b1a4d7e15e3ca70f38ab5b91ad4ab4

pick=()
for name in "$@"; do pick+=(-k "$name"); done
if [ "${ARGO_CI_PERFORMANCE_HERE:-}" = 1 ]; then
  cd "$here" && exec python3 -B -m unittest discover -v -s . -t . ${pick[@]+"${pick[@]}"}
fi
container=$(docker run -d --rm -v "$repo:/repo:ro" --entrypoint sleep "$PYTHON" 1800)
# shellcheck disable=SC2064 # $container is meant to be expanded now
trap "docker rm -f '$container' >/dev/null 2>&1 || true" EXIT
# What the Review pod's own `apk add` line installs, and PyYAML for the test.
docker exec "$container" sh -c '
  missing=""
  for t in curl jq; do command -v "$t" >/dev/null || missing="$missing $t"; done
  [ -z "$missing" ] || apk add --no-cache -q $missing
  python -c "import yaml" 2>/dev/null || pip install -q --disable-pip-version-check --root-user-action=ignore PyYAML==6.0.2'
docker exec -w /repo/tests/argo_ci_performance "$container" python -B -m unittest discover -v -s . -t . ${pick[@]+"${pick[@]}"}
