#!/bin/sh
# ci-watch: Prometheus metrics for an Argo Workflows CI queue (watch.yaml).
# Every INTERVAL seconds it reads the namespace's runs, pods, CronWorkflows
# and limits from the Kubernetes API and serves them on :PORT/metrics.txt
# (busybox httpd serves .txt as text/plain, which Prometheus reads).
# It reads only; alerts are in watch.yaml (PrometheusRule).
#
# Settings (environment):
#   NAMESPACE      the CI namespace
#   RUN_TEMPLATES  the WorkflowTemplates whose runs are CI runs, split by
#                  spaces: the Run's and the VM Run's (not the CronWorkflows')
#   LIMITS         ConfigMap whose keys are the CI's lock sizes; empty for none
#   CRON_COMPONENTS  the CronWorkflows whose finished runs say how a
#                  short-lived component is doing, as cron=component pairs
#                  split by spaces (#476). Default: the poller and the janitor.
#   PAGE           how many objects each read of a long list asks for at
#                  once (default 20)
#   INTERVAL       seconds from the start of one read to the start of the
#                  next (default 60); a read that takes longer is followed
#                  by the next after MIN_REST seconds (default 5)
#   PORT
set -u
PORT=${PORT:-9100}
INTERVAL=${INTERVAL:-60}
MIN_REST=${MIN_REST:-5}
LIMITS=${LIMITS:-}
CRON_COMPONENTS=${CRON_COMPONENTS:-github-poller=poller ci-janitor=janitor}
# The latest success of each cron, kept between reads: Argo deletes a
# succeeded run after ten minutes, and a poller that fails every run must
# read as stale, not as having no last success at all.
LAST_OK=${LAST_OK:-/tmp/last-ok.json}
# What the Pull Lane router and status reporting last recorded (#486), kept
# between reads for the same reason: Argo deletes the finished runs that hold
# it, and a quiet night must not read as a component that says nothing.
SVC_STATE=${SVC_STATE:-/tmp/svc-state.json}
API=${API:-https://kubernetes.default.svc}
SA=${SA:-/var/run/secrets/kubernetes.io/serviceaccount}
WWW=${WWW:-/tmp/www}
STATE=${STATE:-/tmp/idle.json}
# Why the Kubernetes API couldn't be read, from the last failed call of this
# pass (dep-reason.sh); absent when every call worked.
DEP_FILE=${DEP_FILE:-/tmp/dep-reason}
DEP_LIB=${DEP_LIB:-/watch/dep-reason.sh}
# Where the read's steps took their time (lap), for the log of a slow read.
LAPS=${LAPS:-/tmp/laps}
# shellcheck source=watch/dep-reason.sh
. "$DEP_LIB"

# One call to the Kubernetes API: the answer on stdout, or a failure with
# its reason kept in $DEP_FILE for the metric. -f is not used, so the
# status and the message of an HTTP error can be classified.
kube() {
  _kt=$(mktemp) || return 1
  _kc=$(curl -sS --max-time 30 --cacert "$SA/ca.crt" \
    -H "Authorization: Bearer $(cat "$SA/token")" -o "$_kt" -w '%{http_code}' "$@")
  _kr=$(dep_reason "$?" "$_kc" "$(head -c 2000 "$_kt")")
  if [ "$_kr" = ok ]; then
    [ -s "$DEP_FILE" ] || echo ok >"$DEP_FILE"
    cat "$_kt"; rm -f "$_kt"
  else
    echo "$_kr" >"$DEP_FILE"
    echo "kube: $_kr (HTTP $_kc): $(head -c 300 "$_kt")" >&2
    rm -f "$_kt"
    return 1
  fi
}

# Finished runs and failed pods are kept up to 24 h, so their lists grow with
# the day's traffic. They are read PAGE objects at a time, and each page is cut
# down to what the metrics use before the next is read, so memory follows the
# page, not the day (#868).
PAGE=${PAGE:-20}
# The cut of each finished CI run already read whole (#1045), by uid.
DONE_STATE=${DONE_STATE:-/tmp/done.json}
# Asks for metadata only, for a list where nothing but labels and times is
# read (#868). A server that can't answer so sends whole objects instead.
META='Accept: application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1,application/json'

# kube_pages [-H HEADER] URL FILTER [JQ OPTION...]: a list read PAGE objects
# at a time (URL already has a query; HEADER is sent with each request), with
# FILTER run by jq, given the options, on each page as it comes. Prints
# FILTER's output, one line per page; fails if any page does.
kube_pages() {
  _ph='Accept: application/json'
  if [ "$1" = -H ]; then _ph=$2; shift 2; fi
  _pu=$1 _pf=$2
  shift 2
  _pp=$(mktemp) || return 1
  _pn=
  while :; do
    if ! kube -H "$_ph" "$_pu&limit=$PAGE${_pn:+&continue=$_pn}" >"$_pp" \
      || ! jq -c "$@" "$_pf" "$_pp" \
      || ! _pn=$(jq -r '.metadata.continue // "" | @uri' "$_pp"); then
      rm -f "$_pp"
      return 1
    fi
    [ -n "$_pn" ] || break
  done
  rm -f "$_pp"
}

# jq, on one Workflow: the Pull Lane router's decisions in it, one per
# finished attempt of its route step in a vm run from the last 2 hours
# (needs $now): claimed, the fallback's reason code, or router-failed.
DECISIONS='
  def param($n): [(.spec.arguments.parameters // [])[] | select(.name == $n) | .value] | first // "";
  def in_($n): [(.inputs.parameters // [])[] | select(.name == $n) | .value] | first // "";
  def decisions: select((.metadata.labels // {}) | has("argo-ci/parent"))
    | .metadata.name as $run | param("repo") as $repo
    | (.status.nodes // {})[]
    | select(.type == "Pod" and (.displayName | test("^route(\\([0-9]+\\))?$"))
        and ((.phase // "") | IN("Succeeded", "Failed", "Error")) and .finishedAt)
    | {run: $run, repo: $repo, check: in_("name"), lane: in_("lane"), at: (.finishedAt | fromdate),
       result: (if .phase == "Succeeded" then
           ([(.outputs.parameters // [])[] | select(.name == "fallback") | .value] | first // "router-died")
           | if . == "" then "claimed" else . end
         else "router-failed" end)}
    | select(.at > $now - 7200);'

# jq, on one Workflow: svc gives one record per finished pod of the router
# (its route step) and of status reporting (the Run exit handler finish step):
# when it ended if it recorded `deps` (else 0), those deps, and when it ended
# if it succeeded (else 0). svc_merge keeps, per component, the newest deps and
# the newest success; it gives the same answer run on each page and then on
# all the pages' answers, so a page can be dropped once merged.
SERVICE='
  def deps_of: [(.outputs.parameters // [])[] | select(.name == "deps") | .value | (try fromjson catch null) | objects] | first;
  def is_route: .displayName | test("^route(\\([0-9]+\\))?$");
  def is_finish: (.displayName | test("^finish(\\([0-9]+\\))?$"))
    and ((.inputs.parameters // []) | any(.name == "action" and .value == "finish"));
  def svc: (.status.nodes // {})[] | select(.type == "Pod" and .finishedAt)
    | (if is_route then "router" elif is_finish then "status-reporting" else empty end) as $c
    | (.finishedAt | fromdate) as $t | deps_of as $d
    | {c: $c, at: (if $d != null then $t else 0 end), deps: ($d // {}),
       okat: (if .phase == "Succeeded" then $t else 0 end)};
  def svc_merge: group_by(.c)
    | map({c: .[0].c, at: (map(.at) | max), deps: (max_by(.at) | .deps), okat: (map(.okat) | max)});'

# lap STEP: notes how many seconds the read spent since the last lap (or its
# start), for the log line of a slow read (#1045).
lap() {
  _lt2=$(date +%s)
  _laps="$_laps $1=$((_lt2 - _lt))s"
  _lt=$_lt2
}

# rest SECONDS: how long to sleep after a read that took SECONDS, so that a
# read starts every INTERVAL seconds, or MIN_REST seconds after one that took
# longer. Sleeping a whole INTERVAL after a slow read made a cycle 2.5 min at
# busy times and the observer read Degraded for no fault (#1045).
rest() {
  _rs=$((INTERVAL - $1))
  [ "$_rs" -ge "$MIN_REST" ] || _rs=$MIN_REST
  echo "$_rs"
}

# Where a failed cron run's first error line is kept, by run name, so its
# pod's log is read once, not every minute (#1063).
FAIL_LINES=${FAIL_LINES:-/tmp/fail-lines.json}

# error_line: of a log on stdin, the first line that reads as an error
# (error, failed, fatal, refused, denied, timeout, exit code, can't,
# cannot, unable), leaving out INFO and DEBUG lines; else the last line.
# Printable, no quotes or backslashes, at most 200 characters.
error_line() {
  tr -d '\r' | awk '
    { l = $0; if (l ~ /^[ \t]*$/) next; last = l }
    !found && tolower(l) ~ /(error|fail|fatal|refused|denied|timed out|timeout|exit code|exit status|can.t |cannot|unable)/ && l !~ /(^|[ \t[])(INFO|DEBUG)([] \t:]|$)/ { first = l; found = 1 }
    END { print (found ? first : last) }' \
    | tr -d '"\\' | LC_ALL=C sed 's/[^[:print:]]/ /g' | cut -c1-200 | head -n 1
}

# pod_error_line RUN NODE: the first error line of the log of the pod that ran
# Argo node NODE of workflow RUN; empty when the pod or its log is gone (a pod
# that never started has none). Its failures never mark the Kubernetes API
# down: a deleted pod is not an outage.
pod_error_line() {
  _pq="$API/api/v1/namespaces/$NAMESPACE/pods?labelSelector=workflows.argoproj.io/workflow%3D$1"
  _pod=$(curl -fsS --max-time 15 --cacert "$SA/ca.crt" -H "Authorization: Bearer $(cat "$SA/token")" \
      -H "$META" "$_pq" 2>/dev/null \
    | jq -r --arg n "$2" '[(.items // [])[] | select((.metadata.annotations // {})["workflows.argoproj.io/node-name"] == $n)
        | .metadata.name] | first // empty' 2>/dev/null) || return 0
  [ -n "$_pod" ] || return 0
  curl -fsS --max-time 15 --cacert "$SA/ca.crt" -H "Authorization: Bearer $(cat "$SA/token")" \
    "$API/api/v1/namespaces/$NAMESPACE/pods/$_pod/log?container=main&tailLines=400&limitBytes=262144" 2>/dev/null \
    | error_line
}

# fail_streaks CRONRUNS LASTOK: per cron, the runs that did not succeed since
# its last success, counting only the last hour (so a ci-watch that lost
# LASTOK in a restart can't count yesterday's failures), as
# {cron: {n, run, step, error}}: the newest such run, its failed step, and the
# first error line of that step's log, else the step's or the run's message
# (Argo's "Unschedulable: ..." for a pod that never got a node).
fail_streaks() {
  _fs=$(printf '%s' "$1" | jq -c --argjson now "$now" --argjson lastok "$2" '
      map(.cron as $c | ([($lastok[$c] // 0), ($now - 3600)] | max) as $since
        | [.fails[]? | select(.at > $since)] as $f
        | {key: $c, value: {n: ($f | length), run: ($f[0].name // ""), node: ($f[0].fail.pod.node // ""),
            step: ($f[0].fail.pod.step // (if $f[0] then "run" else "" end)),
            msg: (($f[0].fail.pod.msg // "") | if . == "" then ($f[0].fail.wmsg // "") else . end)}})
      | from_entries') || return 1
  [ -s "$FAIL_LINES" ] || echo '{}' >"$FAIL_LINES"
  _cache=$(cat "$FAIL_LINES")
  for _r in $(printf '%s' "$_fs" | jq -r '.[] | select(.n > 0 and .node != "") | .run'); do
    printf '%s' "$_cache" | jq -e --arg r "$_r" 'has($r)' >/dev/null && continue
    _node=$(printf '%s' "$_fs" | jq -r --arg r "$_r" '[.[] | select(.run == $r)][0].node')
    _line=$(pod_error_line "$_r" "$_node")
    _cache=$(printf '%s' "$_cache" | jq -c --arg r "$_r" --arg l "$_line" '.[$r] = $l')
  done
  # Keep only the runs still named, so the file stays small.
  _cache=$(printf '%s' "$_cache" | jq -c --argjson fs "$_fs" 'with_entries(select(.key as $k | $fs | any(.run == $k)))')
  printf '%s' "$_cache" >"$FAIL_LINES"
  printf '%s' "$_fs" | jq -c --argjson cache "$_cache" '
    map_values(. + {error: ((($cache[.run] // "") | if . == "" then null else . end)
        // (.msg | gsub("[\"\\\\]"; "") | gsub("[\n\r\t]"; " ") | .[0:200]))} | del(.node, .msg))'
}

# jq, on one Workflow: vm_holder is null unless it holds ci-limits/vm; then
# its name, when the holding step last made progress (the newest start or end
# of a step under it, epoch seconds) and the node ids of its live pods. Argo
# names a holder ns/run/node for a step (ns/run for a whole run, which counts
# every step). The same reading as ci-janitor's rule 1c (janitor.sh, vm).
VM_HOLDER='
  def vm_holder: .metadata.name as $name | (.status.nodes // {}) as $n
    | [(.status.synchronization.semaphore.holding // [])[] | select((.semaphore // "") | test("/ci-limits/vm$"))
        | (.holders // [])[] | split("/") | .[2:] | join("/")] as $h
    | (def sub($id): $id, (($n[$id].children // [])[] as $c | sub($c));
       [$h[] | if . == "" then ($n | keys[])
         elif $n[.] then sub(.)
         else (. as $k | [$n | to_entries[] | select(.value.name == $k) | .key] | first // empty | sub(.)) end]
       | unique) as $ids
    | if ($ids | length) == 0 then null else
        {name: $name, last: ([$ids[] | $n[.] | (.startedAt, .finishedAt) | values] | map(fromdate) | max),
         pods: [$ids[] | select(($n[.].type // "") == "Pod" and (($n[.].phase // "") | IN("Pending", "Running")))]}
        | if .last == null then null else . end end;'

# jq, on the unfinished Workflows (needs $now, $ci and $pods: live pods per
# run): one record per lock a CI run waits for, for argo_ci_lock_wait_seconds.
# A run waits for a ci-limits key (its message, or a step's, says "Waiting
# for <ns>/ConfigMap/ci-limits/<key> lock": a whole run from when it was
# made, a step from when it began waiting) or for the pod quota (lock
# "quota": a step whose pod the ResourceQuota refused, "exceeded quota", from
# when the step began). A run's own mutexes are left out, and the alert reads
# only route, repo-ci and quota: a repo waiting behind its own route.<share>
# or sandbox.<share> (ci-limits route-shares, sandbox-shares) needs nobody.
# Each record has
# the lock, the longest wait, the run that waited it, and the holder: the run
# holding the most of that key (status.synchronization), or, for the quota,
# the run with the most live pods; ties go to the first name.
LOCK_WAITS='
  def key_of: capture("Waiting for (?<l>[^ ]+) lock").l
    | if test("/ConfigMap/[^/]+/[^/]+$") then split("/") | last else empty end;
  [(.items // [])[] | select(.spec.workflowTemplateRef.name | IN($ci[]))] as $runs
  | ([$runs[] | .metadata.name as $r
      | (.status.synchronization.semaphore.holding // [])[]
      | select((.semaphore // "") | test("/ConfigMap/[^/]+/[^/]+$"))
      | {lock: (.semaphore | split("/") | last), run: $r, n: ((.holders // []) | length)}
      | select(.n > 0)]
     + [$pods | to_entries[] | {lock: "quota", run: .key, n: .value}]) as $held
  | [$runs[] | .metadata.name as $r | .metadata.creationTimestamp as $made
      | ((.status.message // empty | select(test("Waiting for .* lock")) | {lock: key_of, at: $made}),
         ((.status.nodes // {})[] | select((.phase // "") | IN("Pending", "Running"))
           | (.message // "") as $m | (.startedAt // $made) as $at
           | if $m | test("Waiting for .* lock") then {lock: ($m | key_of), at: $at}
             elif $m | test("exceeded quota"; "i") then {lock: "quota", at: $at}
             else empty end))
      | {lock, run: $r, wait: ($now - (.at | fromdate))}]
  | group_by(.lock)
  | map(max_by(.wait) as $w
      | ([$held[] | select(.lock == $w.lock)] | sort_by(-.n, .run) | first // {run: ""}) as $h
      | {lock: $w.lock, wait: $w.wait, run: $w.run, holder: $h.run})'

# One scrape, printed in Prometheus' text format. Fails (non-zero) if any
# read fails, so a half-read never replaces a good one.
scrape() {
  now=$(date +%s)
  _lt=$now _laps=
  wf="$API/apis/argoproj.io/v1alpha1/namespaces/$NAMESPACE/workflows"
  # A CI run is a run of one of RUN_TEMPLATES, whoever started it: a run
  # started by hand has no argo-ci/head label, but is in the Backlog all
  # the same (#200).
  ci=$(printf '%s' "$RUN_TEMPLATES" | jq -Rc 'split(" ") | map(select(. != ""))')

  # Unfinished CI runs: name, phase label (none yet means Pending), age,
  # and whether it is a vm run (argo-ci/parent, repo-ci-vm.yaml), which
  # waits for a VM rather than a run slot. A Running run waiting between
  # steps is made Pending below.
  open=$(kube "$wf?labelSelector=workflows.argoproj.io/completed%21%3Dtrue") || return 1
  lap open
  runs=$(printf '%s' "$open" \
    | jq -c --argjson now "$now" --argjson ci "$ci" '[(.items // [])[]
        | select(.spec.workflowTemplateRef.name | IN($ci[])) | .metadata | {name,
        phase: ((.labels // {})["workflows.argoproj.io/phase"] // "Pending"),
        age: ($now - (.creationTimestamp | fromdate)),
        vm: ((.labels // {}) | has("argo-ci/parent"))}]') || return 1

  # Running runs: how long each has held its lock, or, for one that holds
  # none and has a step waiting for one (a vm run between checks: it takes
  # the VM per check, repo-ci-vm.yaml), since when it has waited. Argo names
  # each holder ns/run for a whole run, which holds from status.startedAt,
  # or ns/run/node for a step, which holds from its first child's start
  # (the step itself starts when it begins waiting). They are among the
  # unfinished runs already read. A repo's share of the Sandbox Lane
  # (sandbox.<share>) is not counted as held: a check takes it first and then
  # waits for its place, so a run with only that is waiting.
  started=$(printf '%s' "$open" \
    | jq -c --argjson now "$now" --argjson ci "$ci" '[(.items // [])[]
        | select(.spec.workflowTemplateRef.name | IN($ci[]))
        | select(((.metadata.labels // {})["workflows.argoproj.io/phase"] // "") == "Running")
        | . as $r | (.status.nodes // {}) as $n
        | [(.status.synchronization.semaphore.holding // [])[]
            | select((.semaphore // "") | test("/ci-limits/sandbox[.]") | not) | (.holders // [])[]
            | split("/") | .[2]] as $h
        | {name: .metadata.name, holds: (($h | length) > 0),
           wait: (if ($h | length) > 0 then null else
             [$n[] | select(((.phase // "") | IN("Pending", "Running"))
                 and ((.message // "") | test("Waiting for .*lock"))) | .startedAt // empty]
             | map(fromdate) | min end),
           held: ((if ($h | length) == 0 then [$r.status.startedAt] else [$h[]
               | if . == null then $r.status.startedAt else ($n[.] // {}) as $x
                 | [($x.children // [])[] | $n[.].startedAt // empty] | min // $x.startedAt end] end)
             | map(select(.) | fromdate) | min | if . then $now - . else 0 end)}]') || return 1
  # A run waiting between steps counts as waiting (Pending), from when its
  # step began waiting, and not as holding or idle.
  runs=$(jq -cn --argjson now "$now" --argjson runs "$runs" --argjson s "$started" \
    '($s | map(select(.wait) | {key: .name, value: .wait}) | from_entries) as $w
     | $runs | map(if $w[.name] then .phase = "Pending" | .age = ($now - $w[.name]) else . end)') || return 1
  started=$(printf '%s' "$started" | jq -c 'map(select(.wait | not))') || return 1
  lap running

  # Runs with a pod not yet finished. A Running run with none holds its
  # slot while doing nothing (waiting for another lock, or stuck). Only the
  # pods' labels are read, so metadata alone.
  podq="$API/api/v1/namespaces/$NAMESPACE/pods?labelSelector=workflows.argoproj.io/workflow"
  livepods=$(kube -H "$META" "$podq&fieldSelector=status.phase%21%3DSucceeded,status.phase%21%3DFailed") || return 1
  active=$(printf '%s' "$livepods" \
    | jq -c '[(.items // [])[].metadata.labels["workflows.argoproj.io/workflow"]] | unique') || return 1
  [ -n "$active" ] || return 1
  # How many of those pods each run has: the pod quota's holders.
  podcount=$(printf '%s' "$livepods" \
    | jq -c '[(.items // [])[].metadata.labels["workflows.argoproj.io/workflow"] | select(.)]
        | group_by(.) | map({key: .[0], value: length}) | from_entries') || return 1
  [ -n "$podcount" ] || return 1
  # How long a CI run has waited for each lock and for the pod quota, and who
  # holds it (LOCK_WAITS). ArgoCILockWaitLong fires past 30 minutes.
  lockwaits=$(printf '%s' "$open" | jq -c --argjson now "$now" --argjson ci "$ci" --argjson pods "$podcount" "$LOCK_WAITS") || return 1
  # The Pending pods (no node yet): each one's run and when it was made.
  pending=$(kube -H "$META" "$podq&fieldSelector=status.phase%3DPending" \
    | jq -c '[(.items // [])[].metadata | {w: .labels["workflows.argoproj.io/workflow"], at: .creationTimestamp}]') || return 1
  [ -n "$pending" ] || return 1
  # How long the pod of a run that holds a lock has waited for a node (Pending
  # since it was made): a lock held with the check not yet started. A run
  # with no holder (a vm run's first or exit step) holds nothing.
  unplaced=$(jq -cn --argjson now "$now" --argjson started "$started" --argjson pending "$pending" \
    '[$pending[] | select(.w as $w | $started | any(.name == $w and .holds))
      | $now - (.at | fromdate)] | max // 0') || return 1

  # How long each run holding the VM (ci-limits/vm) has made no progress, as
  # ci-janitor's rule 1c judges it: the newest start or end of a step under
  # the holder, or the newest log line of its running pods. ci-limits/vm is
  # one slot, so a hung holder stalls every vm check (29 Nov 2026). A log
  # that can't be read counts as progress (0), never as a failed read.
  vmquiet=0
  holders=$(printf '%s' "$open" | jq -c --argjson ci "$ci" "$VM_HOLDER"'[(.items // [])[]
        | select(.spec.workflowTemplateRef.name | IN($ci[])) | vm_holder | select(. != null)]') || return 1
  for h in $(printf '%s' "$holders" | jq -c '.[]'); do
    hname=$(printf '%s' "$h" | jq -r .name)
    heard=$(printf '%s' "$h" | jq -r .last)
    # Read on its own first: in a pipe a failed read would look like no pods.
    hlist=$(kube "$podq%3D$hname&fieldSelector=status.phase%3DRunning") || return 1
    hpods=$(printf '%s' "$hlist" \
      | jq -r --argjson ids "$(printf '%s' "$h" | jq -c .pods)" --arg run "$hname" '.items[] | select(.metadata.deletionTimestamp == null
          and (.metadata.labels // {})["workflows.argoproj.io/workflow"] == $run
          and (((.metadata.annotations // {})["workflows.argoproj.io/node-id"] // "") as $i | $ids | index($i)))
        | .metadata.name') || return 1
    for p in $hpods; do
      line=$(curl -sS -f --max-time 10 --cacert "$SA/ca.crt" -H "Authorization: Bearer $(cat "$SA/token")" \
        "$API/api/v1/namespaces/$NAMESPACE/pods/$p/log?container=main&timestamps=true&tailLines=1&limitBytes=256") \
        || { heard=$now; break; }
      t=$(printf '%s' "$line" | head -n 1 | cut -c1-19 | sed 's/$/Z/' | jq -Rr 'try fromdate catch empty')
      [ -n "$t" ] && [ "$t" -gt "$heard" ] && heard=$t
    done
    [ $((now - heard)) -gt "$vmquiet" ] && vmquiet=$((now - heard))
  done

  # Remember since when each idle run has been idle (first scrape that saw
  # it idle); forget runs that are busy again or gone.
  [ -s "$STATE" ] || echo '{}' >"$STATE"
  idle=$(jq -c --argjson now "$now" --argjson started "$started" --argjson active "$active" \
    '. as $prev | [ $started[] | select(.name as $n | $active | any(. == $n) | not) | .name ]
     | map({key: ., value: ($prev[.] // $now)}) | from_entries' "$STATE") || return 1
  printf '%s' "$idle" >"$STATE"
  lap pods

  crons=$(kube "$API/apis/argoproj.io/v1alpha1/namespaces/$NAMESPACE/cronworkflows" \
    | jq -c '[(.items // [])[] | {name: .metadata.name,
        succeeded: (.status.succeeded // 0), failed: (.status.failed // 0),
        last: (if .status.lastScheduledTime then (.status.lastScheduledTime | fromdate) else 0 end),
        suspended: (if .spec.suspend then 1 else 0 end)}]') || return 1

  # Pods killed for memory in the last hour, by the CronWorkflow whose run
  # made them ("" for CI runs, where it is usually the check's own code).
  # Failed pods stay as long as their run (24 h), so a page at a time, each
  # cut to the runs of its killed pods.
  ooms=$(kube_pages "$podq&fieldSelector=status.phase%3DFailed" '[(.items // [])[]
        | select(any((.status.containerStatuses // [])[];
            .state.terminated.reason == "OOMKilled"
            and ($now - ((.state.terminated.finishedAt // "1970-01-01T00:00:00Z") | fromdate)) < 3600))
        | .metadata.labels["workflows.argoproj.io/workflow"]]' --argjson now "$now") || return 1
  ooms=$(printf '%s\n' "$ooms" | jq -sc --argjson crons "$crons" 'add // []
        | map(. as $w | [$crons[].name | select(. as $c | $w | startswith($c + "-"))] | first // "")
        | group_by(.) | map({cron: .[0], n: length})') || return 1
  lap failed-pods

  # The latest finished run of each short-lived component's CronWorkflow
  # (CRON_COMPONENTS): its phase, when it ended, and what each dependency
  # answered, which the run recorded as its `deps` output (dep-reason.sh).
  # A cron with no finished run gives nothing, so the absent alert says so.
  # A page at a time, each cut to one line per run.
  cronsel=$(printf '%s' "$CRON_COMPONENTS" | jq -Rr '[splits(" +") | select(. != "") | split("=")[0]] | join(",")')
  cronruns='[]'
  if [ -n "$cronsel" ]; then
    cronruns=$(kube_pages "$wf?labelSelector=workflows.argoproj.io/completed%3Dtrue,workflows.argoproj.io/cron-workflow%20in%20%28$cronsel%29" '
        [(.items // [])[] | select((.status.finishedAt // "") != "")
          | {cron: (.metadata.labels["workflows.argoproj.io/cron-workflow"] // ""), phase: (.status.phase // ""),
             at: (.status.finishedAt | fromdate), name: .metadata.name,
             # A run that did not succeed: the first of its pods that failed
             # (its step, Argo node name and message), and the run'"'"'s own
             # message, for argo_ci_cron_last_failure_info (#1063).
             fail: (if (.status.phase // "") == "Succeeded" then null else
               {wmsg: (.status.message // ""),
                pod: ([(.status.nodes // {})[] | select(.type == "Pod" and ((.phase // "") | IN("Failed", "Error")))]
                  | sort_by(.startedAt // "") | first
                  | if . == null then null else {step: (.displayName // "" | sub("\\([0-9]+\\)$"; "")), node: (.name // ""), msg: (.message // "")} end)}
               end),
             deps: ([(.status.nodes // {})[] | select(.finishedAt) | . as $n
                 | [(.outputs.parameters // [])[] | select(.name == "deps") | .value | (try fromjson catch {}) | objects]
                 | select(length > 0) | {at: ($n.finishedAt | fromdate), deps: .[0]}]
               | sort_by(.at) | last // {deps: {}} | .deps)}
          | .component = ($map[.cron] // "") | select(.component != "")]' \
      --argjson map "$(printf '%s' "$CRON_COMPONENTS" | jq -Rc '[splits(" +") | select(. != "") | split("=") | {key: .[0], value: .[1]}] | from_entries')") || return 1
    cronruns=$(printf '%s\n' "$cronruns" | jq -sc 'add // []
        | group_by(.cron) | map(max_by(.at) + {okat: ([.[] | select(.phase == "Succeeded") | .at] | max // 0),
            fails: ([.[] | select(.phase != "Succeeded") | {name, at, fail}] | sort_by(-.at))})') || return 1
  fi
  # What each control loop's latest finished run saw left of an
  # installation's hourly GitHub calls (its `calls-left` output, #54). One
  # over an hour old says nothing: the hour has started again. A read that
  # fails leaves the series out for this cycle.
  callsleft=$(kube_pages "$wf?labelSelector=workflows.argoproj.io/completed%3Dtrue,workflows.argoproj.io/cron-workflow%20in%20%28github-poller,ci-rerun,ci-verbs%29" '
      [(.items // [])[] | select((.status.finishedAt // "") != "")
        | (.status.finishedAt | fromdate) as $at | select($now - $at < 3600)
        | {loop: (.metadata.labels["workflows.argoproj.io/cron-workflow"] // ""), at: $at,
           left: ([(.status.nodes // {})[] | (.outputs.parameters // [])[] | select(.name == "calls-left")
             | .value | (try fromjson catch {}) | objects | to_entries[]] | group_by(.key) | map({key: .[0].key, value: (map(.value) | min)}) | from_entries)}
        | select(.left != {})]' --argjson now "$now" \
    | jq -sc 'add // [] | group_by(.loop) | map(max_by(.at))') || callsleft='[]'
  [ -n "$callsleft" ] || callsleft='[]'
  # Remember each cron's last succeeded run (the newest ever seen).
  [ -s "$LAST_OK" ] || echo '{}' >"$LAST_OK"
  lastok=$(jq -c --argjson runs "$cronruns" '. as $prev
      | reduce ($runs[] | select(.okat > 0)) as $r ($prev;
          .[$r.cron] = ([.[$r.cron] // 0, $r.okat] | max))' "$LAST_OK") || return 1
  printf '%s' "$lastok" >"$LAST_OK"
  streaks=$(fail_streaks "$cronruns" "$lastok") || return 1
  lap crons

  limits='{}'
  if [ -n "$LIMITS" ]; then
    limits=$(kube "$API/api/v1/namespaces/$NAMESPACE/configmaps/$LIMITS" | jq -c '.data // {}') || return 1
  fi

  # One row per unfinished CI run and Pull Lane Job, for the board's
  # "Running now" and "Waiting now" tables: its repo and ref, lane, state
  # (waiting, running, or idle: Running with no pod) and what it waits on:
  # the lock it waits for (the ci-limits key, or "mutex" for a run's own),
  # "node" (or the janitor's note on why) for a pod with no node yet,
  # "start" for a run the controller has not started, "host claim" for a
  # Job no host has claimed. The value is how long it has been so: since
  # its step began waiting, its pod was made, or it started. A Job's repo
  # and ref are its parent run's.
  # The runs go in on stdin: an argument holds at most 128 KiB.
  rows=$(printf '%s' "$open" | jq -c --argjson now "$now" --argjson ci "$ci" --argjson active "$active" \
    --argjson pending "$pending" \
    --argjson vmlanes "$(printf '%s' "$limits" | jq -c '(.["vm-run-on"] // "") | [splits("[ ,]+")] | map(select(. != ""))')" '
    def param($n): [(.spec.arguments.parameters // [])[] | select(.name == $n) | .value] | first // "";
    def lock: capture("Waiting for (?<l>[^ ]+) lock").l
      | if test("/ConfigMap/") then split("/") | last elif test("/Mutex/") then "mutex" else . end;
    ([(.items // [])[] | select(.spec.workflowTemplateRef.name | IN($ci[]))
      | {key: .metadata.name, value: {repo: param("repo"), ref: param("ref")}}] | from_entries) as $parent
    | ([$pending[] | {key: .w, value: .at}]
       | group_by(.key) | map(min_by(.value)) | from_entries) as $unplaced
    | [(.items // [])[] | (.spec.workflowTemplateRef.name // "") as $t
      | select($t | IN($ci[]) or . == "pull-job")
      | .metadata as $m | (.status.nodes // {}) as $n
      | ($m.labels // {}) as $l | $m.creationTimestamp as $made
      | {run: $m.name, job: ($t == "pull-job"), check: "", kind: (if $l | has("argo-ci/parent") then "vm-run" else "run" end)}
      + if $t == "pull-job" then
          ([$n[] | select(.displayName == "claim")] | first // {}) as $claim
          | ($parent[[($m.ownerReferences // [])[].name] | first // ""] // {repo: "", ref: ""})
          + {lane: ($l["ci-pull-agent/lane"] // "")}
          +
          # The Check the Job runs, from its annotation (the router puts the
          # file name of the Check in env.CHECK_FILE); kind says what sort of host
          # job it is: a vm Check (lane in ci-limits vm-run-on) or a sandbox one.
          {check: ((($m.annotations // {})["ci-pull-agent/job"] // "{}") | (try fromjson catch {}) | .env.CHECK_FILE // "" | sub("\\.[a-z]+$"; "")),
           kind: (if ($l["ci-pull-agent/lane"] // "") as $x | $vmlanes | index($x) then "vm" else "sandbox" end)}
          + if ($claim.phase // "Running") == "Succeeded"
            then {state: "running", waiting_on: "", since: ($claim.finishedAt // $made)}
            else {state: "waiting", waiting_on: "host claim", since: $made} end
        else
          ([(.status.message // empty | {m: ., at: $made}),
            ($n[] | select((.phase // "") | IN("Pending", "Running")) | {m: (.message // empty), at: (.startedAt // $made)})]
            | map(select(.m | test("Waiting for .* lock")) | {lock: (.m | lock), at})
            | min_by(.at) // {lock: ""}) as $lock
          | {repo: param("repo"), ref: param("ref"), lane: (if $l | has("argo-ci/parent") then "vm" else "repo-ci" end)}
          + if $lock.lock != "" then {state: "waiting", waiting_on: $lock.lock, since: $lock.at}
            elif $unplaced[$m.name] then
              {state: "waiting", since: $unplaced[$m.name],
               waiting_on: ((($m.annotations // {})["argo-ci/pending-reason"] // "") | .[0:80] | if . == "" then "node" else . end)}
            elif ($l["workflows.argoproj.io/phase"] // "Pending") == "Pending" then {state: "waiting", waiting_on: "start", since: $made}
            elif $m.name | IN($active[]) then {state: "running", waiting_on: "", since: (.status.startedAt // $made)}
            else {state: "idle", waiting_on: "", since: (.status.startedAt // $made)} end
        end
      | .age = ($now - (.since | fromdate)) | del(.since)]') || return 1
  lap rows

  # The last decisions of the Pull Lane router (components/pull-lane), one
  # per attempt of its route step in a vm run, finished or not, from the
  # last 2 hours, newest 20: claimed, the fallback's reason code, or
  # router-failed. The board's "what just happened" feed. Attempts with the
  # same labels are one series, at the newest. 2 hours because a passed vm
  # run is deleted then (repo-ci-vm.yaml ttlStrategy): a longer window would
  # show only the decisions of failed runs past it.
  #
  # The router and status reporting are steps inside CI runs, not
  # CronWorkflows, so their `deps` come from the latest finished pod of the
  # step (#486): the router's route step, in any run that has made one, and
  # status reporting's finish step, the Run's exit handler (ci-report). A
  # failed pod still holds its `deps` output. A step that never ran, or died
  # before it wrote them, adds nothing, so a component that never said
  # anything has no series and the absent alert says so. Status reporting's
  # last success is the end of its latest finish pod that succeeded, which is
  # also when the Status was posted.
  #
  # Both come from the unfinished runs and the finished vm and CI runs, each
  # cut to {d: decisions, s: svc records}.
  cut="$DECISIONS $SERVICE"' {d: [(.items // [])[] | decisions], s: ([(.items // [])[] | svc] | svc_merge)}'
  open_cut=$(printf '%s' "$open" | jq -c --argjson now "$now" "$cut") || return 1

  # A finished run no longer changes, so each one is read whole once and its
  # cut kept in DONE_STATE, by uid (a vm run made again for a rerun has the
  # same name but a new uid, so it is read again), with all its decisions (the 2-hour window
  # is applied below, at each read). Each pass lists the finished runs as
  # metadata only, reads whole just the ones not seen before (one at a time,
  # or a page at a time when there are more than a page of them, as after a
  # restart), and forgets the ones Argo has deleted. Reading every finished
  # run whole on every pass was ~112 MB at busy times and made a read take
  # ~90 s, so the observer read Degraded for no fault (#1045).
  keep="$DECISIONS $SERVICE"' [(.items // [])[] | {key: (.metadata.uid // .metadata.name), value: {d: [decisions], s: ([svc] | svc_merge)}}]'
  [ -s "$DONE_STATE" ] || echo '{}' >"$DONE_STATE"
  got='' names='[]'
  for sel in "workflows.argoproj.io/completed%3Dtrue,argo-ci%2Fparent" \
    "workflows.argoproj.io/completed%3Dtrue,workflows.argoproj.io/workflow-template%20in%20%28$(printf '%s' "$ci" | jq -r 'join(",")')%29"; do
    listed=$(kube_pages -H "$META" "$wf?labelSelector=$sel" '[(.items // [])[].metadata | {k: (.uid // .name), n: .name}]') || return 1
    listed=$(printf '%s\n' "$listed" | jq -sc 'add // [] | unique') || return 1
    # New: not kept, and not listed by the selector before (being read now).
    new=$(jq -c --argjson l "$listed" --argjson seen "$names" '. as $s
        | ($seen | map({key: ., value: true}) | from_entries) as $now_read
        | $l | map(select($s[.k] == null and ($now_read[.k] | not)) | .n) | unique' "$DONE_STATE") || return 1
    if [ "$(printf '%s' "$new" | jq length)" -gt "$PAGE" ]; then
      got="$got
$(kube_pages "$wf?labelSelector=$sel" "$keep" --argjson now 0)" || return 1
    else
      for n in $(printf '%s' "$new" | jq -r '.[] | @uri'); do
        got="$got
$(kube_pages "$wf?labelSelector=$sel&fieldSelector=metadata.name%3D$n" "$keep" --argjson now 0)" || return 1
      done
    fi
    names=$(jq -cn --argjson a "$names" --argjson b "$listed" '$a + [$b[].k] | unique') || return 1
  done
  done_state=$(printf '%s\n' "$got" | jq -sc --slurpfile prev "$DONE_STATE" --argjson names "$names" '
      ($names | map({key: ., value: true}) | from_entries) as $listed
      | ($prev[0] + (add // [] | from_entries)) | with_entries(select($listed[.key]))') || return 1
  printf '%s' "$done_state" >"$DONE_STATE"
  done_cut=$(printf '%s' "$done_state" | jq -c --argjson now "$now" \
    '{d: [.[].d[] | select(.at > $now - 7200)], s: [.[].s[]]}') || return 1
  lap finished-runs
  decisions=$(printf '%s\n%s\n' "$open_cut" "$done_cut" | jq -sc 'map(.d) | add // []
    | group_by([.run, .check, .lane, .result]) | map(max_by(.at)) | sort_by(-.at) | .[0:20]') || return 1
  [ -s "$SVC_STATE" ] || echo '{}' >"$SVC_STATE"
  svcstate=$(printf '%s\n%s\n' "$open_cut" "$done_cut" | jq -sc --slurpfile prev "$SVC_STATE" "$SERVICE"'
    (map(.s) | add // [] | svc_merge | map({key: .c, value: (. | del(.c))}) | from_entries) as $found
    | {router: ($found.router // {at: 0, deps: {}, okat: 0}),
       "status-reporting": ($found["status-reporting"] // {at: 0, deps: {}, okat: 0})} as $new
    | ($prev[0] // {}) as $old
    | reduce ($new | keys[]) as $c ({};
        .[$c] = (($new[$c]) as $n | ($old[$c] // {at: 0, deps: {}, okat: 0}) as $o
          | {at: ([$n.at, $o.at] | max),
             deps: (if $n.at > $o.at then $n.deps else $o.deps end),
             okat: ([$n.okat, $o.okat] | max)}))
    | with_entries(select(.value.at > 0 or .value.okat > 0))') || return 1
  printf '%s' "$svcstate" >"$SVC_STATE"
  lap decisions
  printf '%s' "$_laps" >"$LAPS"

  printf '%s' "$rows" | jq -r --argjson now "$now" --argjson runs "$runs" --argjson started "$started" \
    --argjson idle "$idle" --argjson unplaced "$unplaced" --argjson crons "$crons" --argjson ooms "$ooms" \
    --argjson svc "$svcstate" --argjson cronruns "$cronruns" --argjson callsleft "$callsleft" --argjson lastok "$lastok" --argjson streaks "$streaks" --argjson comps "$(printf '%s' "$CRON_COMPONENTS" | jq -Rc '[splits(" +") | select(. != "") | split("=") | {key: .[0], value: .[1]}] | from_entries')" \
    --argjson limits "$limits" --argjson decisions "$decisions" --argjson vmquiet "$vmquiet" --argjson lockwaits "$lockwaits" '
    def m(name; help): "# HELP \(name) \(help)\n# TYPE \(name) gauge";
    def c(name; help): "# HELP \(name) \(help)\n# TYPE \(name) counter";
    def esc: tostring | gsub("\\\\"; "\\\\") | gsub("\""; "\\\"") | gsub("\n"; "\\n");
    def maxof(f): ([.[] | f] | max // 0);
    . as $rows |
    m("argo_ci_runs"; "Unfinished CI runs by phase (Pending: waiting for a lock), vm runs included."),
    ( ["Pending", "Running"] | .[] as $p
      | "argo_ci_runs{phase=\"\($p)\"} \([$runs[] | select(.phase == $p)] | length)" ),
    m("argo_ci_vm_runs"; "Unfinished vm runs by phase (Pending: waiting for a VM)."),
    ( ["Pending", "Running"] | .[] as $p
      | "argo_ci_vm_runs{phase=\"\($p)\"} \([$runs[] | select(.vm and .phase == $p)] | length)" ),
    m("argo_ci_oldest_pending_seconds"; "Age of the oldest run still waiting for a run slot (not vm runs)."),
    "argo_ci_oldest_pending_seconds \($runs | map(select((.vm | not) and .phase == "Pending")) | maxof(.age))",
    m("argo_ci_oldest_vm_pending_seconds"; "Age of the oldest vm run still waiting for a VM."),
    "argo_ci_oldest_vm_pending_seconds \($runs | map(select(.vm and .phase == "Pending")) | maxof(.age))",
    m("argo_ci_vm_holder_quiet_seconds"; "Longest time a run holding the VM (ci-limits/vm) has made no progress: no step under the holder started or ended, and its running pods wrote no log line."),
    "argo_ci_vm_holder_quiet_seconds \($vmquiet)",
    m("argo_ci_lock_wait_seconds"; "Longest time a CI run has waited for each lock (a ci-limits key) or for the pod quota (lock=\"quota\"), with that run and the holder: the run holding the most of the lock, or with the most live pods for the quota. route, repo-ci and quota always have a series (0 with nobody waiting)."),
    ( ($lockwaits | map({key: .lock, value: .}) | from_entries) as $w
      | (["route", "repo-ci", "quota"] + [$lockwaits[].lock] | unique)[] as $k
      | ($w[$k] // {wait: 0, run: "", holder: ""}) as $x
      | "argo_ci_lock_wait_seconds{lock=\"\($k | esc)\",run=\"\($x.run | esc)\",holder=\"\($x.holder | esc)\"} \($x.wait)" ),
    m("argo_ci_longest_held_seconds"; "Longest time a running run has held its lock."),
    "argo_ci_longest_held_seconds \($started | maxof(.held))",
    m("argo_ci_longest_unplaced_seconds"; "Longest time the pod of a run holding a lock has been Pending (no node yet)."),
    "argo_ci_longest_unplaced_seconds \($unplaced)",
    m("argo_ci_idle_runs"; "Running runs with no pod running or starting."),
    "argo_ci_idle_runs \($idle | length)",
    m("argo_ci_longest_idle_seconds"; "Longest time a running run has had no pod."),
    "argo_ci_longest_idle_seconds \([$idle[] | $now - .] | max // 0)",
    m("argo_ci_limit"; "Lock sizes from the limits ConfigMap (numeric keys only)."),
    ( $limits | to_entries[] | select(.value | test("^[0-9]+$"))
      | "argo_ci_limit{key=\"\(.key | esc)\"} \(.value)" ),
    c("argo_ci_cron_succeeded_total"; "Runs of the CronWorkflow that succeeded (Argo keeps the count)."),
    ( $crons[] | "argo_ci_cron_succeeded_total{cron=\"\(.name | esc)\"} \(.succeeded)" ),
    c("argo_ci_cron_failed_total"; "Runs of the CronWorkflow that failed (Argo keeps the count)."),
    ( $crons[] | "argo_ci_cron_failed_total{cron=\"\(.name | esc)\"} \(.failed)" ),
    m("argo_ci_cron_last_scheduled_timestamp_seconds"; "When the CronWorkflow last started a run."),
    ( $crons[] | "argo_ci_cron_last_scheduled_timestamp_seconds{cron=\"\(.name | esc)\"} \(.last)" ),
    m("argo_ci_cron_suspended"; "1 if the CronWorkflow is suspended."),
    ( $crons[] | "argo_ci_cron_suspended{cron=\"\(.name | esc)\"} \(.suspended)" ),
    m("argo_ci_cron_last_success_timestamp_seconds"; "When the latest succeeded run of the CronWorkflow ended (kept by ci-watch past Argo deleting the run)."),
    ( $lastok | to_entries[] | select($comps[.key]) | "argo_ci_cron_last_success_timestamp_seconds{cron=\"\(.key | esc)\"} \(.value)" ),
    # One argo_ci_dependency_up series per (component, dependency), from the
    # latest finished run of the component. The HELP and TYPE are printed with the
    # ci-watch series by the loop below, so the family is one block.
    ( $cronruns[] | .component as $c | .deps | to_entries[]
      | "argo_ci_dependency_up{component=\"\($c | esc)\",dependency=\"\(.key | esc)\",reason=\"\(.value | esc)\"} \(if .value == "ok" then 1 else 0 end)" ),
    # The router and status reporting, from the step latest finished pod.
    ( $svc | to_entries[] | .key as $c | .value.deps | to_entries[]
      | "argo_ci_dependency_up{component=\"\($c | esc)\",dependency=\"\(.key | esc)\",reason=\"\(.value | esc)\"} \(if .value == "ok" then 1 else 0 end)" ),
    m("argo_ci_github_calls_left_ratio"; "The lowest share of its hourly GitHub calls an installation of the CI App had left, as this control loop last saw it."),
    ( $callsleft[] | .loop as $l | .left | to_entries[]
      | "argo_ci_github_calls_left_ratio{loop=\"\($l | esc)\",installation=\"\(.key | esc)\"} \(.value)" ),
    m("argo_ci_cron_failures_in_a_row"; "Runs of the CronWorkflow that did not succeed since its last success (only the last hour counts; #1063)."),
    ( $comps | keys[] as $k | "argo_ci_cron_failures_in_a_row{cron=\"\($k | esc)\"} \($streaks[$k].n // 0)" ),
    m("argo_ci_cron_last_failure_info"; "1 for the newest run of the CronWorkflow in its current failure streak: the step that failed and the first error line of its log."),
    ( $streaks | to_entries[] | select(.value.n > 0)
      | "argo_ci_cron_last_failure_info{cron=\"\(.key | esc)\",run=\"\(.value.run | esc)\",step=\"\(.value.step | esc)\",error=\"\(.value.error | esc)\"} 1" ),
    m("argo_ci_status_post_last_success_timestamp_seconds"; "When status reporting, the Run exit handler, last posted its Statuses (kept by ci-watch past Argo deleting the run)."),
    ( ($svc["status-reporting"].okat // 0) as $t | select($t > 0) | "argo_ci_status_post_last_success_timestamp_seconds \($t)" ),
    m("argo_ci_oomkilled_pods"; "Pods killed for memory in the last hour, by CronWorkflow (\"\" for CI runs)."),
    ( $ooms[] | "argo_ci_oomkilled_pods{cron=\"\(.cron | esc)\"} \(.n)" ),
    m("argo_ci_run_seconds"; "How long each unfinished CI run and Pull Lane Job has been in its state (waiting, running, idle), with its lane and what it waits on."),
    ( $rows[] | "argo_ci_run_seconds{run=\"\(.run | esc)\",repo=\"\(.repo | esc)\",ref=\"\(.ref | esc)\",lane=\"\(.lane | esc)\",check=\"\(.check | esc)\",kind=\"\(.kind)\",state=\"\(.state)\",waiting_on=\"\(.waiting_on | esc)\"} \(.age)" ),
    # Every lane in ci-limits run-on-lanes or vm-run-on gets a 0, so a lane with nothing
    # in it reads 0 and not "no data".
    ( ([$rows[] | select(.lane != "" and (.lane | IN("repo-ci", "vm") | not)) | .lane]
        + ((($limits["run-on-lanes"] // "") + " " + ($limits["vm-run-on"] // "")) | [splits("[ ,]+")] | map(select(. != "")))) | unique ) as $lanes
    | m("argo_ci_pull_jobs"; "Unfinished Pull Lane Jobs by lane and step (claim: no host has it yet; report: a host runs it)."),
    ( $lanes[] as $lane | ["claim", "report"][] as $step
      | "argo_ci_pull_jobs{lane=\"\($lane | esc)\",step=\"\($step)\"} \([$rows[] | select(.lane == $lane and .job and (if $step == "claim" then .state == "waiting" else .state == "running" end))] | length)" ),
    m("argo_ci_pull_oldest_seconds"; "Age of the oldest unfinished Pull Lane Job by lane and step."),
    ( $lanes[] as $lane | ["claim", "report"][] as $step
      | "argo_ci_pull_oldest_seconds{lane=\"\($lane | esc)\",step=\"\($step)\"} \([$rows[] | select(.lane == $lane and .job and (if $step == "claim" then .state == "waiting" else .state == "running" end)) | .age] | max // 0)" ),
    m("argo_ci_pull_decision_timestamp_seconds"; "When each of the Pull Lane router’s last 20 decisions (2 hours) was made, by run, check, lane and result."),
    ( $decisions[] | "argo_ci_pull_decision_timestamp_seconds{run=\"\(.run | esc)\",repo=\"\(.repo | esc)\",check=\"\(.check | esc)\",lane=\"\(.lane | esc)\",result=\"\(.result | esc)\"} \(.at)" ),
    m("argo_ci_watch_updated_timestamp_seconds"; "When ci-watch last read the cluster."),
    "argo_ci_watch_updated_timestamp_seconds \($now)"'
}

# emit GOOD REASON: the last good scrape with the dependency family in one
# block: ci-watch's own series, then the short-lived components' that the
# scrape printed.
emit() {
  printf '%s\n' "$1" | grep -v '^argo_ci_dependency_up' || true
  dep_metric ci-watch kubernetes-api "$2"
  printf '%s\n' "$1" | grep '^argo_ci_dependency_up' || true
}

mkdir -p "$WWW"
: >"$WWW/metrics.txt"
# Alpine's httpd is in busybox-extras.
busybox-extras httpd -p "$PORT" -h "$WWW" || exit 1
good=
while :; do
  rm -f "$DEP_FILE"
  t0=$(date +%s)
  if out=$(scrape); then
    took=$(($(date +%s) - t0))
    # A slow read says where its time went, in the pod's log.
    [ "$took" -lt $((INTERVAL / 2)) ] || echo "$(date -u +%FT%TZ) slow read: ${took}s:$(cat "$LAPS" 2>/dev/null)" >&2
    good=$(printf '%s\n%s\n%s\n%s' "$out" \
      '# HELP argo_ci_watch_read_seconds How many seconds the last good read of the cluster took.' \
      '# TYPE argo_ci_watch_read_seconds gauge' "argo_ci_watch_read_seconds $took")
    emit "$good" "$(cat "$DEP_FILE" 2>/dev/null || echo ok)" >"$WWW/metrics.next" && mv "$WWW/metrics.next" "$WWW/metrics.txt"
  else
    # The old numbers stay, so argo_ci_watch_updated_timestamp_seconds
    # goes stale and ArgoCIWatchDown fires if this keeps failing. Only the
    # dependency line is new, with the file's age kept: the liveness probe
    # (watch.yaml) reads it as the time of the last good read.
    echo "$(date -u +%FT%TZ) read failed; keeping the last metrics" >&2
    emit "$good" "$(cat "$DEP_FILE" 2>/dev/null || echo other)" >"$WWW/metrics.next" \
      && touch -r "$WWW/metrics.txt" "$WWW/metrics.next" && mv "$WWW/metrics.next" "$WWW/metrics.txt"
  fi
  sleep "$(rest $(($(date +%s) - t0)))"
done
