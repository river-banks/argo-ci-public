# The Performance Review's Double Run section (spec #1243, ticket #1248):
# Check attempts that answered a Check again for the same commit when nobody
# asked for it, by repo and route, from both routes (check-attempts,
# attempt="unasked"). A `/argo-ci rerun` and the one retry after CI broke are
# attempt="asked" and are not counted; nor is a Check's first attempt.
#
# review.sh runs it as its own jq program; its input and output are in
# review.sh ("Sections").
#
# The counts are lower bounds (engine/docs/logs.md: a series that counted
# once in the week reads 0), so the report says "at least" and "none seen". With no attempts
# recorded at all, on either route, it says No data rather than none.

def num: if type == "string" and test("^-?[0-9]+(\\.[0-9]+)?([eE][+-]?[0-9]+)?$") then tonumber else null end;
# A week's attempts: one row per series, its count rounded.
def attempts($when): [(.results["check-attempts." + $when] // [])[]
  | (.value[1] | num) as $v | select($v != null) | .metric + {count: ($v | round)}];
# Double Runs summed by a label: {value: count}, without zeros.
def by($label): group_by(.[$label]) | map({key: .[0][$label], value: (map(.count) | add)})
  | map(select(.value > 0)) | from_entries;

attempts("now") as $now
| attempts("prev") as $prev
| ($now | map(select(.attempt == "unasked"))) as $doubles
| ($doubles | map(.count) | add // 0) as $total
| (if $prev == [] then null else $prev | map(select(.attempt == "unasked") | .count) | add // 0 end) as $last_week
| ($doubles | by("repo")) as $by_repo
| if $now == [] then
    {lines: ["## Double Runs",
             "- No data: no Check attempts were recorded this week, so Double Runs could not be counted.", ""],
     rollup: {total: null, last_week: $last_week, by_repo: {}, by_route: {}}}
  else
    {lines: ["## Double Runs",
             (if $total == 0 then "- None seen this week."
              else "- At least \($total) Check attempt\(if $total == 1 then "" else "s" end) ran again for the same commit when nobody asked"
                + " (last week \($last_week // "not measured"))." end),
             ($by_repo | to_entries[] | .key as $repo
              | "  - \($repo): \(.value) (\($doubles | map(select(.repo == $repo)) | by("route")
                                           | to_entries | map("\(.key) \(.value)") | join(", ")))"),
             ""],
     rollup: {total: $total, last_week: $last_week, by_repo: $by_repo, by_route: ($doubles | by("route"))}}
  end
