# The Performance Review's speed section: Time to Feedback from the push for
# each Judged Repo and for the Quiet Repos, against the push Targets (a
# commit that needed a VM Run against the VM Target), from ttf-push-buckets.
# Spec #1243, ticket #1245.
#
# review.sh runs it as its own jq program; its input and output are in
# review.sh ("Sections").
#
# Both routes record the same histogram with the same labels (repo, vm,
# route, superseded; engine/docs/logs.md), so a commit pull-host-1 answered itself
# counts the same as one the cluster answered. Superseded commits are left
# out of the timings and of the count. A repo with at least
# settings.judged_repo_pushes counted pushes in the 7 days (20 when the
# Overlay sets none, as GLOSSARY.md says) is a Judged Repo with its own line;
# the rest are pooled into one Quiet Repos line. Each line judges the
# commits that needed no VM Run against push p50/p95 and those that did
# against the VM Target's p95. With no push Targets set, the lines give the
# numbers without red or green.
#
# Rollup: {judged_repo_pushes, targets: {push_p50, push_p95, vm_p95},
#   entries: [{name, judged, repos, pushes, routes: {<route>: n},
#              push: {pushes, p50, p95, status} | null,
#              vm: {pushes, p50, p95, status} | null,
#              status}]}
# one entry per Judged Repo (busiest first) and, if any, one named
# "Quiet Repos"; status is "green", "red" or null (no Target to judge by).
# The weekly job opens its ci-priority issues from it (job.sh), and later
# weeks and the board read it.
#
# No series at all, or a series without repo, vm, route or le, fails the
# Review: silence must not look like good news.

def le_value: if . == "+Inf" then infinite else tonumber end;

