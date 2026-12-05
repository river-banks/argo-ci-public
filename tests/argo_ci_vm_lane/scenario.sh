#!/bin/sh
# Runs inside the Engine's own step image (run.sh starts it). Usage:
#   scenario.sh SCRIPTS OUT VM_LANE [LOG_URL] [SANDBOX_LANE]
# SCRIPTS holds what extract.py wrote from a render; the run's outputs go
# to OUT. Makes a Watched Repo with four Checks, then runs two commits
# through repo-ci the way Argo does, minus Argo: the setup step (clone),
# pending, each plain Check's report (all pass), and finish. The VM Checks
# themselves never run: with the VM Lane on, repo-ci hands them to a VM Run
# (HANDOFF), which is not part of this test.
#   branch  main's head, which changes web/ only: the default branch
#           still runs every Check, whatever its paths
#   pr      pull/1, which changes web/ only: e2e (no paths) and ui
#           (web/**) are needed, docs (docs/**) is not
# With LOG_URL (an artifact store, components/log-archive), each github
# step gets it as the component gives it, each report gets its Check's pod
# (<run>-<check>-pod), and the plain Checks fail, so argo-ci/all shows
# whether it still counts their Statuses. One more report, Check "broken",
# has a pod but no exit code ("Did not run"): it must keep the run's link.
# With SANDBOX_LANE (on or off, ci-limits sandbox-lane), two Sandbox Checks
# join them: api (two Services, no paths) and jobs (jobs/**, so not needed
# on the PR); and once the runs are done, one more setup step must refuse a
# Sandbox Check whose Service image isn't pinned (bad-header).
# GitHub is fake_github.py, at http://github:8080.
set -eu
scripts=$1 out=$2 lane=$3 log_url=${4:-} sandbox=${5:-}
repo=octo-org/octo-repo

apk add --no-cache -q git curl jq openssl >/dev/null
mkdir -p /github-app /ci-scripts /ci-checks /work "$out"
printf test-token >/github-app/token
cp "$scripts/github.sh" /ci-scripts/github.sh

check() {
  printf '%s\n' "$2" >"/ci-checks/octo-org.octo-repo.$1.sh"
}
check lint '# argo-ci lane: plain
# argo-ci image: docker.io/koalaman/shellcheck-alpine:v0.9.0
shellcheck *.sh'
check e2e '# argo-ci lane: vm
make test'
check ui '# argo-ci lane: vm
# argo-ci paths: web/**
make ui'
check docs '# argo-ci lane: vm
# argo-ci paths: docs/**
make docs'
if [ -n "$sandbox" ]; then
  py=python:3.12-alpine@sha256:1b668429b3511ab407d8e00648891631b0b1a4d7e15e3ca70f38ab5b91ad4ab4
  pg=postgres:16.4@sha256:e62fbf9d3e2b49816a32c400ed2dba83e3b361e6833e624024309c35d334b412
  check api "# argo-ci lane: sandbox
# argo-ci image: $py
# argo-ci service: db $pg 5432
# argo-ci service-env: db POSTGRES_HOST_AUTH_METHOD=trust PGDATA=/tmp/pgdata
# argo-ci service-command: db docker-entrypoint.sh postgres
# argo-ci service: cache quay.io/octo/cache:1.0@sha256:$(printf '%064d' 0) 6379
# argo-ci service-command: cache cache-server --port 6379
. /ci-checks/tools.sh
ci_wait_service 5432"
  check jobs "# argo-ci lane: sandbox
# argo-ci image: registry.example.org/octo/py:3@sha256:$(printf '%064d' 1)
# argo-ci paths: jobs/**
python -m unittest"
fi
printf '# tools.sh\n' >/ci-checks/tools.sh

# The repo: main is A (every folder) then C (web/ only), a PR branch from C
# changing web/ (B), and GitHub's merge of B into main (M) at
# refs/pull/1/merge. Fixed dates, so every scenario
# makes the same commits and two runs' Statuses can be compared.
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.org
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.org
export GIT_AUTHOR_DATE=2026-10-16T00:00:00Z GIT_COMMITTER_DATE=2026-10-16T00:00:00Z
git init -q --bare -b main /srv/octo-repo.git
git -C /srv/octo-repo.git config uploadpack.allowAnySHA1InWant true
git init -q -b main /tmp/w
cd /tmp/w
mkdir src docs web
echo a >src/a
echo d >docs/d
echo w >web/w
git add -A
git commit -q -m A
echo w1 >web/w
git commit -q -am C
c=$(git rev-parse HEAD)
git checkout -q -b pr
echo w2 >web/w
git commit -q -am B
b=$(git rev-parse HEAD)
git checkout -q main
git merge -q --no-ff -m M pr
m=$(git rev-parse HEAD)
git push -q /srv/octo-repo.git "$c:refs/heads/main" "$b:refs/heads/pr" "$m:refs/pull/1/merge"
cd /
printf '{"head": "%s", "merge": "%s"}\n' "$b" "$m" >/t/pr.json

