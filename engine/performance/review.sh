# The Performance Review (GLOSSARY.md): reads the Install's Prometheus with
# the fixed query pack (queries.json), compares this week with last week and
# with the Targets, and matches what it finds to the Strategies
# (strategies.json). Writes report.md and rollup.json to $OUT_DIR and prints
# the report. It only reads Prometheus. Runs by hand as well as in the weekly
# job (job.sh): the same environment either way.
#
#   PROMETHEUS_URL=http://localhost:9090 CI_NAMESPACE=argo-ci INSTALL_NAME=my-install \
#   TARGET_PLAIN_P95_SECONDS=300 TARGET_VM_P95_SECONDS=1800 TARGET_BROKEN_SHARE=0.02 \
#   TARGET_PUSH_P50_SECONDS=180 TARGET_PUSH_P95_SECONDS=360 \
#   OUT_DIR=/tmp/review sh review.sh
#
# Fails, rather than reporting a quiet week, when Prometheus cannot be
# reached or has none of the signals: silence must not look like good news.
# WEEK is the ISO week being reviewed (default: this one). QUERIES,
# STRATEGIES and REVIEW_JQ default to the files beside this one.
# Tweaks (GLOSSARY.md): TWEAKS_FILE is a JSON list of merged `perf-tweak` pull
# requests (number, title, merged_at, strategy, series), HISTORY_DIR holds
# earlier weeks' rollups; with them the Review judges each Tweak and writes
# annotations.json, one per merge, for the dashboards. REVIEW_TIME (epoch
# seconds, default now) is when the review runs.
#
# Optional, from the Overlay's values (overlay-values.yaml); unset or empty,
# each reaches the sections as null and the Review is what it was without it:
#   JUDGED_REPO_PUSHES    counted pushes in 7 days that make a Judged Repo
#   FLAKY_LIST_CAP        Checks the Flaky list may hold
#   FLAKY_AGE_LIMIT_DAYS  days a Check may stay on the Flaky list
#   TARGET_TRUST_DUE, TARGET_SPEED_DUE, TARGET_PORTABLE_DUE,
#   TARGET_SECOND_INSTALL_DUE   each Target's due date, YYYY-MM-DD
#
# Sections: speed, trust and doubles (Double Runs), in that order, one jq
# file each in SECTIONS_DIR (default: sections/ beside this file). Each runs
# as its own program on one JSON document:
#   {week, install, now, queries, results, history,
#    targets: {plain, vm, broken, push_p50, push_p95,
#              due: {trust, speed, portable, second_install}},
#    settings: {judged_repo_pushes, flaky_list_cap, flaky_age_limit_days}}
# (results as review.jq has them, every query's, a section's own included),
# and prints {lines: [Markdown lines], rollup: <any, or null for none>}. Its
# lines go in the report after the headline; a rollup that is not null is
# kept as rollup.<section>. A section that fails (jq's error()) fails the
# Review. A query with a "section" in queries.json is for its section only:
# the Review's own measurements, findings and "No data" list leave it out.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
: "${PROMETHEUS_URL:?}" "${CI_NAMESPACE:?}" "${INSTALL_NAME:?}" "${OUT_DIR:?}"
: "${TARGET_PLAIN_P95_SECONDS:?}" "${TARGET_VM_P95_SECONDS:?}" "${TARGET_BROKEN_SHARE:?}"
QUERIES=${QUERIES:-$here/queries.json}
STRATEGIES=${STRATEGIES:-$here/strategies.json}
REVIEW_JQ=${REVIEW_JQ:-$here/review.jq}
SECTIONS_DIR=${SECTIONS_DIR:-$here/sections}
WEEK=${WEEK:-$(date +%G-W%V)}
REVIEW_TIME=${REVIEW_TIME:-$(date +%s)}
# The queries read the week that ended at the last Monday 00:00 UTC, whenever
# the job runs, so a retry later in the week measures the same seven days and
# agrees with the rollup and issue it already made. (The epoch began on a
# Thursday, three days after a Monday.)
CUTOFF=$((REVIEW_TIME - (REVIEW_TIME + 259200) % 604800))
# The push Targets are optional, so a hand run from before they existed still
# works: empty, that measurement is reported without a Target.
TARGET_PUSH_P50_SECONDS=${TARGET_PUSH_P50_SECONDS:-}
TARGET_PUSH_P95_SECONDS=${TARGET_PUSH_P95_SECONDS:-}
TWEAKS_FILE=${TWEAKS_FILE:-}
HISTORY_DIR=${HISTORY_DIR:-}
for s in speed trust doubles; do
  [ -r "$SECTIONS_DIR/$s.jq" ] || { echo "no section $SECTIONS_DIR/$s.jq" >&2; exit 1; }
done
mkdir -p "$OUT_DIR"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

# ask QUERY: Prometheus' instant vector for it, in $work/<id>.<now|prev>.json.
ask() {
  expr=$(printf '%s' "$3" | sed "s/@NAMESPACE@/$CI_NAMESPACE/g; s/@INSTALL@/$INSTALL_NAME/g; s/@OFFSET@/$4/g")
  curl -fsS --connect-timeout 10 --max-time 60 --retry 2 --retry-delay 5 --get \
    --data-urlencode "query=$expr" --data-urlencode "time=$CUTOFF" "$PROMETHEUS_URL/api/v1/query" \
    | jq -ce 'if .status == "success" then .data.result else error("Prometheus: \(.error // .status)") end' \
    >"$work/$1.$2.json"
}
jq -r '.[] | [.id, .query] | @tsv' "$QUERIES" >"$work/queries.tsv"
while IFS="$(printf '\t')" read -r id query; do
  ask "$id" now "$query" "" || { echo "Prometheus query $id failed" >&2; exit 1; }
  ask "$id" prev "$query" "offset 7d" || { echo "Prometheus query $id (last week) failed" >&2; exit 1; }
