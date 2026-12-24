#!/usr/bin/env bash
# Runs the Product's unit tests that need no Docker, each the way it needs to
# be run: the flat Python tests from tests/, the folders whose run.sh
# runs them in this shell, and the past-bug properties. The Docker tests
# (render, setup, VM Lane) have their own run.sh; see README.md.
#
#   tests/run-unit.sh
set -uo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/.." && pwd)
fails=()

step() { # NAME COMMAND...
  local name=$1
  shift
  echo "== $name"
  "$@" || fails+=("$name")
}

cd "$repo"
step "flat tests (tests/test_*.py)" python3 -B -m unittest discover -s tests -p 'test_*.py'
step "run record" tests/argo_ci_run_record/run.sh
step "pane" tests/argo_ci_pane/run.sh
step "shards" tests/argo_ci_shards/run.sh
step "performance" env ARGO_CI_PERFORMANCE_HERE=1 tests/argo_ci_performance/run.sh
step "poller, rerun and janitor" env ARGO_CI_POLLER_HERE=1 tests/argo_ci_poller/run.sh
# The past-bug properties need Hypothesis at the version they were written
# for; without it they are skipped, not failed.
if python3 -c 'import sys, hypothesis, yaml; sys.exit(hypothesis.__version__ != "6.122.3")' 2>/dev/null; then
  step "properties (tests/argo_ci_properties)" python3 -B -m unittest discover -s tests/argo_ci_properties -p 'test_*_props.py'
else
  echo "== properties (tests/argo_ci_properties)"
  echo "skip: needs hypothesis==6.122.3 and PyYAML (pip install --user hypothesis==6.122.3 PyYAML==6.0.2)"
fi

if [ ${#fails[@]} -gt 0 ]; then
  echo "FAILED: ${fails[*]}" >&2
  exit 1
fi
echo "all unit tests passed"
