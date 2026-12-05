# The Performance Review's judgement (review.sh runs it): the week's
# measurements against last week and the Targets, matched to Strategies.
# Inputs, all as --argjson or --slurpfile by review.sh:
#   $queries     queries.json
#   $strategies  strategies.json
#   $results     {"<query id>.now": <Prometheus vector>, "<id>.prev": ...}
#   $targets     {"plain": seconds, "vm": seconds, "broken": share,
#                 "push_p50": seconds or null, "push_p95": seconds or null,
#                 "due": {"trust": date or null, ...}}
#   $sections    each section's {name, lines, rollup}, in order (review.sh)
#   $tweaks      merged `perf-tweak` pull requests: number, title, merged_at,
#                strategy, series ("key=value,..." choosing which series)
#   $history     earlier weeks' rollups, oldest first
#   $now         epoch seconds
#   $week, $install
# Output: {report: <Markdown>, rollup: <small JSON kept in the Config Repo>,
# annotations: <one per merged Tweak, for the dashboards>}.

def num: select(type == "string" and test("^-?[0-9]+(\\.[0-9]+)?([eE][+-]?[0-9]+)?$")) | tonumber;
def round4: (. * 10000 | round) / 10000;
# A vector's series, without NaN (an empty histogram) and without __name__.
def vec($r): [($r // [])[] | (.value[1] | num) as $v | {labels: (.metric | del(.__name__)), value: ($v | round4)}];

# A section's own queries are its business, not the Review's.
($queries | map(select(.section == null))) as $queries
# One row per series that either week had.
| [ $queries[] as $q
  | vec($results[$q.id + ".now"]) as $now
  | vec($results[$q.id + ".prev"]) as $prev
  | ([$now[].labels, $prev[].labels] | unique)[] as $l
  | {id: $q.id, label: $q.label, unit: $q.unit, labels: $l,
     value: ([$now[] | select(.labels == $l) | .value] | first),
     prev: ([$prev[] | select(.labels == $l) | .value] | first)}
] as $rows

| def target_of($id):
    if $id == "broken-share" then $targets.broken
    elif $id == "ttf-push-p50" then $targets.push_p50
    elif $id == "ttf-push-p95" then $targets.push_p95
    else null end;
  # The push Targets judge the provisional Target's limits below, which say
  # met or missed; only these two also raise a finding when missed.
  def target($m):
    if $m.id == "ttf-p95" then $targets[$m.labels.lane // ""]
    elif $m.id == "broken-share" then $targets.broken
    else null end;
  ($rows | map(. + {target: target(.)})) as $ms

| def holds($c; $x; $cause):
    ($c.measurement == $x.id)
    and (($c.labels // {}) | to_entries | all(. as $e | $x.labels[$e.key] == $e.value))
    and (if $c.condition == "cause" then $cause != null
         elif $c.condition == "regressed" then
           ($x.value != null and $x.prev != null and $x.prev > 0
            and ($x.value - $x.prev) >= ($c.minimum // 0)
            and (($x.value - $x.prev) / $x.prev * 100) >= ($c.percent // 20))
         elif $c.condition == "above" then ($x.value != null and $x.value > $c.threshold)
         elif $c.condition == "sustained" then ($x.value != null and $x.prev != null
                                                and $x.value > $c.threshold and $x.prev > $c.threshold)
         elif $c.condition == "over-target" then ($x.target != null and $x.value != null and $x.value > $x.target)
         elif $c.condition == "vanished" then ($x.value == null and ($x.prev // 0) > 0)
         else false end);
  # A Strategy's `requires` clauses hold on a series of their measurement in
  # the same place as $x: the same host and Lane, where both series carry the
  # label. A series with neither label (a total) is everywhere.
  def same_place($r; $x):
    [("host", "lane") | select($r.labels[.] != null)] as $k
    | ($k | length) == 0
      or ([$k[] | select($x.labels[.] != null)] as $s
          | ($s | length) > 0 and all($s[]; $r.labels[.] == $x.labels[.]));
  def pick($x; $cause):
    ([$strategies.strategies[]
      | select(any(.when[]; holds(.; $x; $cause)))
      | select(all(.requires[]?; . as $r | any($ms[]; holds($r; .; null) and same_place(.; $x))))] | first) // null;
  # The biggest part of a missed Target: of its drivers in the same Lane,
  # the one that took longest. A measurement with no drivers is its own.
  def cause_of($b):
    ([$queries[] | select(.id == $b.id) | .drivers // []] | add // []) as $d
    | if ($d | length) == 0 then $b
      else ([$ms[] | select(.id as $i | $d | index($i))
             | select(.value != null and (.labels.lane // "") == ($b.labels.lane // ""))] | max_by(.value))
      end;
  def where: if .labels.check then "\(.labels.repo) \(.labels.check) (\(.labels.lane) Lane)"
             elif .labels.lane then "(\(.labels.lane) Lane)" else "" end;
  def at: where | if . == "" then "" else " " + . end;
  def fmt($v; $u): if $v == null then "none"
                   elif $u == "seconds" then "\(($v * 10 | round) / 10)s"
                   elif $u == "share" then "\(($v * 1000 | round) / 10)%"
                   else "\($v)" end;
  def change: if .value != null and .prev != null and .prev > 0 then (((.value - .prev) / .prev * 1000 | round) / 10) else null end;

  ([$ms[] | select(.target != null and .value != null and .value > .target)]
   | map(. as $b | (cause_of($b) // $b) as $c
         | {m: $c, cause: {id: $b.id, labels: $b.labels, value: $b.value, target: $b.target}})) as $breaches
| ($breaches + [$ms[] | select(pick(.; null) != null) | {m: ., cause: null}]
   | map(select(.m != null))
   | group_by([.m.id, .m.labels])
   | map(sort_by(.cause == null) | first)
   | sort_by(.cause == null)) as $cands
| ($cands | map(. as $c | pick($c.m; $c.cause) as $s
     | {id: $c.m.id, labels: $c.m.labels, value: $c.m.value, prev: $c.m.prev,
        change_percent: ($c.m | change), target: $c.cause,
        strategy: $s.name, tweak: $s.tweak, proof: $s.proof,
        label: $c.m.label, unit: $c.m.unit})) as $findings
| ([$queries[] | select(.id as $i | [$ms[] | select(.id == $i and .value != null)] | length == 0)]) as $missing
| ([$ms[] | select(.value != null and .prev != null and .prev > 0 and .value <= .prev * 0.8
                   and .unit != "count")]) as $improved
# The provisional Target (strategies.json): each limit, at the Install's Target
# for that measurement (overlay-values.yaml) where it has one, met or missed, and,
# once every limit has this week and last and the reset date has passed, new
# limits proposed from those two weeks: the worse week, rounded up (seconds to
# the next 30, shares to the next half percent).
| ($strategies.provisional_target // null) as $pt
| (if $pt == null then null else
    ([$pt.limits[] | . as $l
      | ([$ms[] | select(.id == $l.measurement)] | first) as $m
      | {measurement: $l.measurement, label: ($m.label // (($queries[] | select(.id == $l.measurement) | .label) // $l.measurement)),
         unit: ($m.unit // (($queries[] | select(.id == $l.measurement) | .unit) // "")),
         under: (target_of($l.measurement) // $l.under), value: $m.value, prev: $m.prev}
      | . + {met: (if .value == null then null else .value < .under end)}]) as $limits
    | (($pt.reset_after + "T00:00:00Z" | fromdateiso8601) <= $now
       and all($limits[]; .value != null and .prev != null)) as $due
    | {set: $pt.set, reset_after: $pt.reset_after, limits: $limits,
       reset: (if $due then [$limits[] | ([.value, .prev] | max) as $w
                 | {measurement, was: .under,
                    under: (if .unit == "share" then (($w / 0.005 | floor) + 1) * 0.005 | round4
                            else (($w / 30 | floor) + 1) * 30 end)}]
               else null end)}
  end) as $provisional
# Tweaks: judged by the first review whose week lies wholly after the merge,
# against the signal their Strategy names, in the series the Tweak names
# (else the worst one). Before is from the last rollup before the merge week
# (else last week's live value); under 10% either way is no change.
| def series_of($s): ($s // "" | split(",") | map(select(length > 0) | split("=") | {key: .[0], value: (.[1:] | join("="))}) | from_entries);
  def has_labels($want; $l): ($want | to_entries | all(. as $e | $l[$e.key] == $e.value));
  ([$history[] | .tweaks[]? | .number]) as $judged
| ([$tweaks[]
     | select((.merged_at | fromdateiso8601) <= ($now - 7 * 86400) and (.number as $n | ($judged | index($n)) == null))
     | . as $t
     | ([$strategies.strategies[] | select(.name == $t.strategy)] | first) as $s
     | select($s != null)
     | ($t.merged_at | fromdateiso8601 | strftime("%G-W%V")) as $mweek
     | series_of($t.series) as $want
     | ([$ms[] | select(.id == $s.proof.measurement and .value != null and has_labels($want; .labels))]
        | if $s.proof.direction == "down" then max_by(.value) else min_by(.value) end) as $cur
     | if $cur == null then
         {number: $t.number, strategy: $t.strategy, merged_at: $t.merged_at, measurement: $s.proof.measurement,
          labels: $want, before: null, after: null, change_percent: null, verdict: "no data"}
       else
         ([$history[] | select(.week < $mweek)] | last) as $base
         | (([$base.measurements[]? | select(.id == $cur.id and .labels == $cur.labels) | .value] | first) // $cur.prev) as $before
         | (if $before != null and $before > 0 then ((($cur.value - $before) / $before * 1000 | round) / 10) else null end) as $ch
         | {number: $t.number, strategy: $t.strategy, merged_at: $t.merged_at, measurement: $cur.id,
            labels: $cur.labels, before: $before, after: $cur.value, change_percent: $ch,
            verdict: (if $ch == null then "no data"
                      elif $ch <= -10 then (if $s.proof.direction == "down" then "improved" else "worse" end)
                      elif $ch >= 10 then (if $s.proof.direction == "down" then "worse" else "improved" end)
                      else "no change" end)}
       end]) as $verdicts
# A Strategy that has failed twice (no change or worse, on two Tweaks) is
# flagged, so people stop trying it.
| ([($history[] | .tweaks[]? | select(.verdict == "no change" or .verdict == "worse") | {strategy, number}),
     ($verdicts[] | select(.verdict == "no change" or .verdict == "worse") | {strategy, number})]
   | group_by(.strategy)
   | map({strategy: .[0].strategy, failed: ([.[].number] | unique)})
   | map(select((.failed | length) >= 2))) as $flags
| ($ms | map(select(.value != null))) as $present
| ([$provisional.limits[]? | select(.met == false) | .label] | join(", ")) as $pt_missed
| (if ($findings | length) > 0
   then "\($findings | length) finding\(if ($findings | length) == 1 then "" else "s" end), most important first."
        + (if $pt_missed != "" then " The provisional Target is missed too: \($pt_missed)." else "" end)
   elif $pt_missed != ""
   then "The provisional Target is missed: \($pt_missed). No Strategy fits it."
        + (if ($provisional.reset // null) != null then " A reset is proposed below." else "" end)
   elif ($provisional.reset // null) != null
   then "Nothing to fix. The provisional Target has two weeks of data: a reset is proposed below."
   else "Nothing to report: every Target is met and nothing regressed." end) as $headline
# Rules evaluated: each `listed` Strategy and the provisional Target, fired
# or not, or which query has no data for it yet.
| def no_data($c): [$ms[] | select(.id == $c.measurement and .value != null
                                   and ($c.condition != "sustained" or .prev != null))] | length == 0;
  def no_data_from: "no data yet from " + (map("\(.label) (\(.id))") | join(", "));
  ([$strategies.strategies[] | select(.listed) | . as $s
    | ([$findings[] | select(.strategy == $s.name) | where]) as $at
    | ([.when[], .requires[]? | select(no_data(.)) | .measurement] | unique
       | map(. as $id | {id: $id, label: (($queries[] | select(.id == $id) | .label) // $id)})) as $none
    | "- \(.name): " + (if ($at | length) > 0 then "fired \($at | join(", "))"
                        elif ($none | length) > 0 then ($none | no_data_from)
                        else "not fired" end)]
   + (if $provisional == null then [] else
       [$provisional.limits | map(select(.met == null) | {id: .measurement, label}) as $none
        | "- Provisional Target: " + (if $pt_missed != "" then "missed (\($pt_missed))"
                                     elif ($none | length) > 0 then ($none | no_data_from)
                                     else "met" end)] end)) as $rules

| {
  rollup: ({
    version: 1, week: $week, install: $install, strategies_version: $strategies.version,
    measurements: [$present[] | {id, labels, value}],
    findings: [$findings[] | {id, labels, value, prev, change_percent, target, strategy}],
    missing: [$missing[].id],
    tweaks: $verdicts,
    flags: $flags,
    provisional_target: (if $provisional == null then null
      else $provisional | {set, reset_after, limits: [.limits[] | {measurement, under, value, met}], reset} end)
  } + ([$sections[] | select(.rollup != null) | {key: .name, value: .rollup}] | from_entries)),
  annotations: [$tweaks[] | {time: ((.merged_at | fromdateiso8601) * 1000), tags: ["perf-tweak", "pr-\(.number)"],
                              text: "Tweak #\(.number): \(.title) (\(.strategy // "no Strategy named"))"}],
  report: ([
    "# Performance Review \($week) for \($install)", "",
    $headline, "",
    ($sections[] | .lines[]),
    ($findings | to_entries[] | .key as $i | .value as $f
      | ("## \($i + 1). \($f.label)\($f | at): \(fmt($f.value; $f.unit))",
         "It was \(if $f.prev == null then "not measured" else fmt($f.prev; $f.unit) end) last week\(if $f.change_percent != null then " (\(if $f.change_percent >= 0 then "+" else "" end)\($f.change_percent)%)" else "" end).",
         (if $f.target != null then "Target missed: Time to Feedback p95\($f.target | at) is \(fmt($f.target.value; "seconds")), Target \(fmt($f.target.target; "seconds"))." else empty end),
         (if $f.strategy != null
          then "Strategy **\($f.strategy)**: \($f.tweak)",
               "Proved by: \(($queries[] | select(.id == $f.proof.measurement) | .label) // $f.proof.measurement) going \($f.proof.direction) for the same Lane or Check."
          else "No Strategy fits: the signals that would name a cause have no data." end),
         "")),
    ($ms | map(select(.target != null and .value != null)) | if length == 0 then empty else
      ("## Targets", (.[] | "- \(.label)\(. | at): \(fmt(.value; .unit)) against \(fmt(.target; .unit)): \(if .value > .target then "missed" else "met" end)"), "") end),
    (if ($rules | length) == 0 then empty else ("## Rules evaluated", $rules[], "") end),
    (if $provisional == null then empty else
      ("## Provisional Target (set \($provisional.set))",
       ($provisional.limits[] | "- \(.label): \(fmt(.value; .unit)) against under \(fmt(.under; .unit)): \(if .met == null then "no data yet" elif .met then "met" else "missed" end)"),
       (if $provisional.reset != null
        then "Reset proposed from the last two weeks: \([$provisional.reset[] | . as $r | "\(($provisional.limits[] | select(.measurement == $r.measurement) | .label)) under \(fmt($r.under; ($provisional.limits[] | select(.measurement == $r.measurement) | .unit)))"] | join("; ")). Change it in strategies.json if it is agreed."
        else "Reset: from two weeks of data, on or after \($provisional.reset_after)." end),
       "") end),
    (if ($improved | length) == 0 then empty else
      ("## Improved", ($improved[] | "- \(.label)\(. | at): \(fmt(.value; .unit)), was \(fmt(.prev; .unit))"), "") end),
    (if ($verdicts | length) == 0 then empty else
      ("## Tweaks judged", ($verdicts[] | "- #\(.number) \(.strategy): **\(.verdict)** (\(.measurement), \(if .before == null then "no baseline" else "was \(.before)" end), now \(.after // "unknown"))"), "") end),
    (if ($flags | length) == 0 then empty else
      ("## Strategies that did not work", ($flags[] | "- **\(.strategy)** has failed \(if (.failed | length) == 2 then "twice" else "\(.failed | length) times" end) (Tweaks \(.failed | map("#\(.)") | join(", "))). Stop trying it, or find out why it does not help."), "") end),
    (if ($missing | length) == 0 then empty else
      ("## No data this week", ($missing[] | "- \(.label) (\(.id))"), "") end)
  ] | join("\n"))
}
