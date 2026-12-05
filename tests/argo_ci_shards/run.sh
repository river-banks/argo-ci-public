#!/usr/bin/env bash
# Sharded checks (`# argo-ci shards: N`, ticket #547), without Docker or a
# cluster:
#   - ci_shard_pick (engine/checks-lib/tools.sh) puts every name on exactly one
#     shard, heaviest first, and falls back to the median for an unknown name;
#   - shard_join (the Engine's github.sh) posts argo-ci/<check> only once every
#     shard has reported, and says what failed.
# github.sh runs under sh in the step image, so it is tested under sh and bash.
#
#   tests/argo_ci_shards/run.sh
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
engine=$repo/engine
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

python3 - "$engine/scripts.yaml" "$work/github.sh" <<'PY'
import sys, yaml
class L(yaml.SafeLoader): pass
L.add_constructor("tag:yaml.org,2002:value", L.construct_yaml_str)
open(sys.argv[2], "w").write(yaml.load(open(sys.argv[1]), Loader=L)["data"]["github.sh"])
PY
sed -n '/^ci_shard_pick()/,/^}/p' "$engine/checks-lib/tools.sh" >"$work/pick.sh"

fails=0
ok() { printf 'ok    %s\n' "$1"; }
bad() { printf 'FAIL  %s\n%s\n' "$1" "${2:-}"; fails=$((fails + 1)); }
expect() { # LABEL WANT GOT
  if [ "$2" = "$3" ]; then ok "$1"; else bad "$1" "  want: $2
  got:  $3"; fi
}

# --- ci_shard_pick ---
printf 'a 600\nb 300\nc 300\nd 100\n' >"$work/w"
pick() { CI_SHARD=$1 CI_SHARDS=$2 bash -c ". '$work/pick.sh'; shift 2; ci_shard_pick \"\$@\"" _ "$1" "$2" "${@:3}" | tr '\n' ' '; }
expect "pick: shard 1 gets the heaviest alone" "a " "$(pick 1 3 "$work/w" a b c d e)"
expect "pick: an unknown name counts as the median (300)" "b e " "$(pick 2 3 "$work/w" a b c d e)"
expect "pick: the rest go to the lightest shard" "c d " "$(pick 3 3 "$work/w" a b c d e)"
all=$( (for i in 1 2 3; do pick $i 3 "$work/w" a b c d e f g; done) | tr ' ' '\n' | sort | grep . | tr '\n' ' ')
expect "pick: every name lands on exactly one shard" "a b c d e f g " "$all"
expect "pick: no weights file splits by name order" "a c " "$(pick 1 2 "$work/none" a b c d)"
expect "pick: one shard (or none set) gets everything" "a b c " "$(CI_SHARDS= bash -c ". '$work/pick.sh'; ci_shard_pick '$work/w' a b c" | tr '\n' ' ')"
if CI_SHARD=3 CI_SHARDS=2 bash -c ". '$work/pick.sh'; ci_shard_pick '$work/w' a b" >/dev/null 2>&1; then
  bad "pick: a shard outside 1..N is refused"
else ok "pick: a shard outside 1..N is refused"; fi

# --- shard_join ---
# Each case: the statuses CI has posted (newest first, as ci_statuses returns
# them), then what shard_join posts.
join() { # SHELL STATUSES_JSON -> the posts, one "state|context|description" per line
  local sh=$1
  printf '%s' "$2" >"$work/statuses.json"
  "$sh" -c "
    set -eu
    . '$work/github.sh'
    ci_statuses() { cat '$work/statuses.json'; }
    set_status() { printf '%s|%s|%s\n' \"\$3\" \"\$4\" \"\$5\"; }
    shard_join octo/repo abc123 ci-bot e2e
  "
}
st() { # ID STATE CONTEXT DESCRIPTION
  jq -nc --argjson id "$1" --arg s "$2" --arg c "$3" --arg d "$4" '{id: $id, state: $s, context: $c, description: $d, creator: {login: "ci-bot"}}'
}
for sh in sh bash; do
  s=$(jq -sc . <(st 9 success argo-ci/e2e-2of2 "Passed (pull host claim 3s, check 4m10s)") <(st 8 success argo-ci/e2e-1of2 "Passed (pull host claim 3s, check 2m0s)"))
  expect "$sh: all shards passed -> one success, slowest check named" "success|argo-ci/e2e|Passed (2 shards, slowest check 4m10s)" "$(join "$sh" "$s")"
  s=$(jq -sc . <(st 9 pending argo-ci/e2e-2of2 "Waiting for a VM") <(st 8 success argo-ci/e2e-1of2 "Passed (check 2m0s)"))
  expect "$sh: a shard still pending -> nothing posted" "" "$(join "$sh" "$s")"
  s=$(jq -sc . <(st 8 success argo-ci/e2e-1of3 "Passed (check 2m0s)") <(st 7 success argo-ci/e2e-2of3 "Passed (check 2m0s)"))
  expect "$sh: a shard with no status yet -> nothing posted" "" "$(join "$sh" "$s")"
  s=$(jq -sc . <(st 9 failure argo-ci/e2e-2of3 "Failed (exit 1): boom") <(st 8 success argo-ci/e2e-1of3 "Passed (check 2m0s)") <(st 7 error argo-ci/e2e-3of3 "Did not run: see the run"))
  expect "$sh: failed shards are named" "failure|argo-ci/e2e|Not passed: 2of3, 3of3" "$(join "$sh" "$s")"
  s=$(jq -sc . <(st 12 success argo-ci/e2e-1of2 "Passed (check 1m0s)") <(st 11 success argo-ci/e2e-2of2 "Passed") <(st 10 pending argo-ci/e2e-1of2 "Waiting") <(st 9 failure argo-ci/e2e-1of2 "old"))
  expect "$sh: only the newest status per shard counts" "success|argo-ci/e2e|Passed (2 shards, slowest check 1m0s)" "$(join "$sh" "$s")"
  s=$(jq -sc . <(st 13 success argo-ci/e2e "Passed (2 shards, slowest check 4m10s)") <(st 9 success argo-ci/e2e-2of2 "Passed (pull host claim 3s, check 4m10s)") <(st 8 success argo-ci/e2e-1of2 "Passed (check 2m0s)"))
  expect "$sh: the joined status already says it -> not posted again" "" "$(join "$sh" "$s")"
  s=$(jq -sc . <(st 12 success argo-ci/e2e-3of3 "Passed (check 1m0s)") <(st 11 success argo-ci/e2e-2of3 "Passed (check 1m0s)") <(st 10 success argo-ci/e2e-1of3 "Passed (check 1m0s)") <(st 5 success argo-ci/e2e-1of2 "old run") <(st 4 success argo-ci/e2e-2of2 "old run"))
  expect "$sh: shards left by a run with another count are ignored" "success|argo-ci/e2e|Passed (3 shards, slowest check 1m0s)" "$(join "$sh" "$s")"
  s=$(jq -sc . <(st 9 success argo-ci/e2e-extra-1of1 "Passed") <(st 8 success argo-ci/other-1of2 "Passed"))
  expect "$sh: another check's shards are not this one's" "" "$(join "$sh" "$s")"
done

[ "$fails" -eq 0 ] || { echo "$fails failed"; exit 1; }
echo "all passed"