# Prometheus' histogram_quantile over [{le, count}] (cumulative counts, one
# per bucket bound, summed already), unrounded: null when nothing was counted.
def quantile($q):
  (sort_by(.le) | reduce .[] as $b ([]; . + [{le: $b.le,
     count: ([$b.count, (if length > 0 then .[-1].count else 0 end)] | max)}])) as $bs
  | ($bs[-1].count // 0) as $total
  | if $total <= 0 then null
    else ($q * $total) as $rank
    | (first(range(0; $bs | length) | select($bs[.].count >= $rank)) // ($bs | length - 1)) as $i
    | if $bs[$i].le == infinite then (if $i == 0 then null else $bs[$i - 1].le end)
      else (if $i == 0 then 0 else $bs[$i - 1].le end) as $lower
      | (if $i == 0 then 0 else $bs[$i - 1].count end) as $before
      | if $bs[$i].count == $before then $bs[$i].le
        else $lower + ($bs[$i].le - $lower) * ($rank - $before) / ($bs[$i].count - $before) end
      end
    end;

# Series -> [{le, count}] summed across every other label.
def buckets: group_by(.le) | map({le: .[0].le, count: (map(.count) | add)});

# The counted pushes in a set of series: their +Inf buckets.
def pushes: [.[] | select(.le == infinite) | .count] | add // 0 | round;

def measure($series; $p95_target; $p50_target):
  ($series | pushes) as $n
  | if $n == 0 then null
    else ($series | buckets) as $b
    | {pushes: $n, p50: ($b | quantile(0.5)), p95: ($b | quantile(0.95))}
    # Judged on the unrounded quantiles, as the board's recording rules
    # divide them by the Target; rounded only for the lines and the rollup.
    | . + {status: (if $p95_target == null then null
                    elif .p95 <= $p95_target and ($p50_target == null or .p50 <= $p50_target) then "green"
                    else "red" end)}
    | .p50 |= (if . == null then null else round end)
    | .p95 |= (if . == null then null else round end)
    end;

def entry($name; $judged; $repos; $series; $t):
  {name: $name, judged: $judged, repos: $repos, pushes: ($series | pushes),
   routes: ($series | map(select(.le == infinite)) | group_by(.route)
            | map({key: .[0].route, value: (map(.count) | add | round)}) | from_entries),
   push: measure($series | map(select(.vm != "true")); $t.push_p95; $t.push_p50),
   vm: measure($series | map(select(.vm == "true")); $t.vm_p95; null)}
  | . + {status: ([.push, .vm | select(. != null) | .status] as $s
                  | if any($s[]; . == "red") then "red"
                    elif ($s | length) > 0 and all($s[]; . == "green") then "green"
                    else null end)};

def verdict: if . == "green" then "🟢 green" elif . == "red" then "🔴 red" else "not judged" end;

def describe($e; $t):
  "- \($e.status | verdict): **\($e.name)**"
  + (if $e.judged then "" else " (\($e.repos | join(", ")))" end)
  + ": "
  + ([ (if $e.push != null then
          "p50 \($e.push.p50)s, p95 \($e.push.p95)s"
          + (if $t.push_p95 != null then " against \($t.push_p50 // "-")s/\($t.push_p95)s" else "" end)
          + " (\($e.push.pushes) pushes)" else empty end),
       (if $e.vm != null then
          "VM commits p95 \($e.vm.p95)s"
          + (if $t.vm_p95 != null then " against \($t.vm_p95)s" else "" end)
          + " (\($e.vm.pushes) pushes)" else empty end) ] | join("; "))
  + "; \($e.pushes) pushes in all ("
  + ($e.routes | to_entries | map("\(.key) \(.value)") | join(", ")) + ")";

# The cluster recorded the histogram with repo and install only until
# 88e16c0 (#1263, live 3 Dec 2026) added vm, route and superseded. A week
# that began before LABELS_LIVE can still hold those older series: they are
# counted as route "before labels", needing no VM Run and not Superseded,
# and the section says how many. From the first week that began after it,
# a series without the labels fails the Review again.
def LABELS_LIVE: 1796342400;   # 2026-12-04T00:00:00Z

(.results["ttf-push-buckets.now"] // []) as $all
| if ($all | length) == 0 then
    error("speed: no Time to Feedback from the push this week (ttf-push-buckets has no series)")
  else . end
# A series (all its buckets) that counted nothing this week says nothing
# either way, so it is left out.
| ($all | group_by(.metric | del(.le))
   | map(select(any(.[]; .metric.le == "+Inf" and (.value[1] | tonumber) > 0)))
   | add // []) as $raw
| (.now - (.now + 259200) % 604800 - 604800) as $week_start
| ([ "repo", "le" ] + (if $week_start < LABELS_LIVE then [] else [ "vm", "route" ] end)
   | map(. as $l | select(any($raw[]; .metric | has($l) | not)))) as $missing
| if ($missing | length) > 0 then
    error("speed: ttf-push-buckets has series without the label(s) \($missing | join(", ")), which every route records")
  else . end
| {push_p50: .targets.push_p50, push_p95: .targets.push_p95, vm_p95: .targets.vm} as $t
| (.settings.judged_repo_pushes // 20) as $threshold
| [ $raw[] | select(.metric.superseded != "true")
    | {repo: .metric.repo, vm: (.metric.vm // "false"), route: (.metric.route // "before labels"),
       le: (.metric.le | le_value), count: (.value[1] | tonumber)} ] as $series
| ([ $series[] | select(.route == "before labels") ] | pushes) as $unlabelled
| ($series | group_by(.repo) | map({repo: .[0].repo, series: ., pushes: pushes})) as $repos
| ($repos | map(select(.pushes >= $threshold)) | sort_by(-.pushes, .repo)) as $judged
| ($repos | map(select(.pushes < $threshold)) | sort_by(.repo)) as $quiet
| ([ $judged[] | entry(.repo; true; [.repo]; .series; $t) ]
   + (if ($quiet | length) > 0
      then [ entry("Quiet Repos"; false; [$quiet[].repo]; [$quiet[].series[]]; $t) ] else [] end)) as $entries
| {lines: (["## Speed",
            "Time to Feedback from the push, this week, for each Judged Repo (at least \($threshold) counted pushes) and for the Quiet Repos together. Superseded commits are left out; commits that needed a VM Run are judged against the VM Target."]
           + (if $unlabelled > 0 then ["\($unlabelled) pushes were recorded before the cluster labelled VM Runs, routes and Superseded commits (3 Dec): they count as \"before labels\", as needing no VM Run and as not Superseded."] else [] end)
           + [ $entries[] | describe(.; $t) ]
           + [""]),
   rollup: {judged_repo_pushes: $threshold, targets: $t, entries: $entries}}