done <"$work/queries.tsv"

jq -nc 'reduce inputs as $v ({}; .[input_filename | split("/")[-1] | rtrimstr(".json")] = $v)' \
  "$work"/*.now.json "$work"/*.prev.json >"$work/results.json"
if [ -n "$TWEAKS_FILE" ] && [ -s "$TWEAKS_FILE" ]; then cp "$TWEAKS_FILE" "$work/tweaks.json"; else echo '[]' >"$work/tweaks.json"; fi
# Earlier rollups, oldest first (their names are the weeks).
echo '[]' >"$work/history.json"
if [ -n "$HISTORY_DIR" ] && ls "$HISTORY_DIR"/*.json >/dev/null 2>&1; then
  jq -sc 'sort_by(.week)' "$HISTORY_DIR"/*.json >"$work/history.json"
fi
jq -nc --arg p "$TARGET_PLAIN_P95_SECONDS" --arg v "$TARGET_VM_P95_SECONDS" \
  --arg b "$TARGET_BROKEN_SHARE" --arg p50 "$TARGET_PUSH_P50_SECONDS" --arg p95 "$TARGET_PUSH_P95_SECONDS" \
  --arg trust "${TARGET_TRUST_DUE:-}" --arg speed "${TARGET_SPEED_DUE:-}" \
  --arg portable "${TARGET_PORTABLE_DUE:-}" --arg second "${TARGET_SECOND_INSTALL_DUE:-}" \
  'def opt: if . == "" then null else tonumber end;
   def date: if . == "" then null else . end;
   {plain: ($p | tonumber), vm: ($v | tonumber), broken: ($b | tonumber),
    push_p50: ($p50 | opt), push_p95: ($p95 | opt),
    due: {trust: ($trust | date), speed: ($speed | date), portable: ($portable | date),
          second_install: ($second | date)}}' >"$work/targets.json"
jq -nc --arg j "${JUDGED_REPO_PUSHES:-}" --arg c "${FLAKY_LIST_CAP:-}" --arg a "${FLAKY_AGE_LIMIT_DAYS:-}" \
  'def opt: if . == "" then null else tonumber end;
   {judged_repo_pushes: ($j | opt), flaky_list_cap: ($c | opt), flaky_age_limit_days: ($a | opt)}' \
  >"$work/settings.json"
jq -n --slurpfile queries "$QUERIES" --slurpfile results "$work/results.json" \
  --slurpfile history "$work/history.json" --slurpfile targets "$work/targets.json" \
  --slurpfile settings "$work/settings.json" --arg week "$WEEK" --arg install "$INSTALL_NAME" \
  --argjson now "$REVIEW_TIME" \
  '{week: $week, install: $install, now: $now, queries: $queries[0], results: $results[0],
    history: $history[0], targets: $targets[0], settings: $settings[0]}' >"$work/section-input.json"
for s in speed trust doubles; do
  jq -c -f "$SECTIONS_DIR/$s.jq" "$work/section-input.json" >"$work/section.json" \
    || { echo "Performance Review section $s failed" >&2; exit 1; }
  # Exactly one {lines, rollup} object: none, or more than one, fails the run.
  jq -sce --arg name "$s" 'if length == 1 and (.[0] | type) == "object" and (.[0].lines | type) == "array"
        and all(.[0].lines[]; type == "string") and (.[0] | has("rollup"))
      then .[0] | {name: $name, lines, rollup}
      else error("section \($name): must print one {lines: [strings], rollup}, printed \(length) value(s)") end' \
    "$work/section.json" >"$work/section.$s.json" || exit 1
done
jq -sc . "$work/section.speed.json" "$work/section.trust.json" "$work/section.doubles.json" >"$work/sections.json"
jq -n --slurpfile queries "$QUERIES" --slurpfile strategies "$STRATEGIES" \
  --slurpfile results "$work/results.json" --arg week "$WEEK" --arg install "$INSTALL_NAME" \
  --slurpfile tweaks "$work/tweaks.json" --slurpfile history "$work/history.json" --argjson now "$REVIEW_TIME" \
  --slurpfile targets "$work/targets.json" --slurpfile sections "$work/sections.json" \
  '$targets[0] as $targets | $sections[0] as $sections | $queries[0] as $queries | $strategies[0] as $strategies | $results[0] as $results | $tweaks[0] as $tweaks | $history[0] as $history | '"$(cat "$REVIEW_JQ" | sed '/^#/d')" \
  >"$work/review.json"
if [ "$(jq '.rollup.measurements | length' "$work/review.json")" = 0 ]; then
  echo "Prometheus has none of the signals the Review reads; not reporting a quiet week" >&2
  exit 3
fi
jq -r '.report' "$work/review.json" >"$OUT_DIR/report.md"
jq -S '.rollup' "$work/review.json" >"$OUT_DIR/rollup.json"
jq '.annotations' "$work/review.json" >"$OUT_DIR/annotations.json"
cat "$OUT_DIR/report.md"
