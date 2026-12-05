# The weekly Performance Review job (performance.yaml): runs review.sh, keeps
# its rollup in the Config Repo and opens the week's issue there, plus one
# ci-priority issue for each Judged Repo and speed Target it missed (the
# speed issues, below). Written for being run again: a retry in the same
# week finds the rollup and the issues and changes nothing. It reads
# Prometheus and writes only issues and the rollup file; it opens no PRs and
# sets no statuses, and asks GitHub for a token with just those two
# permissions.
#
# CONFIG_REPO is the Config Repo (owner/name); empty, the job only prints the
# report. ROLLUP_PATH is the folder in it that holds the rollups, one
# <week>.json each. The environment review.sh needs is also needed here.
# GITHUB_LIB is the CI App's helpers (ci-scripts' github.sh).
set -eu
here=$(cd "$(dirname "$0")" && pwd)
OUT_DIR=$(mktemp -d)
export OUT_DIR
trap 'rm -rf "$OUT_DIR"' EXIT
# review.sh and the speed issues read the same week: one REVIEW_TIME for both.
REVIEW_TIME=${REVIEW_TIME:-$(date +%s)}
export REVIEW_TIME
# The week reviewed is the one that just ended: a Monday run reads the seven
# days before it.
export WEEK=${WEEK:-$(date -u -d "@$((REVIEW_TIME - 604800))" +%G-W%V)}
GRAFANA_URL=${GRAFANA_URL:-${GRAFANA:-}}
board="${GRAFANA:-}/d/argo-ci-performance?var-namespace=$CI_NAMESPACE"
[ -n "${CONFIG_REPO:-}" ] && . "${GITHUB_LIB:-/ci-scripts/github.sh}"
rollup_dir="${ROLLUP_PATH%/}"
rollup_file="$rollup_dir/$WEEK.json"
HISTORY_DIR="$OUT_DIR/history"
TWEAKS_FILE="$OUT_DIR/tweaks.json"
export HISTORY_DIR TWEAKS_FILE
mkdir -p "$HISTORY_DIR"
echo '[]' >"$TWEAKS_FILE"
if [ -n "${CONFIG_REPO:-}" ]; then
  # pull_requests: read, for the Tweaks; issues and contents: write, for the
  # issue and the rollup. Nothing else.
  TOKEN=$(token_for "$CONFIG_REPO" '{"issues":"write","contents":"write","pull_requests":"read"}')
  # The earlier weeks' rollups (at most 12), not this week's own.
  if listing=$(gh_api GET "/repos/$CONFIG_REPO/contents/$rollup_dir" 2>/dev/null); then
    for name in $(printf '%s' "$listing" | jq -r --arg w "$WEEK.json" \
        '[.[] | select(.type == "file" and (.name | test("^[0-9]{4}-W[0-9]{2}\\.json$")) and .name < $w) | .name] | sort | reverse | .[:12][]'); do
      gh_api GET "/repos/$CONFIG_REPO/contents/$rollup_dir/$name" | jq -r '.content' | base64 -d >"$HISTORY_DIR/$name"
    done
  fi
  gh_api GET "/repos/$CONFIG_REPO/pulls?state=closed&sort=updated&direction=desc&per_page=100" \
    | jq -c '[.[] | select(.merged_at != null and any(.labels[]?; .name == "perf-tweak"))
        | {number, title, merged_at, url: .html_url,
           strategy: (((.body // "") | capture("^Strategy:[ \\t]*(?<s>[^\\s]+)"; "m") | .s) // ""),
           series: (((.body // "") | capture("^Series:[ \\t]*(?<s>[^\\s]+)"; "m") | .s) // "")}]' >"$TWEAKS_FILE"
fi

if [ "$(jq '[.[] | select(.strategy == "")] | length' "$TWEAKS_FILE")" != 0 ]; then
  echo "warning: perf-tweak PRs without a 'Strategy: <name>' line in their description cannot be judged: $(jq -r '[.[] | select(.strategy == "") | "#\(.number)"] | join(" ")' "$TWEAKS_FILE")" >&2
fi

# The repo's steps, as medians over the reviewed week (the seven days that
# ended at the last Monday 00:00 UTC, as review.sh reads them): noticing the
# push (either route), waiting for its Checks to start, and its slowest
# Check. A JSON list of {name, seconds}; a step Prometheus has no data for is
# left out. Read only for a repo that missed a Target. Scoped to this Install
# the way the Review scopes the miss: install where the series carry it
# (poller notice, time to start), namespace for the Check durations, which
# carry no install (as queries.json's check-duration-p95). pull-host-1's own
# notice series carry neither, so they count for every Install of the repo.
slowest_steps() {
  case "$1" in *[!A-Za-z0-9._/-]*) echo '[]'; return ;; esac
  cutoff=$((REVIEW_TIME - (REVIEW_TIME + 259200) % 604800))
  ask_prom() {
    curl -fsS --connect-timeout 10 --max-time 60 --retry 2 --retry-delay 5 --get \
      --data-urlencode "query=$1" --data-urlencode "time=$cutoff" "$PROMETHEUS_URL/api/v1/query" \
      | jq -ce 'if .status == "success" then .data.result else error("Prometheus: \(.error // .status)") end'
  }
  notice=$(ask_prom "histogram_quantile(0.5, sum by (le) (increase(argo_workflows_ci_time_to_notice_seconds_bucket{install=\"$INSTALL_NAME\", repo=\"$1\"}[7d]) or increase(ci_agent_time_to_notice_seconds_bucket{repo=\"$1\"}[7d])))") || return 1
  start=$(ask_prom "histogram_quantile(0.5, sum by (le) (increase(argo_workflows_ci_time_to_start_seconds_bucket{install=\"$INSTALL_NAME\", repo=\"$1\"}[7d])))") || return 1
  checks=$(ask_prom "histogram_quantile(0.5, sum by (le, check) (increase(argo_workflows_ci_outcome_duration_seconds_bucket{namespace=\"$CI_NAMESPACE\", repo=\"$1\"}[7d])))") || return 1
  jq -nc --argjson notice "$notice" --argjson start "$start" --argjson checks "$checks" '
    def secs: .value[1] | tonumber | select((isnan | not) and (isinfinite | not)) | round;
    [ ([$notice[] | secs] | max | select(. != null) | {name: "noticing the push", seconds: .}),
      ([$start[] | secs] | max | select(. != null) | {name: "waiting for Checks to start", seconds: .}),
      ([$checks[] | {name: "the Check \(.metric.check // "?")", seconds: secs}] | max_by(.seconds) | select(. != null)) ]'
}

# Read-only: nothing is written until the review has succeeded.
sh "$here/review.sh"

# One annotation for each merged Tweak, for the dashboards.
jq -r '.[] | "annotation \(.time / 1000 | todate) \(.text)"' "$OUT_DIR/annotations.json"

[ -n "${CONFIG_REPO:-}" ] || { echo "no Config Repo: the report above is all"; exit 0; }

# The rollup: written if it is new or has changed.
sha=""
if existing=$(gh_api GET "/repos/$CONFIG_REPO/contents/$rollup_file" 2>/dev/null); then
  sha=$(printf '%s' "$existing" | jq -r '.sha')
  printf '%s' "$existing" | jq -r '.content' | base64 -d >"$OUT_DIR/kept.json" 2>/dev/null || : >"$OUT_DIR/kept.json"
fi
if [ -n "$sha" ] && cmp -s "$OUT_DIR/kept.json" "$OUT_DIR/rollup.json"; then
  echo "rollup $rollup_file is already there"
else
  gh_api PUT "/repos/$CONFIG_REPO/contents/$rollup_file" "$(jq -nc --arg m "Performance Review $WEEK rollup" \
    --arg c "$(base64 <"$OUT_DIR/rollup.json" | tr -d '\n')" --arg s "$sha" \
    '{message: $m, content: $c} + (if $s == "" then {} else {sha: $s} end)')" >/dev/null
  echo "wrote rollup $rollup_file"
fi

# The issue: one a week.
title="Performance Review $WEEK"
if gh_api GET "/repos/$CONFIG_REPO/issues?state=all&labels=performance-review&sort=created&direction=desc&per_page=100" \
    | jq -e --arg t "$title" 'any(.[]; .title == $t)' >/dev/null; then
  echo "issue \"$title\" is already open"
else
  body=$(printf '%s\n\n---\nDashboard: %s/d/argo-ci-performance?var-namespace=%s\nRollup: %s\nThis issue proposes only; make each Tweak in a pull request labelled `perf-tweak`, with a line `Strategy: <name>` in its description.\n' \
    "$(cat "$OUT_DIR/report.md")" "${GRAFANA:-}" "$CI_NAMESPACE" "$rollup_file")
  gh_api POST "/repos/$CONFIG_REPO/issues" "$(jq -nc --arg t "$title" --arg b "$body" \
    '{title: $t, body: $b, labels: ["performance-review"]}')" >/dev/null
  echo "opened issue \"$title\""
fi

# The speed issues (spec #1243, ticket #1250): one ci-priority issue for each
# Judged Repo and speed Target (push, VM) it missed this week, naming its
# slowest step, unless one is still open for the same repo and Target (a
# marker line in the body says which). Quiet Repos get none: they are judged
# as a group, and no one repo is to blame.
jq -c '(.speed.entries // [])[] | select(.judged) as $e
  | ({target: "push", m: $e.push}, {target: "VM", m: $e.vm})
  | select(.m != null and .m.status == "red") | {repo: $e.name, target, m, routes: $e.routes}' \
  "$OUT_DIR/rollup.json" >"$OUT_DIR/misses.jsonl"
if [ -s "$OUT_DIR/misses.jsonl" ]; then
  open_bodies=$(gh_api GET "/repos/$CONFIG_REPO/issues?state=open&labels=ci-priority&per_page=100" \
    | jq -c '[.[] | select(.state == "open" and .pull_request == null
        and any(.labels[]?; .name == "ci-priority")) | .body // ""]')
  while read -r miss; do
    repo=$(printf '%s' "$miss" | jq -r '.repo')
    target=$(printf '%s' "$miss" | jq -r '.target')
    marker="<!-- argo-ci-speed repo=$repo target=$target -->"
    if printf '%s' "$open_bodies" | jq -e --arg m "$marker" 'any(.[]; contains($m))' >/dev/null; then
      echo "a speed issue for $repo and the $target Target is already open"
      continue
    fi
    # A detail: with Prometheus failing on it the step is "not measured",
    # and the later issues and annotations still go out.
    steps=$(slowest_steps "$repo") || { echo "warning: no step timings for $repo" >&2; steps='[]'; }
    title="Speed: $repo misses the $target Target"
    body=$(jq -rn --argjson miss "$miss" --argjson steps "$steps" --arg marker "$marker" --arg week "$WEEK" \
      --argjson targets "$(jq -c '.speed.targets' "$OUT_DIR/rollup.json")" \
      --arg board "$board" --arg rollup "$rollup_file" --arg config "$CONFIG_REPO" '
      $miss.m as $m
      | ([$steps[] | select(.seconds > 0)]
         + [{name: "the rest (handing over, reporting, and the run itself on the Direct Route, which records no step timings)",
             seconds: ($m.p50 - ([$steps[].seconds] | add // 0))}
            | select(.seconds > 0 and ($steps | length) > 0)]) as $all
      | ($all | max_by(.seconds)) as $top
      | [$marker,
         (if $miss.target == "push"
          then "**\($miss.repo)** missed the push Target in the Performance Review of \($week): Time to Feedback from the push p50 \($m.p50)s and p95 \($m.p95)s against \($targets.push_p50 // "-")s and \($targets.push_p95)s, over \($m.pushes) pushes that needed no VM Run (both routes; Superseded commits left out)."
          else "**\($miss.repo)** missed the VM Target in the Performance Review of \($week): Time to Feedback from the push p95 \($m.p95)s against \($targets.vm_p95)s, over \($m.pushes) pushes that needed a VM Run (both routes; Superseded commits left out)." end),
         "",
         (if $top == null then "Slowest step: not measured (Prometheus has no step timings for this repo this week)."
          else "Slowest step: \($top.name), about \($top.seconds)s of the \($m.p50)s median (\(100 * $top.seconds / $m.p50 | floor)%)." end),
         (if ($all | length) > 0 then "Steps (medians over the week): " + ($all | map("\(.name) \(.seconds)s") | join("; ")) + "." else empty end),
         "Pushes by route this week: " + ($miss.routes // {} | to_entries | map("\(.key) \(.value)") | join(", ")) + ". Waiting for Checks to start and the Check timings come from the cluster route only.",
         "",
         "The weekly job opens no second issue for \($miss.repo) and the \($miss.target) Target while this one is open; close it once the repo meets the Target.",
         "", "---",
         "Dashboard: \($board)",
         "Rollup: \($rollup) in \($config)",
         "Weekly report: the issue \"Performance Review \($week)\""] | join("\n")')
    gh_api POST "/repos/$CONFIG_REPO/issues" "$(jq -nc --arg t "$title" --arg b "$body" \
      '{title: $t, body: $b, labels: ["ci-priority"]}')" >/dev/null
    echo "opened issue \"$title\""
  done <"$OUT_DIR/misses.jsonl"
fi

# The annotations: posted to Grafana once each, if it was given a token.
if [ -n "${GRAFANA_TOKEN:-}" ] && [ -n "${GRAFANA_URL:-}" ]; then
  jq -c '.[]' "$OUT_DIR/annotations.json" | while read -r note; do
    pr=$(printf '%s' "$note" | jq -r '.tags[1]')
    found=$(curl -fsS $CURL_LIMITS -H "Authorization: Bearer $GRAFANA_TOKEN" \
      "$GRAFANA_URL/api/annotations?tags=perf-tweak&tags=$pr" | jq 'length') || found=skip
    if [ "$found" = 0 ]; then
      printf '%s' "$note" | curl -fsS $CURL_LIMITS -X POST -H "Authorization: Bearer $GRAFANA_TOKEN" \
        -H "Content-Type: application/json" -d @- "$GRAFANA_URL/api/annotations" >/dev/null \
        || echo "warning: couldn't post the $pr annotation to Grafana; the issue and rollup are done" >&2
      echo "posted the $pr annotation to Grafana"
    fi
  done
fi