# repo-ci's clone of https://github.com/<repo>.git reads the repo above.
export GIT_CONFIG_COUNT=1
export GIT_CONFIG_KEY_0=url.file:///srv/.insteadOf
export GIT_CONFIG_VALUE_0=https://github.com/octo-org/
export GITHUB_API=http://github:8080

# step NAME ACTION [VAR=value ...]: one github step, with the env Argo
# gives it (ci-report.yaml, template github).
step() {
  name=$1 action=$2
  shift 2
  set -- REPO=$repo SHA="$sha" ACTION="$action" CHECKS='[]' CHECK= RC= RUN= WHY= FAILURES='[]' \
    HANDOFF= PARENT_URL= TARGET_URL="$target" POD= "$@"
  [ -z "$log_url" ] || set -- LOG_URL="$log_url" "$@"
  env "$@" sh "$scripts/github-step.sh" >>"$out/$name.log" 2>&1
}

run() {
  name=$1 ref=$2 sha=$3
  target="http://argo.example.org/workflows/argo-ci/$name?uid=uid-$name"
  # The setup step: VM_LANE is ci-limits' vm-lane, VM_LANE_RUN the run's
  # own vm-lane parameter (empty).
  rm -f /tmp/handoff.json /tmp/sandbox.json
  # SANDBOX_LANE is ci-limits' sandbox-lane, IMAGE_MIRROR the Overlay's
  # image-mirror.
  env REPO=$repo SHA="$sha" REF="$ref" TARGET_URL="$target" VM_LANE_RUN= VM_LANE="$lane" \
    SANDBOX_LANE="$sandbox" IMAGE_MIRROR="docker.io/=mirror.example.org/hub/ quay.io/=mirror.example.org/quay/" \
    sh "$scripts/clone.sh" >"$out/$name.log" 2>&1
  mkdir -p "$out/$name"
  cp /tmp/checks.json /tmp/plain.json /tmp/vm.json /tmp/tested "$out/$name/"
  # The Engine before the Sandbox Lane handed on vm.json alone.
  [ -e /tmp/handoff.json ] || cp /tmp/vm.json /tmp/handoff.json
  cp /tmp/handoff.json "$out/$name/"
  [ ! -e /tmp/sandbox.json ] || cp /tmp/sandbox.json "$out/$name/"
  printf '%s\n' "$sha" >"$out/$name/sha"
  step "$name" pending CHECKS="$(cat /tmp/checks.json)"
  for c in $(jq -r '.[].name' /tmp/plain.json); do
    if [ -n "$log_url" ]; then
      step "$name" report CHECK="$c" RC=1 POD="$name-$c-pod"
    else
      step "$name" report CHECK="$c" RC=0
    fi
  done
  [ -z "$log_url" ] || step "$name" report CHECK=broken RC= POD="$name-broken-pod"
  handoff=
  [ "$(jq length /tmp/handoff.json)" -eq 0 ] || handoff="$name-vm"
  step "$name" finish RUN=Succeeded HANDOFF="$handoff" CHECKS="$(cat /tmp/handoff.json)"
  echo "ran $name ($ref, VM Lane $lane)"
}

run branch main "$c"
run pr pull/1 "$b"

if [ -n "$sandbox" ]; then
  check api "# argo-ci lane: sandbox
# argo-ci image: $py
# argo-ci service: db postgres:16.4 5432"
  mkdir -p "$out/bad-header"
  if env REPO=$repo SHA="$b" REF=main TARGET_URL=http://argo.example.org/bad VM_LANE_RUN= VM_LANE="$lane" \
      SANDBOX_LANE="$sandbox" IMAGE_MIRROR= sh "$scripts/clone.sh" >"$out/bad-header/log" 2>&1; then
    echo 0 >"$out/bad-header/rc"
  else
    echo 1 >"$out/bad-header/rc"
  fi
fi
