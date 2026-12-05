# The Performance Review's trust section: the trust Target's red or green
# line (spec #1243, ticket #1247), from
#   - Broke: this week's share of Check attempts where CI broke (broken-share)
#     against the Target, and how many days running it has held, carried on
#     from last week's rollup;
#   - the Flaky list (flaky-list) against its cap and age limit, from the
#     Overlay's values (flaky_list_cap, flaky_age_limit_days);
#   - the commits Superseded by a newer push (superseded-commits), counted
#     here; the Review's timings already leave them out.
#
# review.sh runs it as its own jq program; its input and output are in
# review.sh ("Sections").
#
# Days running count whole Review weeks, so a held week adds 7 and a missed
# one, or one with no reading, starts again from 0. Last week's rollup only
# counts when it is the week just before this one: a skipped week was never
# read, so it can't count as held.
#
# The counts are lower bounds (engine/docs/logs.md: a series that counted
# once in the week reads 0), so the Flaky list and Superseded are "at least"
# what they show.
# A Check that left the Flaky list during the week is aged as if still on
# it, which can only turn trust red, never green.

# Days running the Broke share must hold for the Target, and the days one
# Review week adds.
7 as $needed
| 7 as $week_days
# The end of the week the queries read (review.sh's CUTOFF).
| (.now - ((.now + 259200) % 604800)) as $ended
| .targets.broken as $target
| .targets.due.trust as $due
| .settings.flaky_list_cap as $cap
| .settings.flaky_age_limit_days as $limit

| def num: if type == "string" and test("^-?[0-9]+(\\.[0-9]+)?([eE][+-]?[0-9]+)?$") then tonumber else null end;
  # A query's series this week, without NaN (nothing to divide by).
  def series($id): [(.results[$id + ".now"] // [])[]
    | {labels: (.metric | del(.__name__)), value: (.value[1] | num)} | select(.value != null)];
  def pct: "\(. * 1000 | round / 10)%";
  def count($one): "\(.) \($one)\(if . == 1 then "" else "s" end)";

  # Broke
  (series("broken-share") | first | .value?) as $share
| ($share != null and $share <= $target) as $held
| ([.history[] | select(.trust.week_ended? == $ended - 604800)] | last | .trust.broke) as $last
| (if $held then $week_days + (if $last.held == true then $last.days_running else 0 end) else 0 end) as $days

  # Flaky list: one row per Check, aged from its latest join.
| (series("flaky-list") | map(.labels) | group_by([.repo, .check]) | map(max_by(.since))
   | map({repo, check, since, days: (($ended - (.since + "T00:00:00Z" | fromdateiso8601)) / 86400 | floor)})
  ) as $checks
| ($cap != null and ($checks | length) > $cap) as $over_cap
| (if $limit == null then [] else [$checks[] | select(.days > $limit) | "\(.repo) \(.check)"] end) as $past
| (($over_cap | not) and ($past | length) == 0) as $flaky_held

  # Superseded
| (series("superseded-commits") | map({key: (.labels.repo // "unknown"), value: (.value | round)})
   | map(select(.value > 0)) | sort_by(.key) | from_entries) as $superseded
| ([$superseded[]] | add // 0) as $superseded_total

| ($held and $days >= $needed and $flaky_held) as $green
| {lines: [
    "## Trust",
    "Trust Target: \(if $green then "green" else "red" end)\(if $due then " (due \($due))" else "" end).",
    (if $share == null then "- Broke: no reading this week (Target \($target | pct)), 0 days running within it (needs \($needed))."
     elif $held then "- Broke: \($share | pct) of Check attempts, Target \($target | pct): \($days) days running within it."
     else "- Broke: \($share | pct) of Check attempts, Target \($target | pct): missed, 0 days running within it (needs \($needed))." end),
    (if ($checks | length) == 0 then "- Flaky list: none seen this week."
     elif $cap == null and $limit == null then "- Flaky list: at least \($checks | length | count("Check")) (no cap or age limit set)."
     else "- Flaky list: at least \($checks | length | count("Check"))"
       + (if $cap != null then ", cap \($cap)" else "" end)
       + (if $over_cap then ": over the cap."
          elif $limit != null and ($past | length) == 0 then ", none on it longer than \($limit) days."
          else "." end) end),
    ($checks[] | "\(.repo) \(.check)" as $name | "  - \($name): \(.days | count("day")) on it (joined \(.since))"
       + (if any($past[]; . == $name) then ", past the \($limit)-day limit." else "." end)),
    (if $superseded_total == 0 then "- Superseded: none seen this week."
     else "- Superseded: at least \($superseded_total | count("commit")) ("
       + ($superseded | to_entries | map("\(.key) \(.value)") | join(", "))
       + "), left out of Time to Feedback." end),
    ""
  ],
  rollup: {
    green: $green, due: $due, week_ended: $ended,
    broke: {share: $share, target: $target, held: $held, days_running: $days},
    flaky: {checks: $checks, cap: $cap, age_limit_days: $limit, over_cap: $over_cap,
            past_age_limit: $past, held: $flaky_held},
    superseded: {total: $superseded_total, by_repo: $superseded}
  }}
