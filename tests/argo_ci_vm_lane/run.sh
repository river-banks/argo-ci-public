#!/usr/bin/env bash
# The VM Lane's Statuses, tested in Docker: no cluster, no GitHub. Renders
# the Engine as an Install does, takes repo-ci's setup step (clone) and its
# github step from that render, and runs two commits through them in the
# steps' own image against a fake GitHub API (fake_github.py), then reads
# the Statuses posted (check.py). scenario.sh says what is run.
#
#   tests/argo_ci_vm_lane/run.sh         VM Lane off (ci-limits vm-lane
#                                        "off"): each needed VM Check gets
#                                        one failed "VM lane not available"
#                                        Status, and argo-ci/all fails
#   tests/argo_ci_vm_lane/run.sh on      VM Lane on: the VM Checks go to the
#                                        VM Run, and the Statuses and the
#                                        setup step's outputs are the same
#                                        as the Engine's at BASE
#   tests/argo_ci_vm_lane/run.sh logs    VM Lane off, an artifact store
#                                        named: a Check's Status links to
#                                        its archived log, and argo-ci/all
#                                        still counts it
#   tests/argo_ci_vm_lane/run.sh sandbox-off
#                                        both Lanes off, with Sandbox Checks
#                                        too: each needed one gets one failed
#                                        "Sandbox lane not available" Status
#   tests/argo_ci_vm_lane/run.sh sandbox both Lanes on: the Sandbox Checks
#                                        go to the VM Run with their
#                                        Services, each a container on its
#                                        port in run-sandbox's pod; a Service
#                                        image with no digest is refused
#   tests/argo_ci_vm_lane/run.sh outcomes
#                                        no Docker: the Engine with the Pull
#                                        Lane on (overlay/), walked as Argo
#                                        would (outcomes.py, argo_walk.py):
#                                        Outcomes, Fallbacks, Time to Start,
#                                        VM re-offers and clone's retry; and
#                                        rerun.yaml (the
#                                        `/argo-ci rerun` path) as at BASE
#
# BASE is $ARGO_CI_BASE, else where HEAD left origin/main. Needs Docker, git
# and the internet (the render test's tools, Alpine packages). The step
# image can be swapped with $ARGO_CI_STEP_IMAGE, for a machine that can't
# reach Alpine's package mirror (it must have git, curl, jq and openssl).
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
mode=${1:-off}
case "$mode" in off | on | logs | sandbox | sandbox-off | outcomes) ;; *) echo "usage: run.sh [off|on|logs|sandbox|sandbox-off|outcomes]" >&2; exit 2 ;; esac
lane=$mode log_url= sandbox=
[ "$mode" != logs ] || lane=off log_url=https://logs.example.org/ci-logs
[ "$mode" != sandbox ] || lane=on sandbox=on
[ "$mode" != sandbox-off ] || lane=off sandbox=off
# shellcheck source=tests/argo_ci_render/lib.sh
. "$repo/tests/argo_ci_render/lib.sh"

if [ "$mode" = outcomes ]; then
  PIP_ROOT_USER_ACTION=ignore tools_here >/dev/null
  rendered=$(mktemp)
  trap 'rm -f "$rendered"' EXIT
  kustomize build "$here/overlay" 2>/dev/null >"$rendered"
  base=${ARGO_CI_BASE:-$(git -C "$repo" merge-base HEAD origin/main)}
  git -C "$repo" diff --exit-code "$base" -- engine/rerun.yaml
  echo "ok  rerun.yaml (/argo-ci rerun) is as at $base"
  cd "$here"
  exec python3 outcomes.py "$rendered"
fi

work=$(mktemp -d)
net=argo-ci-vm-lane-$$
docker network create "$net" >/dev/null
cleanup() {
  docker rm -f "${container:-}" >/dev/null 2>&1 || true
  docker network rm "$net" >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT
mkdir -p "$work/new/engine"
cp -R "$repo/engine" "$work/new/engine/"
if [ "$mode" = on ]; then
  base=${ARGO_CI_BASE:-$(git -C "$repo" merge-base HEAD origin/main)}
  mkdir -p "$work/old/engine"
  git -C "$repo" archive "$base" engine | tar -x -C "$work/old/engine"
  echo "the Engine before: $base"
fi

# The render test's tools container renders, and serves the fake GitHub
# at http://github:8080 on the test's own network.
tools_start --network "$net" --network-alias github -v "$here:/test:ro" -v "$work:/t"
trap cleanup EXIT
docker exec -d "$container" python /test/fake_github.py 8080

# scenario NAME: renders t/NAME/engine and runs the scenario on it.
scenario() {
  docker exec "$container" sh -c "kustomize build /t/$1/engine/engine 2>/dev/null >/t/$1/render.yaml"
  docker exec "$container" python /test/extract.py "/t/$1/render.yaml" "/t/$1/scripts"
  image=${ARGO_CI_STEP_IMAGE:-$(cat "$work/$1/scripts/image")}
  docker exec "$container" python -c 'import urllib.request; urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8080/_test/reset", method="POST"))'
  if ! docker run --rm --network "$net" -v "$here:/test:ro" -v "$work:/t" --entrypoint sh "$image" \
      /test/scenario.sh "/t/$1/scripts" "/t/$1/out" "$lane" "$log_url" "$sandbox"; then
    for log in "$work/$1/out"/*.log; do echo "== $log"; cat "$log"; done
    exit 1
  fi
  docker exec "$container" python /test/check.py save "/t/$1/out"
}

scenario new
if [ "$mode" = on ]; then
  scenario old
  docker exec "$container" python /test/check.py on /t/new/out /t/old/out
else
  docker exec "$container" python /test/check.py "$mode" /t/new/out /t/new/render.yaml
fi
