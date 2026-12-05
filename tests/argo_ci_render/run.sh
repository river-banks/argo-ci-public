#!/usr/bin/env bash
# Argo CI's render test: renders the Engine alone, each real Overlay and each
# sample Overlay with kustomize, and runs every rule in rules/ on each. Each
# folder in bad/ breaks one rule and must fail on that rule alone. Needs only
# Docker (lib.sh); never touches a cluster. harness.py says how cases and
# rules are found; a new sample, bad case or rule needs no edit here.
#
#   tests/argo_ci_render/run.sh            everything
#   tests/argo_ci_render/run.sh <name>     the case or rule <name> (a sample,
#                                          platform, engine, or a rule such as
#                                          purity), and the bad cases for it
#   tests/argo_ci_render/run.sh selftest   proves a new rule, sample and bad
#                                          case are picked up with no edit
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
# shellcheck source=tests/argo_ci_render/lib.sh
. "$here/lib.sh"

if [ "${ARGO_CI_RENDER_HERE:-}" = 1 ]; then
  tools_here
  # -u: a pod's output is a pipe, so lines would otherwise wait in a buffer.
  exec python3 -u "$here/harness.py" "$@"
fi
tools_start -v "$repo:/repo:ro" -w /repo
docker exec "$container" python /repo/tests/argo_ci_render/harness.py "$@"
