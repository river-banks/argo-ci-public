set -eu
# The reconciler's image has curl and jq baked in; the CronWorkflow's
# stock Alpine image gets them here.
command -v curl >/dev/null && command -v jq >/dev/null || { timeout 60 apk add --no-cache -q curl jq >/dev/null || timeout 60 apk add --no-cache -q curl jq >/dev/null || { echo "apk add failed or timed out" >&2; exit 1; }; }
sa=/var/run/secrets/kubernetes.io/serviceaccount
api=https://kubernetes.default.svc
# Health signals (#476): every call to the Kubernetes API is noted by
# dep-reason.sh and written out as the sweep ends (the run's `deps` output),
# for ci-watch to publish as argo_ci_dependency_up{component="ci-janitor"}.
# kube is for lists, where only a 2xx is the API server working; kube_obj is
# for one object that may be gone or changed (a 404 or 409 still means the
# API server let us in), and for the writes.
# The CronWorkflow mounts it at /ci-scripts; ci-reconciler, which runs this
# same script, has its own copy at /reconciler (and no /ci-scripts).
if [ -r /ci-scripts/dep-reason.sh ]; then . /ci-scripts/dep-reason.sh; else . /reconciler/dep-reason.sh; fi
trap 'dep_dump >/tmp/deps' EXIT
kube() { DEP_OBJECT=0 dep_curl kubernetes-api --connect-timeout 10 --max-time 60 --cacert "$sa/ca.crt" -H "Authorization: Bearer $(cat "$sa/token")" "$@"; }
kube_obj() { DEP_OBJECT=1 dep_curl kubernetes-api --connect-timeout 10 --max-time 60 --cacert "$sa/ca.crt" -H "Authorization: Bearer $(cat "$sa/token")" "$@"; }
now=$(date +%s)
# Minutes. A pod that failed to start is not retried, and what it ran is
# quarantined for QUARANTINE_FOR; a failed pod is deleted DEAD_POD_AFTER
# after it failed; a pod stuck on its volume is fixed PENDING_FIX_AFTER
# after it was made (rule 2b).
DEAD_POD_AFTER=${DEAD_POD_AFTER:-10}
PENDING_FIX_AFTER=${PENDING_FIX_AFTER:-3}
QUARANTINE_FOR=${QUARANTINE_FOR:-30}
# Minutes a pod may stay Terminating before it is force-deleted (rule 2c).
STUCK_TERMINATING=${STUCK_TERMINATING:-5}
# Rule 2d: the CronWorkflows whose lost runs are cleared (names, space
# separated), minutes before a lost run is marked, and minutes after the
# mark before it is deleted.
STALL_CRONS=${STALL_CRONS-github-poller}
STALL_AFTER=${STALL_AFTER:-3}
STALL_DELETE_AFTER=${STALL_DELETE_AFTER:-2}
# Rule 1c: minutes a run may hold the VM (ci-limits/vm) with its VM step
# making no progress before it is stopped and its VM pods deleted, and
# minutes after that before it is terminated and they are force-deleted.
VM_STALL_AFTER=${VM_STALL_AFTER:-20}
VM_STALL_FORCE=${VM_STALL_FORCE:-10}
# The Engine release a quarantine entry was made under. An Overlay can set
# it; otherwise it is the checksum of these rules, so a new release of them
# ends every entry too.
release=${ENGINE_RELEASE:-$(cksum /janitor/janitor.sh 2>/dev/null | cut -d' ' -f1)}
release=${release:-none}
# do <what> <curl args...>: logs every action; dry-run only logs.
do_() {
  what=$1; shift
  if [ "$DRY_RUN" = true ]; then echo "would $what"; return 0; fi
  kube_obj "$@" >/dev/null && echo "$what" || echo "failed: $what" >&2
}
# run_over <gone|done> <workflows url> <run>: asks the API about the run itself,
# now. The sweep's list of runs is a few seconds old by the time a rule uses it,
# and a run made since is not in it: on 29 Oct that made the reconciler delete
# the workspace volume of every new run ("finished or gone", 10s after it was
# made). "gone": the API says 404. "done": gone, or labelled completed. Any
# other answer, or no answer, is "not over".
run_over() {
  out=$(curl -sS --connect-timeout 10 --max-time 60 --cacert "$sa/ca.crt" -H "Authorization: Bearer $(cat "$sa/token")" \
    -H 'Accept: application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1' -w '\n%{http_code}' "$2/$3") || return 1
  code=$(printf '%s' "$out" | tail -n 1)
  [ "$code" = 404 ] && return 0
  [ "$1" = done ] && [ "$code" = 200 ] \
    && printf '%s' "$out" | sed '$d' | jq -e '.metadata.labels["workflows.argoproj.io/completed"] == "true"' >/dev/null
}
patch() { do_ "$1" -X PATCH -H "Content-Type: application/merge-patch+json" -d "$2" "$3"; }
# terminate_body PREEMPTED: the patch that turns a Stop into a Terminate.
# Terminate runs no exit handler, so a run stopped for an Urgent run
# (argo-ci/preempted, "true") would leave its commit's argo-ci/all and the
# checks it had not reached pending for good (#1114: 12b637a, a vm run whose
# parent Succeeded, so no other rule ever ended them). This sweep has no
# GitHub access, so it marks the run argo-ci/close-statuses: once the run
# has ended, github-poller closes them as error "Stopped before it
# finished (stopped for an Urgent run)", which ci-rerun re-runs as a run
# that made way. Repeating the patch only rewrites the same mark.
terminate_body() {
  if [ "$1" = true ]; then
    printf '{"metadata":{"annotations":{"argo-ci/close-statuses":"%s"}},"spec":{"shutdown":"Terminate"}}' "$now"
  else
    printf '%s' '{"spec":{"shutdown":"Terminate"}}'
  fi
}

# hand_over NAMESPACE RUN: before RUN is deleted, if it is a vm run
# ci-janitor stopped for an Urgent run (argo-ci/preempted, with an
# argo-ci/parent), mark its parent run, which has ended and is kept, with
# what the delete takes away: argo-ci/preempted and argo-ci/close-statuses
# (so github-poller closes the Statuses the vm run left pending, and
# ci-rerun re-runs the commit as a run that made way), and argo-ci/vm-lost,
# the vm run's uid (the Statuses linked to it are closed too). #1123:
# 8d5255f, a preempted vm run deleted 10 minutes after its Terminate, left
# argo-ci/all pending until the parent's 2 hour ttl. The patch names the
# parent's uid from the vm run's own parent argument, so a newer run of the
# commit is never marked. 1 if the parent could not be read or marked, or
# has not ended yet: the delete waits for the next sweep. 0 otherwise: not
# such a vm run, its parent gone or another run (nothing to mark), or marked. Repeating it
# only rewrites the same marks.
hand_over() {
  [ "$1" = "$(CI_NAMESPACE)" ] || return 0
  _ho_name=$2
  _ho_wf="$api/apis/argoproj.io/v1alpha1/namespaces/$1/workflows"
  _ho_run=$(kube_obj "$_ho_wf/$2") || return 1
  _ho_info=$(printf '%s' "$_ho_run" | jq -r 'select(((.metadata.annotations // {})["argo-ci/preempted"] // "") != ""
      and ((.metadata.labels // {})["argo-ci/parent"] // "") != "")
    | "\(.metadata.labels["argo-ci/parent"]) \(.metadata.uid // "-") \([.spec.arguments.parameters[]? | select(.name == "parent") | .value][0] // ""
        | capture("[?&]uid=(?<u>[^&#]+)").u // "")"') || return 1
  [ -n "$_ho_info" ] || return 0
  set -- $_ho_info
  _ho_parent=$1 _ho_vuid=$2 _ho_puid=${3:-}
  # Not dep_curl, which can't tell a 404 (no parent: nothing to mark)
  # from a failure; the answer is noted for the health signal the same way.
  _ho_rc=0
  _ho_out=$(curl -sS --connect-timeout 10 --max-time 60 --cacert "$sa/ca.crt" -H "Authorization: Bearer $(cat "$sa/token")" \
    -H 'Accept: application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1' -w '\n%{http_code}' "$_ho_wf/$_ho_parent") || _ho_rc=$?
  _ho_code=$(printf '%s' "$_ho_out" | tail -n 1)
  _ho_r=$(dep_reason "$_ho_rc" "${_ho_code:-000}" "$(printf '%s' "$_ho_out" | sed '$d' | head -c 2000)")
  case "$_ho_r:$_ho_code" in not_found_404:* | other:4??) _ho_r=ok ;; esac
  dep_note kubernetes-api "$_ho_r"
  [ "$_ho_rc" = 0 ] || { echo "can't read $_ho_parent, the parent of a preempted vm run; its delete waits" >&2; return 1; }
  case "$_ho_code" in
    404) return 0 ;;
    200) ;;
    *) echo "can't read $_ho_parent, the parent of a preempted vm run; its delete waits" >&2; return 1 ;;
  esac
  printf '%s' "$_ho_out" | sed '$d' | jq -e --arg uid "$_ho_puid" '$uid == "" or .metadata.uid == $uid' >/dev/null || return 0
  # Its own parent, not ended yet: the marks would be lost with the delete
  # (only a finished run is closed and re-run), so the delete waits. The vm
  # run is terminated, so it holds no slot or lock while it waits; a parent
  # that never ends is deleted on its age (rule 1), and then this is 0.
  printf '%s' "$_ho_out" | sed '$d' | jq -e '.metadata.labels["workflows.argoproj.io/completed"] == "true"' >/dev/null \
    || { echo "$_ho_parent, the parent of preempted vm run $_ho_name, has not ended; its delete waits" >&2; return 1; }
  _ho_puid=$(printf '%s' "$_ho_out" | sed '$d' | jq -r '.metadata.uid // ""')
  _ho_what="mark $_ho_parent for github-poller to close the Statuses its preempted vm run left pending"
  if [ "$DRY_RUN" = true ]; then echo "would $_ho_what"; return 0; fi
  kube_obj "$_ho_wf/$_ho_parent" -X PATCH -H "Content-Type: application/merge-patch+json" \
    -d "$(jq -nc --arg uid "$_ho_puid" --arg now "$now" --arg vm "$_ho_vuid" '{metadata: ({annotations: {
        "argo-ci/preempted": $now, "argo-ci/close-statuses": $now, "argo-ci/vm-lost": $vm}}
        + (if $uid != "" then {uid: $uid} else {} end))}')" >/dev/null \
    && echo "$_ho_what" || { echo "failed: $_ho_what; its delete waits" >&2; return 1; }
}

# The Run Record (ADR 0018). A run this sweep deletes has no exit handler to
# say what became of its Checks, so before the delete the Entries it left
# Queued or Running close as Stopped. With record-send off nothing is sent
# and nothing below changes; a lost event never stops the sweep, and is
# counted in ci_record_send_failures_total.
if [ "${RECORD_SEND:-}" = 1 ]; then . /ci-scripts/record.sh; fi
rm -f "${RECORD_FAILURES_FILE:-/tmp/record-failures}"
# close_run NAMESPACE RUN TEXT: the cause is read from the run itself, as the
# github template's finish step reads it: stopped by the poller for a newer
# commit, pre-empted, quarantined, any other pod cause, or else hung.
close_run() {
  [ "${RECORD_SEND:-}" = 1 ] && [ "$DRY_RUN" != true ] && [ "$1" = "$(CI_NAMESPACE)" ] || return 0
  _cr_run=$(kube_obj "$api/apis/argoproj.io/v1alpha1/namespaces/$1/workflows/$2" 2>/dev/null) || return 0
  _cr_info=$(printf '%s' "$_cr_run" | jq -r '[.spec.arguments.parameters[]? | {(.name): .value}] | add // {}
      | select((.ref // "") | startswith("pull/")) | "\(.repo) \(.ref | ltrimstr("pull/")) \(.sha)"' 2>/dev/null) || return 0
  [ -n "$_cr_info" ] || return 0
  _cr_code=$(printf '%s' "$_cr_run" | jq -r '(.metadata.annotations // {}) as $a
      | if (.metadata.labels // {}) | has("argo-ci/stopped") then "newer_commit"
        elif $a | has("argo-ci/preempted") then "preempted"
        elif ($a["argo-ci/cause"] // "") | startswith("quarantined:") then "quarantined"
        elif ($a["argo-ci/cause"] // "") != "" then "pod_fault"
        else "hung" end') || _cr_code=hung
  # A vm run reuses its parent's Attempt, and the Entry keeps the first run
  # name sent: the parent's. Its Checks (checks and sandbox) are the ones it
  # owns; the parent's other Checks are not its to close.
  _cr_parent=$(printf '%s' "$_cr_run" | jq -r '.metadata.labels["argo-ci/parent"] // ""' 2>/dev/null) || _cr_parent=
  _cr_owned=$(printf '%s' "$_cr_run" | jq -c '[.spec.arguments.parameters[]? | select(.name == "checks" or .name == "sandbox")
      | .value | fromjson? | arrays | .[] | .name]' 2>/dev/null) || _cr_owned='[]'
  _cr_name=$2 _cr_text=$3
  set -- $_cr_info
  _cr_body=$(curl -sS -G --connect-timeout 3 --max-time "${RECORD_TIMEOUT:-5}" "${RECORD_URL%/}/v1/entries" \
    --data-urlencode "repo=$1" --data-urlencode "pr=$2" --data-urlencode "head=$3" 2>/dev/null) \
    || { record_failed "can't read the Entries of $1#$2" "$3"; return 0; }
  printf '%s' "$_cr_body" | jq -r --arg run "$_cr_name" --arg parent "$_cr_parent" --argjson owned "${_cr_owned:-[]}" '.entries[]?
      | select((.state == "Queued" or .state == "Running")
          and (.run == $run or ($parent != "" and .run == $parent and (.check as $c | $owned | index($c) != null))))
      | "\(.check) \(.run) \(.attempts[-1].attempt // 1)"' >/tmp/closing.list 2>/dev/null || return 0
  while read -r _cr_check _cr_entry_run _cr_attempt; do
    record_event stopped repo="$1" pr="$2" head="$3" run="$_cr_entry_run" attempt="$_cr_attempt" check="$_cr_check" \
      reason_code="$_cr_code" reason_text="$_cr_text"
  done </tmp/closing.list
}

# The quarantine store: ci-quarantine (quarantine.yaml), one JSON entry per
# (Check, image). Entries past QUARANTINE_FOR, or from another release, are
# dropped here, which is the re-probe: the Check starts again as if new. If
# it can't be read, no Check is quarantined this sweep.
qurl="$api/api/v1/namespaces/$(CI_NAMESPACE)/configmaps/ci-quarantine"
quarantine=$(kube_obj "$qurl" | jq -c --argjson now "$now" --argjson for "$QUARANTINE_FOR" --arg release "$release" '
    (.data // {}) | map_values(try fromjson catch null)
    | with_entries(select(.value != null and .value.release == $release
        and ($now - .value.since) < $for * 60))') || quarantine=
if [ -n "$quarantine" ]; then
  kube_obj "$qurl" | jq -r --argjson q "$quarantine" '(.data // {}) | keys[] | select($q[.] | not)' 2>/dev/null \
    | while read -r key; do
      patch "drop quarantine entry $key: re-probe" "{\"data\":{\"$key\":null}}" "$qurl"
    done
else
  echo "can't read ci-quarantine; skipping the quarantine in this sweep" >&2
  quarantine='{}'
fi

for ns in $NAMESPACES; do
  wf="$api/apis/argoproj.io/v1alpha1/namespaces/$ns/workflows"
  # Start time and shutdown of unfinished runs. Argo sets
  # status.startedAt when a run leaves Pending, i.e. once it holds
  # its slot. A controller restart can put a run back in the queue
  # without clearing it, so a run waiting for a lock counts as not
  # started, and so does one whose step waits for a lock (a vm
  # run takes the VM for each check, repo-ci-vm.yaml) while the
  # run holds no lock, or only its repo's share of the Sandbox Lane
  # (sandbox.<share>, a turn to wait for a place, not a place). One
  # that holds another lock is aged even while
  # another of its steps waits (for the run's own mutex, behind
  # the check that holds the VM), so a hung check is still
  # stopped. Its age is from its newest step's start, not
  # counting steps still waiting, so time spent waiting between
  # steps never counts. If the list fails, only rule 1 is skipped.
  # These are whole runs, status and all, so jq streams the list and
  # keeps only the six fields below (items[i].a.b), a few per step and
  # the locks held, never a whole run: a few hundred bytes per run. vm
  # (rule 1c) is, for a run holding ci-limits/vm, when its holding
  # step last made progress (the newest start or end of a step under
  # it) and its live pods' node ids, else null. The deadline
  # and start give overdue below: how many seconds a run is past its
  # activeDeadlineSeconds (rule 2d).
  unfinished=$(kube "$wf?labelSelector=workflows.argoproj.io/completed!%3Dtrue" \
    | jq -cn --stream 'reduce inputs as $e (null; (. // {}) | $e[0] as $p
        | if ($e | length) != 2 or $p[0] != "items" then .
          elif ($p | length) == 4 and ($p[2:] | IN(["metadata","name"],
            ["spec","shutdown"], ["spec","activeDeadlineSeconds"], ["status","phase"], ["status","startedAt"], ["status","message"]))
          then .[$p[1] | tostring][$p[2:] | join(".")] = $e[1]
          elif ($p | length) == 6 and $p[2:4] == ["status","nodes"]
            and ($p[5] | IN("startedAt", "finishedAt", "message", "phase", "type", "name"))
          then .[$p[1] | tostring].nodes[$p[4]][$p[5]] = $e[1]
          elif ($p | length) == 7 and $p[2:4] == ["status","nodes"] and $p[5] == "children"
          then .[$p[1] | tostring].nodes[$p[4]].children += [$e[1]]
          elif ($p | length) == 8 and $p[2:6] == ["status","synchronization","semaphore","holding"] and $p[7] == "semaphore"
          then .[$p[1] | tostring].hold[$p[6] | tostring].sem = $e[1]
          elif ($p | length) == 9 and $p[2:6] == ["status","synchronization","semaphore","holding"] and $p[7] == "holders"
          then .[$p[1] | tostring].hold[$p[6] | tostring].who += [$e[1]]
          else . end)
      | if . == null then error("empty response") else . end
      | [.[] | {(.["metadata.name"]): {shut: (.["spec.shutdown"] // ""),
          queued: ((.["status.phase"] // "Pending") == "Pending"),
          running: (.["status.phase"] == "Running"),
          deadline: (if .["status.startedAt"] then .["spec.activeDeadlineSeconds"] // null else null end),
          began: (.["status.startedAt"] // null),
          blocked: any((.nodes // {})[]; (.phase // "") == "Pending"
            and ((.message // "") | test("exceeded quota|forbidden|webhook|rate-limit"; "i"))),
          start: (def waits: ((.phase // "") | IN("Pending", "Running"))
                      and ((.message // "") | test("Waiting for .*lock"));
                  def holds: any((.hold // {})[]; ((.who // []) | length) > 0
                      and ((.sem // "") | test("/ci-limits/sandbox[.]") | not));
                  if ((.["status.message"] // "") | test("Waiting for .*lock"))
                    or ((holds | not) and any((.nodes // {})[]; waits))
                    then null
                  else [.["status.startedAt"], ((.nodes // {})[] | select(waits | not) | .startedAt)] | max end),
          vm: ((.nodes // {}) as $n
            | [(.hold // {})[] | select((.sem // "") | test("/ci-limits/vm$")) | (.who // [])[]
                | split("/") | .[2:] | join("/")] as $h
            | (def sub($id): $id, (($n[$id].children // [])[] as $c | sub($c));
               [$h[] | if . == "" then ($n | keys[])
                 elif $n[.] then sub(.)
                 else (. as $k | [$n | to_entries[] | select(.value.name == $k) | .key] | first // empty | sub(.)) end]
               | unique) as $ids
            | if ($ids | length) == 0 then null else
                {last: ([$ids[] | $n[.] | (.startedAt, .finishedAt) | values] | map(fromdate) | max),
                 pods: [$ids[] | select(($n[.].type // "") == "Pod" and (($n[.].phase // "") | IN("Pending", "Running")))]}
                | if .last == null then null else . end end)}}] | add // {}') || unfinished=
  [ -n "$unfinished" ] || { echo "$ns: can't list unfinished runs; skipping rule 1" >&2; unfinished=null; }
  # Names, labels and annotations only; not two days of status.
  runs=$(kube -H 'Accept: application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1' "$wf" \
    | jq -c --argjson now "$now" --argjson u "$unfinished" '[(.items // [])[].metadata
        | {name, shut: ($u[.name].shut // ""), queued: ($u[.name].queued // false),
           age: ($u[.name].start | if . then ($now - fromdate) / 60 | floor else null end),
           done: ((.labels // {})["workflows.argoproj.io/completed"] == "true"),
           ours: ((.annotations // {})["argo-ci/janitor-stopped"] // ""),
           preempted: (((.annotations // {})["argo-ci/preempted"] // "") != ""),
           clear: ((.annotations // {})["argo-ci/clear"] // ""),
           orphan: ((.annotations // {})["argo-ci/orphan-since"] // ""),
           note: ((.annotations // {})["argo-ci/pending-reason"] // ""),
           skip: ((.annotations // {})["argo-ci/janitor"] == "skip"),
           running: ($u[.name].running // false),
           blocked: ($u[.name].blocked // false),
           overdue: ($u[.name] | if (.deadline // 0) > 0 then ($now - (.began | fromdate)) - .deadline else null end),
           cron: ((.labels // {})["workflows.argoproj.io/cron-workflow"] // ""),
           stalled: ((.annotations // {})["argo-ci/stalled-since"] // ""),
           vm: ($u[.name].vm // null),
           vmstalled: ((.annotations // {})["argo-ci/vm-stalled"] // "")}]')
  echo "$ns: $(printf '%s' "$runs" | jq 'length') runs, $(printf '%s' "$runs" | jq '[.[] | select(.done | not)] | length') unfinished"

  # 1. Unfinished runs that started too long ago, or were told to
  # stop while still queued: Argo would only act on that once they
  # got a slot, so they would hold up newer runs for nothing (hung
  # waiting runs). In the CI namespace a queued one is only marked
  # argo-ci/clear: github-poller ends its GitHub Statuses as stopped and
  # deletes it (clear_waiting), because a deleted run has no exit handler
  # to do that and this sweep has no GitHub access. One still there
  # CLEAR_AFTER minutes after the mark was missed by the poller (a hand
  # run, no repo or commit named), and is deleted here. Elsewhere there
  # are no Statuses, so it is deleted at once. A run past its first step (a vm run waiting for the VM for its
  # next check) is left to Argo: it fails that check without
  # starting it once the VM is free, then runs the exit handler,
  # which posts the statuses; deleting it would leave them pending.
  printf '%s' "$runs" | jq -c '.[] | select((.done | not) and (.skip | not)
      and (.age != null or (.shut != "" and .queued)))' | while read -r r; do
    name=$(printf '%s' "$r" | jq -r .name)
    a=$(printf '%s' "$r" | jq -r .age)
    ours=$(printf '%s' "$r" | jq -r .ours)
    [ "$name" = "$SELF" ] && continue
    if [ "$a" = null ]; then
      why="told to $(printf '%s' "$r" | jq -r .shut) while still queued"
      mark=$(printf '%s' "$r" | jq -r .clear)
      if [ "$ns" != "$(CI_NAMESPACE)" ]; then
        do_ "delete $ns/$name: $why" -X DELETE "$wf/$name"
      elif [ -z "$mark" ]; then
        patch "mark $ns/$name for github-poller to end its Statuses and delete: $why" \
          "{\"metadata\":{\"annotations\":{\"argo-ci/clear\":\"$now\"}}}" "$wf/$name"
      elif [ $((now - mark)) -ge $((CLEAR_AFTER * 60)) ]; then
        close_run "$ns" "$name" "Deleted by ci-janitor: $why, and github-poller did not clear it"
        do_ "delete $ns/$name: $why, and github-poller did not clear it in $CLEAR_AFTER minutes" -X DELETE "$wf/$name"
      fi
    elif [ "$a" -ge "$DELETE_AFTER" ]; then
      hand_over "$ns" "$name" || continue
      close_run "$ns" "$name" "Deleted by ci-janitor: running for $a minutes"
      do_ "delete $ns/$name: running for $a minutes" -X DELETE "$wf/$name"
    elif [ -n "$ours" ] && [ $((now - ours)) -ge 3600 ]; then
      patch "terminate $ns/$name: still running an hour after it was stopped" \
        "$(terminate_body "$(printf '%s' "$r" | jq -r .preempted)")" "$wf/$name"
    elif [ -z "$ours" ] && [ "$a" -ge "$STOP_AFTER" ]; then
      patch "stop $ns/$name: running for $a minutes" \
        "{\"metadata\":{\"annotations\":{\"argo-ci/janitor-stopped\":\"$now\"}},\"spec\":{\"shutdown\":\"Stop\"}}" "$wf/$name"
    fi
  done

  # 1b. Runs told to stop (or terminate) that are past their queue
  # (phase Running) and have no live pod: nothing is left to stop, so
  # Argo never ends them and they hold their slot, VM and lock for
  # good (seen 2026-10-28, two vm runs). The first sweep that sees one
  # marks it argo-ci/orphan-since; ORPHAN_TERMINATE_AFTER minutes later
  # it is told to terminate (which runs no exit handler); ORPHAN_DELETE_AFTER
  # minutes after the mark it is deleted (to the sweep: it runs every
  # 10 minutes). A stopped run should never wait: one that still waits
  # for a lock (age null above) also holds its other slots (seen
  # 2026-10-28: two vm runs held a sandbox slot and waited on the vm
  # lock), so it is terminated the same way, which releases them, and
  # deleted the same way too (30 Oct 2026: stopped vm runs waiting on the
  # vm lock stayed for hours); the poller's Status reconcile ends what
  # it left pending. A preempted vm run hands its marks to its parent
  # first (hand_over), so its Statuses are closed and it is re-run. A mark on a run that has a pod again is
  # removed. If the pod list fails, this rule is skipped.
  busy_runs=$(kube "$api/api/v1/namespaces/$ns/pods?labelSelector=workflows.argoproj.io/workflow&fieldSelector=status.phase%21%3DSucceeded,status.phase%21%3DFailed" \
    | jq -c '[.items[] | select(.metadata.deletionTimestamp == null)
        | .metadata.labels["workflows.argoproj.io/workflow"]] | unique') || busy_runs=
  if [ -n "$busy_runs" ]; then
    printf '%s' "$runs" | jq -c --argjson busy "$busy_runs" '.[] | select((.done | not) and (.skip | not)
        and .shut != "" and (.queued | not) and (.name as $n | $busy | index($n) | not))' | while read -r r; do
      name=$(printf '%s' "$r" | jq -r .name)
      since=$(printf '%s' "$r" | jq -r .orphan)
      shut=$(printf '%s' "$r" | jq -r .shut)
      waits=$(printf '%s' "$r" | jq -r '.age == null')
      [ "$name" = "$SELF" ] && continue
      if [ -z "$since" ]; then
        patch "mark $ns/$name: told to $shut with no live pod" \
          "{\"metadata\":{\"annotations\":{\"argo-ci/orphan-since\":\"$now\"}}}" "$wf/$name"
      elif [ $((now - since)) -ge $((ORPHAN_DELETE_AFTER * 60)) ]; then
        hand_over "$ns" "$name" || continue
        close_run "$ns" "$name" "Deleted by ci-janitor: told to $shut with no live pod for $(((now - since) / 60)) minutes"
        do_ "delete $ns/$name: told to $shut with no live pod for $(((now - since) / 60)) minutes" -X DELETE "$wf/$name"
      elif [ $((now - since)) -ge $((ORPHAN_TERMINATE_AFTER * 60)) ] && [ "$shut" != Terminate ]; then
        patch "terminate $ns/$name: told to $shut with no live pod for $(((now - since) / 60)) minutes" \
          "$(terminate_body "$(printf '%s' "$r" | jq -r .preempted)")" "$wf/$name"
      fi
    done
    printf '%s' "$runs" | jq -c --argjson busy "$busy_runs" '.[] | select((.done | not) and .orphan != ""
        and (.name as $n | $busy | index($n)))' | while read -r r; do
      name=$(printf '%s' "$r" | jq -r .name)
      patch "unmark $ns/$name: it has a live pod again" \
        '{"metadata":{"annotations":{"argo-ci/orphan-since":null}}}' "$wf/$name"
    done
  else
    echo "$ns: can't list pods; skipping rule 1b" >&2
  fi

  # 1c. A run holding the VM (ci-limits/vm) whose VM step made no
  # progress for VM_STALL_AFTER minutes: no step under the holder started or
  # ended, and its running pods wrote no log line, in that time. ci-limits/vm
  # is one slot, so one hung VM held every vm check of every repo (29 Nov
  # 2026: from 04:53 UTC all sat at "Waiting for a VM"), and rule 1 waits
  # STOP_AFTER minutes from the step's start. A pod still Pending (the VM
  # booting, or stuck booting) has no log, so it counts as silent; a log
  # that can't be read counts as progress, so a hiccup never stops a run.
  # The run is stopped with the cause (argo-ci/cause, which the exit
  # handler puts on the Status) and marked argo-ci/vm-stalled, and the VM
  # step's pods are deleted, which ends the VM and frees the slot. Still
  # holding with no progress VM_STALL_FORCE minutes after the mark, it is
  # terminated and those pods are force-deleted (grace 0). Each step reads
  # the mark first, so a repeated sweep does nothing twice.
  if [ "$ns" = "$(CI_NAMESPACE)" ] && [ "$unfinished" != null ]; then
    printf '%s' "$runs" | jq -c --argjson now "$now" --argjson after "$VM_STALL_AFTER" '.[]
        | select((.done | not) and (.skip | not) and .vm != null and ($now - .vm.last) >= $after * 60)' \
      | while read -r r; do
      name=$(printf '%s' "$r" | jq -r .name)
      [ "$name" = "$SELF" ] && continue
      last=$(printf '%s' "$r" | jq -r .vm.last)
      ids=$(printf '%s' "$r" | jq -c .vm.pods)
      ours=$(printf '%s' "$r" | jq -r .ours)
      shut=$(printf '%s' "$r" | jq -r .shut)
      mark=$(printf '%s' "$r" | jq -r .vmstalled)
      case $mark in *[!0-9]*) mark=;; esac
      # The VM step's live pods: name, Running or not. The list is read on its
      # own first: in a pipe a failed read would look like no pods (no
      # pipefail), and the rule would judge the run on its steps alone.
      podlist=$(kube "$api/api/v1/namespaces/$ns/pods?labelSelector=workflows.argoproj.io%2Fworkflow%3D$name") \
        || { echo "$ns: can't list the pods of $name; skipping rule 1c for it" >&2; continue; }
      vmpods=$(printf '%s' "$podlist" \
        | jq -r --argjson ids "$ids" --arg run "$name" '.items[] | select(.metadata.deletionTimestamp == null
            and (.metadata.labels // {})["workflows.argoproj.io/workflow"] == $run
            and ((.status.phase // "") | IN("Pending", "Running"))
            and (((.metadata.annotations // {})["workflows.argoproj.io/node-id"] // "") as $i | $ids | index($i)))
          | "\(.metadata.name) \(.status.phase)"') \
        || { echo "$ns: can't list the pods of $name; skipping rule 1c for it" >&2; continue; }
      # The newest log line of each running pod, or none.
      heard=$last
      while read -r pod phase; do
        [ "$phase" = Running ] || continue
        line=$(kube_obj "$api/api/v1/namespaces/$ns/pods/$pod/log?container=main&timestamps=true&tailLines=1&limitBytes=256") \
          || { heard=unknown; break; }
        t=$(printf '%s' "$line" | head -n 1 | cut -c1-19 | sed 's/$/Z/' | jq -Rr 'try fromdate catch empty')
        [ -n "$t" ] && [ "$t" -gt "$heard" ] && heard=$t
      done <<EOF_PODS
$vmpods
EOF_PODS
      if [ "$heard" = unknown ]; then
        echo "$ns: can't read the log of a VM pod of $name; rule 1c leaves it this sweep" >&2
        continue
      fi
      quiet=$(((now - heard) / 60))
      [ "$quiet" -ge "$VM_STALL_AFTER" ] || continue
      why="hung: its VM check made no progress (no new step, no log line) for $quiet minutes while holding the VM"
      if [ -z "$mark" ]; then
        patch "stop $ns/$name and free its VM: $why" "$(jq -cn --arg why "$why" --arg now "$now" --arg ours "$ours" --arg shut "$shut" '
            {metadata: {annotations: ({"argo-ci/vm-stalled": $now}
              + (if $ours == "" then {"argo-ci/cause": $why, "argo-ci/janitor-stopped": $now} else {} end))}}
            + (if $shut == "" then {spec: {shutdown: "Stop"}} else {} end)')" "$wf/$name"
        printf '%s\n' "$vmpods" | while read -r pod phase; do
          [ -n "$pod" ] || continue
          do_ "delete pod $ns/$pod (its VM): $why" -X DELETE "$api/api/v1/namespaces/$ns/pods/$pod"
        done
      elif [ $((now - mark)) -ge $((VM_STALL_FORCE * 60)) ]; then
        [ "$shut" = Terminate ] || patch "terminate $ns/$name: still holding the VM $(((now - mark) / 60)) minutes after it was stopped for no progress" \
          '{"spec":{"shutdown":"Terminate"}}' "$wf/$name"
        printf '%s\n' "$vmpods" | while read -r pod phase; do
          [ -n "$pod" ] || continue
          do_ "force-delete pod $ns/$pod (its VM): still there $(((now - mark) / 60)) minutes after its run was stopped for no progress" \
            -X DELETE "$api/api/v1/namespaces/$ns/pods/$pod?gracePeriodSeconds=0"
        done
      fi
    done
  fi

  # 2. Pods Argo made: stuck in Pending, or left without a run. Not one
  # that waits for room ("Insufficient cpu"): a new pod would wait the
  # same, so rule 2b reports it and leaves it.
  # Not finished pods: Kubernetes removes those with their run
  # (owner reference), and they are most of the list.
  live=$(printf '%s' "$runs" | jq -c '[.[] | select(.done | not) | .name]')
  all=$(printf '%s' "$runs" | jq -c '[.[].name]')
  skip=$(printf '%s' "$runs" | jq -c '[.[] | select(.skip) | .name]')
  kube "$api/api/v1/namespaces/$ns/pods?labelSelector=workflows.argoproj.io/workflow&fieldSelector=status.phase%21%3DSucceeded,status.phase%21%3DFailed" \
    | jq -c --argjson now "$now" '.items[] | {name: .metadata.name,
        run: .metadata.labels["workflows.argoproj.io/workflow"], phase: .status.phase,
        age: (($now - (.metadata.creationTimestamp | fromdate)) / 60 | floor),
        gone: (.metadata.deletionTimestamp != null),
        full: any((.status.conditions // [])[]; .type == "PodScheduled" and .status == "False"
          and ((.message // "") | test("Insufficient (cpu|memory)")))}' \
    | while read -r p; do
      name=$(printf '%s' "$p" | jq -r .name)
      run=$(printf '%s' "$p" | jq -r .run)
      [ "$(printf '%s' "$p" | jq -r .gone)" = true ] && continue
      printf '%s' "$skip" | jq -e --arg r "$run" 'index($r)' >/dev/null && continue
      if ! printf '%s' "$all" | jq -e --arg r "$run" 'index($r)' >/dev/null && run_over gone "$wf" "$run"; then
        do_ "delete pod $ns/$name: its run $run is gone" -X DELETE "$api/api/v1/namespaces/$ns/pods/$name"
      elif [ "$(printf '%s' "$p" | jq -r .phase)" = Pending ] \
        && [ "$(printf '%s' "$p" | jq -r .full)" = false ] \
        && [ "$(printf '%s' "$p" | jq -r .age)" -ge "$POD_PENDING" ]; then
        do_ "delete pod $ns/$name: Pending for $(printf '%s' "$p" | jq -r .age) minutes" \
          -X DELETE "$api/api/v1/namespaces/$ns/pods/$name"
      fi
    done

  # 2b. Pods by cause. One classifier maps a pod to a cause, and each
  # cause has one action and one explanation:
  #   start-error        StartError, CreateContainerConfigError, ErrImagePull,
  #                      ImagePullBackOff or InvalidImageName: never retried.
  #                      The run is stopped with the cause in argo-ci/cause
  #                      (repo-ci's exit handler puts it on the Status), and
  #                      the (Check, image) is quarantined.
  #   affinity-conflict  Pending on a "volume node affinity conflict": the
  #                      volume is bound to another node. The pod and its
  #                      scratch volumes are deleted PENDING_FIX_AFTER minutes
  #                      after the pod was made, so the retry can land
  #                      anywhere. The run's workspace volume (<run>-work)
  #                      holds the checkout and is kept; the run is stopped
  #                      with the cause instead, to be run again.
  #   volume-missing     Pending on 'persistentvolumeclaim "<run>-work" not
  #                      found': something deleted the workspace volume under
  #                      a running run (29 Oct: #427's run held a repo-ci slot
  #                      for 30 minutes). The pod can never be scheduled, so
  #                      the pod is deleted and the run stopped with the cause,
  #                      PENDING_FIX_AFTER minutes after the pod was made; that
  #                      frees its slot, and the commit is run again.
  #   cluster-full       Pending on "Insufficient cpu" or memory: not deleted
  #                      (a new pod would wait the same). Reported, with the
  #                      scheduler's node numbers, in argo-ci/pending-reason.
  #   transient          Any other failed pod (OOMKilled, evicted, a lost
  #                      node): Argo's retry handles it; only the dead-pod
  #                      cleanup below touches it.
  # A Pending pod whose (Check, image) is quarantined fails at once: its
  # run is stopped and the pod deleted, so no slot waits to run what is known
  # not to start. Failed pods are deleted DEAD_POD_AFTER minutes after they
  # failed (84 StartError pods piled up on 2026-10-28), except one marked
  # argo-ci/keep-logs that ran: its logs go with its run. The other two
  # causes, a stop with no pods (rule 1b) and a ghost lock (rule 5), say why
  # in their own rules. The Check is the pod's argo-ci/check annotation and
  # the image its main container's: a pod without the annotation is
  # classified but never quarantined. If the pod list fails, this rule is
  # skipped.
  allpods=$(kube "$api/api/v1/namespaces/$ns/pods?labelSelector=workflows.argoproj.io/workflow") || allpods=
  if [ -n "$allpods" ]; then
    actions=$(printf '%s' "$allpods" | jq -c --argjson now "$now" --argjson runs "$runs" --argjson q "$quarantine" --arg release "$release" \
        --argjson dead "$DEAD_POD_AFTER" --argjson fix "$PENDING_FIX_AFTER" --argjson qfor "$QUARANTINE_FOR" '
      def det: ["StartError", "CreateContainerConfigError", "ErrImagePull", "ImagePullBackOff", "InvalidImageName"];
      def mins($t): (($now - ($t | fromdate)) / 60 | floor);
      def clean: gsub("[^A-Za-z0-9._-]"; "_");
      ($runs | map({(.name): .}) | add // {}) as $r
      | [.items[] | select(.metadata.deletionTimestamp == null) | . as $p
        | ([(.status.containerStatuses // [])[], (.status.initContainerStatuses // [])[]
            | (.state.waiting.reason, .state.terminated.reason) | strings]
          | map(select(. as $x | det | index($x))) | first // "") as $why
        | ([(.status.conditions // [])[] | select(.type == "PodScheduled" and .status == "False") | .message // ""] | first // "") as $sched
        | ((.spec.containers // []) | (map(select(.name == "main")) + .)[0].image // "") as $image
        | (.metadata.annotations["argo-ci/check"] // "") as $check
        | .metadata.creationTimestamp as $created
        | (.metadata.labels["workflows.argoproj.io/workflow"]) as $n
        | select($r[$n] != null and ($r[$n].skip | not))
        | {name: .metadata.name, run: $n, phase: .status.phase, check: $check, image: $image,
           key: (if $check != "" and $image != "" then (($check | clean)[:100] + "--" + ($image | clean)[-60:]) else "" end),
           keep: (.metadata.labels["argo-ci/keep-logs"] == "true"),
           claims: [(.spec.volumes // [])[].persistentVolumeClaim.claimName | strings | select(startswith($n + "-"))],
           age: mins($created),
           idle: mins([(.status.containerStatuses // [])[].state.terminated.finishedAt // empty | select(. > "2000")] | max // $created),
           shut: $r[$n].shut, done: $r[$n].done, note: $r[$n].note,
           cause: (if $why != "" then "start-error"
                   elif .status.phase == "Pending" and ($sched | test("Insufficient (cpu|memory)")) then "cluster-full"
                   elif .status.phase == "Pending" and ($sched | test("volume node affinity conflict")) then "affinity-conflict"
                   elif .status.phase == "Pending" and ($sched | test("persistentvolumeclaim .*not found")) then "volume-missing"
                   elif .status.phase == "Failed" then "transient" else "" end),
           explain: (if $why != "" then "\($check): \($why), not retried (image \($image))"
                     elif $sched | test("Insufficient (cpu|memory)") then "cluster full: \($sched)"
                     elif $sched | test("persistentvolumeclaim .*not found") then "workspace volume gone (\($sched)): run the commit again"
                     elif $sched | test("volume node affinity conflict") then "volume node affinity conflict: pod deleted (and any scratch volume) so the retry can land on another node"
                     else "" end)}] as $pods
      | ($pods | map(select(.cause == "cluster-full") | .run)) as $full
      | (
        ($pods | map(select(.cause == "start-error" and (.done | not) and .shut == "")) | unique_by(.run)[]
          | {act: "stop", run, pod: "", why: .explain}),
        ($pods | map(select(.cause == "start-error" and (.done | not) and .key != "" and ($q[.key] | not))) | unique_by(.key)[]
          | {act: "quarantine", key, entry: {check, image, cause, why: .explain, release: $release, since: $now}}),
        ($pods | map(select(.cause == "" and .phase == "Pending" and (.done | not) and .shut == "" and .key != "" and ($q[.key] != null))) | unique_by(.run)[]
          | $q[.key] as $e | (($now - $e.since) / 60 | floor) as $ago
          | {act: "stop", run, pod: .name,
             why: "quarantined: \($e.why), \($ago) minutes ago; the Check is tried again \($qfor - $ago) minutes from now"}),
        ($pods | map(select(.cause == "affinity-conflict" and .age >= $fix))[]
          | {act: "unstick", run, pod: .name, why: .explain, claims: [.claims[] | select(endswith("-work") | not)]}),
        ($pods | map(select(.cause == "affinity-conflict" and .age >= $fix and .shut == "" and (.done | not) and any(.claims[]; endswith("-work")))) | unique_by(.run)[]
          | {act: "stop", run, pod: "", why: "volume node affinity conflict on the workspace volume, which holds the checkout: run the commit again"}),
        ($pods | map(select(.cause == "volume-missing" and .age >= $fix and .shut == "" and (.done | not))) | unique_by(.run)[]
          | {act: "stop", run, pod: .name, why: .explain}),
        ($pods | map(select(.cause == "cluster-full" and .note != .explain)) | unique_by(.run)[]
          | {act: "note", run, pod: .name, why: .explain}),
        ($runs[] | select(.note != "" and (.name | IN($full[]) | not)) | {act: "unnote", run: .name, pod: "", why: ""}),
        ($pods | map(select(.phase == "Failed" and .idle >= $dead and ((.keep | not) or .cause == "start-error")))[]
          | {act: "bury", run, pod: .name, why: "failed \(.idle) minutes ago"})
      )') || { echo "$ns: can't classify pods; skipping rule 2b" >&2; actions=; }
    printf '%s\n' "$actions" | while read -r a; do
        [ -n "$a" ] || continue
        g() { printf '%s' "$a" | jq -r "$@"; }
        run=$(g .run); pod=$(g .pod); why=$(g .why)
        podurl="$api/api/v1/namespaces/$ns/pods/$pod"
        case $(g .act) in
          stop)
            patch "stop $ns/$run: $why" "$(jq -cn --arg why "$why" --arg now "$now" '{metadata: {annotations:
              {"argo-ci/cause": $why, "argo-ci/janitor-stopped": $now}}, spec: {shutdown: "Stop"}}')" "$wf/$run"
            [ -z "$pod" ] || do_ "delete pod $ns/$pod: $why" -X DELETE "$podurl" ;;
          quarantine)
            patch "quarantine $(g .entry.check) on $(g .entry.image) for $QUARANTINE_FOR minutes: $(g .entry.why)" \
              "$(jq -cn --arg k "$(g .key)" --arg v "$(g -c .entry)" '{data: {($k): $v}}')" "$qurl" ;;
          unstick)
            do_ "delete pod $ns/$pod: $why" -X DELETE "$podurl"
            for pvc in $(g '.claims[]'); do
              do_ "delete volume $ns/$pvc: $why" -X DELETE "$api/api/v1/namespaces/$ns/persistentvolumeclaims/$pvc"
            done ;;
          note)
            patch "note on $ns/$run: $why" "$(jq -cn --arg why "$why" '{metadata: {annotations: {"argo-ci/pending-reason": $why}}}')" "$wf/$run" ;;
          unnote)
            patch "clear the note on $ns/$run: no pod of it waits for room" '{"metadata":{"annotations":{"argo-ci/pending-reason":null}}}' "$wf/$run" ;;
          bury)
            do_ "delete pod $ns/$pod: $why" -X DELETE "$podurl" ;;
        esac
      done
  else
    echo "$ns: can't list pods; skipping rule 2b" >&2
  fi

  # 2c. Pods stuck Terminating (on a node whose kubelet no longer answers,
  # so nothing confirms they stopped): force-remove any that has been
  # terminating for STUCK_TERMINATING minutes, long past its grace period.
  # Argo then sees the pod gone, fails the step and frees the run's slots,
  # and the CronWorkflow's active list (Forbid) no longer holds. Seen
  # 2026-10-30: wk-3 went NotReady and its poll pod kept the poller's
  # schedule blocked. Not a pod that is still running its grace period, nor
  # one of a run annotated argo-ci/janitor=skip.
  kube "$api/api/v1/namespaces/$ns/pods?labelSelector=workflows.argoproj.io/workflow" \
    | jq -r --argjson now "$now" --argjson stuck "$STUCK_TERMINATING" --argjson skip "$skip" '.items[]
        | select(.metadata.deletionTimestamp != null
            and (.metadata.labels["workflows.argoproj.io/workflow"] as $r | $skip | index($r) | not)
            and ($now - (.metadata.deletionTimestamp | fromdate)) >= $stuck * 60)
        | .metadata.name' 2>/dev/null \
    | while read -r stuck_pod; do
      do_ "force-delete pod $ns/$stuck_pod: terminating for over $STUCK_TERMINATING minutes" \
        -X DELETE -H "Content-Type: application/json" -d '{"gracePeriodSeconds":0}' \
        "$api/api/v1/namespaces/$ns/pods/$stuck_pod"
    done

  # 2d. A run of a CronWorkflow that the workflow controller lost: it says
  # Running, but nothing is running. Seen 24 Nov 2026 (github-poller-1795489440):
  # the controller marked the poll Succeeded, its write of that to the API
  # server failed on a reset connection, and it gives up on any failed write
  # but a conflict. It looked at the run again only at its 20-minute resync
  # (its activeDeadlineSeconds did not end it sooner), and until then the
  # CronWorkflow's concurrencyPolicy Forbid started no new poll: CI noticed
  # nothing for 22 minutes.
  # A run of a CronWorkflow in STALL_CRONS, phase Running and not told to
  # stop, is lost when it has pods and all of them ended STALL_AFTER minutes
  # ago, or when it is STALL_AFTER minutes past its activeDeadlineSeconds
  # (the controller would have ended it by then), and no pod is live in
  # either case (Pending, Running or still Terminating). A healthy run
  # looks like this only when the controller itself has been stuck for
  # stall-after plus stall-delete-after minutes: it starts the next step
  # within seconds of the last pod ending, and a failed find is retried
  # after 5 seconds. Then the poll is deleted and the next one redoes it.
  # A run with a step whose pod Kubernetes refused (quota full, an
  # admission webhook) is waiting, not lost: Argo leaves that step Pending
  # with no pod and tries again, so it is left alone. A lost run is first marked
  # argo-ci/stalled-since: that write alone makes the controller look at
  # the run again (any change to it does), which finishes one it merely
  # lost. Still lost STALL_DELETE_AFTER minutes after the mark, it is
  # deleted: Kubernetes removes its pods, the CronWorkflow drops it from its
  # active list and the next run starts on time. Only a CronWorkflow whose
  # next run redoes all the work belongs in STALL_CRONS: github-poller
  # decides everything from GitHub, and the runs it started are not owned
  # by the poll, so a deleted poll loses nothing. Stopping it instead would
  # need the controller to act, and the controller is what lost it. A mark
  # on a run that is no longer lost is removed. Skipped when the run or pod
  # list failed.
  if [ -n "$STALL_CRONS" ] && [ "$unfinished" != null ] && [ -n "$allpods" ]; then
    lost=$(printf '%s' "$allpods" | jq -c --argjson now "$now" --argjson runs "$runs" --arg crons "$STALL_CRONS" \
        --argjson after "$STALL_AFTER" '
      def mins($t): (($now - ($t | fromdate)) / 60 | floor);
      ($crons | split(" ") | map(select(. != ""))) as $c
      | (reduce .items[] as $p ({};
          .[$p.metadata.labels["workflows.argoproj.io/workflow"]] += [{
            live: ($p.metadata.deletionTimestamp != null or ($p.status.phase | IN("Succeeded", "Failed") | not)),
            idle: mins([($p.status.containerStatuses // [])[].state.terminated.finishedAt // empty
                | select(. > "2000")] | max // $p.metadata.creationTimestamp)}])) as $pods
      | $runs[] | select((.done | not) and (.skip | not) and .shut == "" and .running
          and (.cron as $x | $c | index($x) != null))
      | ($pods[.name] // []) as $ps
      | ($ps | map(.idle) | min) as $idle
      | {name, stalled,
         why: (if .blocked or any($ps[]; .live) then ""
               elif ($ps | length) > 0 and $idle >= $after
                 then "Running, but its last pod ended \($idle) minutes ago"
               elif (.overdue // -1) >= $after * 60
                 then "Running \(.overdue / 60 | floor) minutes past its activeDeadlineSeconds"
               else "" end)}') \
      || { echo "$ns: can't classify lost runs; skipping rule 2d" >&2; lost=; }
    printf '%s\n' "$lost" | while read -r r; do
        [ -n "$r" ] || continue
        name=$(printf '%s' "$r" | jq -r .name)
        mark=$(printf '%s' "$r" | jq -r .stalled)
        # A mark that is not a number (this rule did not write it) is
        # replaced, never used in a sum.
        since=$mark; case $since in *[!0-9]*) since=;; esac
        why=$(printf '%s' "$r" | jq -r .why)
        [ "$name" = "$SELF" ] && continue
        if [ -z "$why" ]; then
          [ -z "$mark" ] || patch "unmark $ns/$name: no longer lost" \
            '{"metadata":{"annotations":{"argo-ci/stalled-since":null}}}' "$wf/$name"
        elif [ -z "$since" ]; then
          patch "mark $ns/$name, so the controller looks at it again: $why" \
            "{\"metadata\":{\"annotations\":{\"argo-ci/stalled-since\":\"$now\"}}}" "$wf/$name"
        elif [ $((now - since)) -ge $((STALL_DELETE_AFTER * 60)) ] && ! run_over done "$wf" "$name"; then
          close_run "$ns" "$name" "Deleted by ci-janitor: the workflow controller lost it ($why)"
          do_ "delete $ns/$name: $why, and still so $(((now - since) / 60)) minutes after it was marked" -X DELETE "$wf/$name"
        fi
      done
  fi

  # 3. Volumes whose run is finished or gone.
  kube "$api/api/v1/namespaces/$ns/persistentvolumeclaims" \
    | jq -r '.items[] | select(.metadata.deletionTimestamp == null)
        | [.metadata.name, ((.metadata.ownerReferences // [])[] | select(.kind == "Workflow") | .name)]
        | select(length == 2) | @tsv' \
    | while IFS="$(printf '\t')" read -r pvc run; do
      if ! printf '%s' "$live" | jq -e --arg r "$run" 'index($r)' >/dev/null && run_over done "$wf" "$run"; then
        do_ "delete volume $ns/$pvc: its run $run is finished or gone" \
          -X DELETE "$api/api/v1/namespaces/$ns/persistentvolumeclaims/$pvc"
      fi
    done
done

wf="$api/apis/argoproj.io/v1alpha1/namespaces/$(CI_NAMESPACE)/workflows"
# jq: when a run began waiting for a lock (epoch seconds), or
# null. A whole run waits from its creation; a vm run's check
# (repo-ci-vm.yaml takes the VM per check) from that step's start.
# A run holding a lock is not waiting, even with a step waiting
# for the run's own mutex behind the check that holds the VM. Its repo's
# share of the Sandbox Lane (sandbox.<share>) is no such lock: a check takes
# it first and then waits for its place.
WAITING_SINCE='def waiting_since: if any((.status.synchronization.semaphore.holding // [])[];
    ((.semaphore // "") | test("/ci-limits/sandbox[.]") | not) and ((.holders // []) | length > 0)) then null else [
    (select((.status.message // "") | test("Waiting for .*lock")) | .metadata.creationTimestamp),
    ((.status.nodes // {})[] | select(((.phase // "") | IN("Pending", "Running"))
      and ((.message // "") | test("Waiting for .*lock"))) | .startedAt // empty)]
  | map(fromdate) | min end;'

# 4. Urgent makes room (argo-ci only): a run in the Urgent Tier
# (priority TIER_URGENT or above) waits for a lock (a repo-ci slot
# or a VM, no other) that a Normal run holds. A Sandbox Lane or route place
# is one check's: it frees when that check ends and the Urgent run is first
# in line for it, so stopping the holder's whole run gains minutes and
# throws away every check it has left (#44). (One raised to Urgent after its
# vm run was made keeps its repo's sandbox share, and may first wait for a
# Normal check of the repo to end: docs/sandbox-lane.md, "One repo's
# share".) Argo never takes a lock back, so
# stop the holder: the lowest priority, and of those the latest
# started (least work lost). A CI Main run (TIER_CI_MAIN) or an
# Urgent one is never stopped; no other Tier makes room (ADR 0014),
# and nothing is raised by age: within a Tier Argo serves the oldest
# first. One per lock per sweep, and none while a run
# stopped for it is still finishing, so a slot freed is not
# freed twice. The annotation tells ci-rerun to start that
# commit again once it has stopped; argo-ci/janitor-stopped lets
# rule 1 terminate it if its exit handler hangs. Not runs
# already told to stop, nor ones marked argo-ci/janitor=skip.
# The VM Slot is cost-aware (#402) once PROMETHEUS_URL is set: a holder is
# stopped only if its repo's median vm check (a histogram over 7 days) leaves
# it more than VM_PREEMPT_MIN_LEFT seconds, counted from when its node took the
# VM. A holder nearly done keeps its VM and the Urgent run waits, and so does
# every holder while the history can't be read. A repo the history has no
# vm checks for (pull-host-1-runner on 29 Oct) is stopped: an Urgent run is not made
# to wait out a run whose length nobody knows. Unset (the default), every
# Normal holder can be stopped.
VM_PREEMPT_MIN_LEFT=${VM_PREEMPT_MIN_LEFT:-300}
PROMETHEUS_URL=${PROMETHEUS_URL-$(PROMETHEUS_URL)}
# prom_query <max seconds> <promql>: Prometheus' JSON answer on stdout. When it
# can't be had, why goes to stderr (the host, the curl failure or the HTTP
# status and the start of the body, and a body that isn't a successful query
# answer) and the status is 1, so a log says what to fix instead of nothing.
prom_query() {
  _rc=0
  _r=$(curl -s --max-time "$1" -G "$PROMETHEUS_URL/api/v1/query" --data-urlencode "query=$2" -w '\n%{http_code}') || _rc=$?
  if [ "$_rc" -ne 0 ]; then
    case $_rc in
      6) _why="could not resolve the host" ;;
      7) _why="connection refused" ;;
      28) _why="no answer within ${1}s" ;;
      *) _why="curl exit $_rc" ;;
    esac
    echo "prometheus $PROMETHEUS_URL: $_why" >&2
    return 1
  fi
  _code=$(printf '%s\n' "$_r" | tail -n 1)
  _body=$(printf '%s\n' "$_r" | sed '$d')
  if [ "$_code" != 200 ]; then
    echo "prometheus $PROMETHEUS_URL: HTTP $_code: $(printf '%s' "$_body" | head -c 200)" >&2
    return 1
  fi
  if ! printf '%s' "$_body" | jq -e '.status == "success"' >/dev/null 2>&1; then
    echo "prometheus $PROMETHEUS_URL: not a successful query answer: $(printf '%s' "$_body" | head -c 200)" >&2
    return 1
  fi
  printf '%s\n' "$_body"
}
history=null
history_read=false
if [ -n "$PROMETHEUS_URL" ]; then
  history=$(prom_query 15 'histogram_quantile(0.5, sum by (repo, le) (increase(argo_workflows_ci_outcome_duration_seconds_bucket{lane="vm"}[7d])))' \
    | jq -c '[.data.result[]? | select(.value[1] | test("Inf|NaN") | not) | {key: .metric.repo, value: (.value[1] | tonumber)}] | from_entries') \
    || history=
  if [ -z "$history" ]; then
    echo "can't read the vm check history; an Urgent run waits for a VM" >&2
    history='{}'
  else
    history_read=true
    echo "vm check history: $(printf '%s' "$history" | jq 'length') repos"
  fi
fi
{ kube "$wf?labelSelector=workflows.argoproj.io/completed!%3Dtrue" \
    || echo "can't list runs; skipping Urgent runs' room" >&2; } \
  | jq -r --argjson u "$TIER_URGENT" --argjson m "$TIER_CI_MAIN" --argjson hist "$history" --argjson hist_read "$history_read" --argjson now "$now" \
      --argjson minleft "$VM_PREEMPT_MIN_LEFT" '.items as $all | [$all[] | select((.spec.shutdown // "") == "")] as $runs
        | [$runs[] | select((.spec.priority // 0) >= $u)
            | [.status.message, (.status.nodes // {})[].message][] | strings
            | capture("Waiting for (?<lock>\\S+) lock") | .lock] | unique | .[] as $lock
        | select($lock | test("/ci-limits/(repo-ci|vm)$"))
        | select(all($all[]; ((.metadata.annotations // {})["argo-ci/preempted"] // "") == ""
            or all(.status.synchronization.semaphore.holding[]?; .semaphore != $lock)))
        | [$runs[] | select((.spec.priority // 0) < $m
            and (.metadata.annotations // {})["argo-ci/janitor"] != "skip"
            and any(.status.synchronization.semaphore.holding[]?; .semaphore == $lock))] as $cands
        # Seconds the vm check has left: the repo median minus the
        # time its node has held the VM; null without history. A holder key
        # is "namespace/workflow/node" under a prometheus-url, the node ID last.
        | def left($lock): . as $r
            | ([.status.synchronization.semaphore.holding[]? | select(.semaphore == $lock) | .holders[]?] as $ids
              | [$ids[] | split("/") | last as $i | $r.status.nodes[$i].startedAt? // empty | fromdate] | min // ($r.status.startedAt // $r.metadata.creationTimestamp | fromdate)) as $since
            | (([$r.spec.arguments.parameters[]? | select(.name == "repo") | .value][0]) as $repo
              | $hist[$repo // ""]) as $typical
            | if $typical == null then null else $typical - ($now - $since) end;
        ($lock | test("/ci-limits/vm$")) as $vm
        | (if $vm and $hist != null then [$cands[] | select((left($lock) | if . == null then $hist_read else . > $minleft end))] else $cands end) as $ok
        | if ($ok | length) == 0 and ($cands | length) > 0 then
            "keep \($lock) \([$cands[].metadata.name] | join(","))"
          else
            $ok | sort_by([(.spec.priority // 0),
              -((.status.startedAt // "1970-01-01T00:00:00Z") | fromdate)]) | first // empty
            | "\($lock) \(.metadata.name) \(.metadata.uid) \(.metadata.resourceVersion) \(.spec.priority // 0)"
          end' \
    | while read -r lock name uid rv p; do
      if [ "$lock" = keep ]; then
        echo "keeping the holder(s) of $name ($uid): each has $VM_PREEMPT_MIN_LEFT seconds or less left of its vm check, or the history can't be read; the Urgent run waits"
        continue
      fi
      patch "stop argo-ci/$name (priority $p): an Urgent run waits for $lock" \
        "$(jq -cn --arg uid "$uid" --arg rv "$rv" --arg now "$now" '{metadata: {uid: $uid, resourceVersion: $rv,
          annotations: {"argo-ci/preempted": $now, "argo-ci/janitor-stopped": $now}}, spec: {shutdown: "Stop"}}')" "$wf/$name"
    done

# 4b. Urgent makes room for a pod (argo-ci only): an Urgent run's pod
# has been Pending for PREEMPT_PENDING minutes because no node has the
# CPU ("Insufficient cpu"). Kubernetes can't help (seen 2026-10-28:
# "preemption: no victims", the pod of an Urgent run behind a Normal run's
# VM), so stop a run as rule 4 does: the lowest priority with a running
# pod, and of those the latest started, never CI Main or Urgent, never a
# skipped one, never a CronWorkflow's run (the poller, ci-rerun: Argo
# labels them, and stopping one would halt the healing), never this
# sweep itself. One per sweep, and none while a run stopped for this is
# still running a pod. If the pod list fails, this rule is skipped.
# (The address is set apart: kustomize can't fill a value in inside $(...).)
live_pods_url="$api/api/v1/namespaces/$(CI_NAMESPACE)/pods?labelSelector=workflows.argoproj.io/workflow&fieldSelector=status.phase%21%3DSucceeded,status.phase%21%3DFailed"
pending=$(kube "$live_pods_url" \
  | jq -c --argjson now "$now" '[.items[] | select(.metadata.deletionTimestamp == null)
      | {run: .metadata.labels["workflows.argoproj.io/workflow"], phase: .status.phase,
         age: (($now - (.metadata.creationTimestamp | fromdate)) / 60 | floor),
         nocpu: any((.status.conditions // [])[]; .type == "PodScheduled" and .status == "False"
           and ((.message // "") | test("Insufficient cpu")))}]') \
  || { echo "can't list pods; skipping Urgent runs' pod room" >&2; pending=; }
if [ -n "$pending" ]; then
  { kube "$wf?labelSelector=workflows.argoproj.io/completed!%3Dtrue" \
      || echo "can't list runs; skipping Urgent runs' pod room" >&2; } \
    | jq -r --argjson pods "$pending" --argjson u "$TIER_URGENT" --argjson m "$TIER_CI_MAIN" --argjson w "$PREEMPT_PENDING" --arg self "$SELF" \
        '.items as $all | [$all[] | select((.spec.shutdown // "") == "")] as $runs
        | ([$pods[] | select(.nocpu and .phase == "Pending" and .age >= $w) | .run] | unique) as $starved
        | [$runs[] | select((.spec.priority // 0) >= $u and (.metadata.name | IN($starved[])))] as $urgent
        | select(($urgent | length) > 0)
        | ([$pods[] | select(.phase == "Running") | .run] | unique) as $running
        | select(all($all[]; ((.metadata.annotations // {})["argo-ci/preempted"] // "") == ""
            or (.metadata.name | IN($running[]) | not)))
        | [$runs[] | select((.spec.priority // 0) < $m
            and (.metadata.annotations // {})["argo-ci/janitor"] != "skip"
            and .metadata.name != $self
            and ((.metadata.labels // {})["workflows.argoproj.io/cron-workflow"] // "") == ""
            and (.metadata.name | IN($running[])))]
        | sort_by([(.spec.priority // 0),
            -((.status.startedAt // "1970-01-01T00:00:00Z") | fromdate)]) | first // empty
        | "\(.metadata.name) \(.metadata.uid) \(.metadata.resourceVersion) \(.spec.priority // 0) \($urgent[0].metadata.name)"' \
    | while read -r name uid rv p fast; do
      patch "stop argo-ci/$name (priority $p): the pod of $fast waits for CPU" \
        "$(jq -cn --arg uid "$uid" --arg rv "$rv" --arg now "$now" '{metadata: {uid: $uid, resourceVersion: $rv,
          annotations: {"argo-ci/preempted": $now, "argo-ci/janitor-stopped": $now}}, spec: {shutdown: "Stop"}}')" "$wf/$name"
    done
fi

# 5. Argo's lock wedged (argo-ci only): runs have waited for a
# lock for a while, yet fewer of its holders are running than it
# allows. Seen 2026-10-13 and -14 after controller restarts (no
# CI pod at all), and 2026-10-15 for the vm lock (one VM
# running, 0 of 2 free: a slot kept by a run that was stopped).
[ "$WEDGE_AFTER" = off ] && exit 0
# From the unfinished runs: how many wait for any lock (the
# waiting_since above), how many wait for a VM (a vm run, or a vm check node of a run made
# before vm runs; both for over WEDGE_AFTER minutes), and how
# many vm slots the runs record holding.
limits='{}'
locks() {
  kube "$wf?labelSelector=workflows.argoproj.io/completed!%3Dtrue" \
    | jq -c --argjson now "$now" --argjson w "$WEDGE_AFTER" --argjson lim "$limits" "$WAITING_SINCE"'[.items[] | waiting_since as $ws | {
        # A whole run, or a check of a vm run (the VM is taken
        # per check), waiting while the run holds no lock.
        run: ($ws != null and ($now - $ws) / 60 >= $w),
        # A node that fails to get its slot back after a controller
        # restart keeps its phase, so a Running one can wait too.
        vm_waiting: ((if ((.status.message // "") | test("Waiting for .*/vm lock"))
            and ($now - (.metadata.creationTimestamp | fromdate)) / 60 >= $w then 1 else 0 end)
          + ([.status.nodes // {} | .[]
            | select((.phase == "Pending" or .phase == "Running")
                and ((.message // "") | test("Waiting for .*/vm lock")))
            | select(($now - ((.startedAt // empty) | fromdate)) / 60 >= $w)] | length)),
        vm_held: ([.status.synchronization.semaphore.holding[]?
          | select(.semaphore | test("/ci-limits/vm$")) | .holders[]?] | length),
        # what the controller says it holds of each lock a step waits for
        # (size - free), by the last two path segments
        seen: [[.status.message, (.status.nodes // {})[].message][] | strings
          | capture("Waiting for (?<l>\\S+) lock\\. Lock status: (?<f>[0-9]+)/(?<s>[0-9]+)")?
          | {k: (.l | split("/") | .[-2:] | join("/")), n: ((.s | tonumber) - (.f | tonumber)), size: (.s | tonumber)}
          # A message keeps the size the lock had when it was written; one
          # from before ci-limits changed says nothing about now.
          | select(($lim[.k | split("/") | last] | tonumber? // null) == .size)],
        # every semaphore the run records holding, by its last two path segments
        holds: [.status.synchronization.semaphore.holding[]?
          | {k: (.semaphore | split("/") | .[-2:] | join("/")), n: ((.holders // []) | length)}]}]
      | {waiting: (map(select(.run)) | length), vm_waiting: (map(.vm_waiting) | add // 0),
         vm_held: (map(.vm_held) | add // 0),
         holders: ([.[].holds[]?] | group_by(.k) | map({key: .[0].k, value: (map(.n) | add)}) | from_entries),
         status: ([.[].seen[]?] | group_by(.k) | map({key: .[0].k, value: (map(.n) | max)}) | from_entries)}'
}
# repo-ci runs are named ci-<repo>-<commit>, and their vm runs
# the same plus -vm; this sweep's own pod (ci-janitor-...)
# doesn't count.
busy() { kube "$api/api/v1/namespaces/$(CI_NAMESPACE)/pods?labelSelector=workflows.argoproj.io/workflow&fieldSelector=status.phase%21%3DSucceeded,status.phase%21%3DFailed" \
  | jq '[.items[] | select(.metadata.labels["workflows.argoproj.io/workflow"]
      | startswith("ci-") and (startswith("ci-janitor-") | not))
      | select(.status.phase == "Running" or .status.phase == "Pending")] | length'; }
# The controller's own view of its locks. Argo Workflows 3.7 exports no lock
# metric (there is no locks_held series; checked 29 Oct, v3.7.18), so the view
# is read from the runs: a run that waits for a lock records the controller's
# count in its message ("Waiting for argo-ci/ConfigMap/ci-limits/vm lock. Lock
# status: 0/1", free/size), locks() collects it as .status.
# ghosts <locks json>: ci-limits locks the controller holds more of than the
# runs record, while runs wait. Only ci-limits/ keys are judged, so a lock_name
# format this doesn't know names nothing.
ghosts() {
  [ "$(printf '%s' "$1" | jq '.waiting + .vm_waiting')" -gt 0 ] || return 0
  printf '%s' "$1" | jq -r '.holders as $h | (.status // {}) | to_entries[]
      | select(.key | startswith("ci-limits/")) | select(.value > ($h[.key] // 0))
      | "ghost lock \(.key): the controller holds \(.value), the runs hold \($h[.key] // 0)"' | head -1
}
# The vm lock's size; if it can't be read, the vm lock isn't judged.
# (The address is set apart: kustomize can't fill a value in
# inside $(...).)
limits_url="$api/api/v1/namespaces/$(CI_NAMESPACE)/configmaps/ci-limits"
limits=$(kube_obj "$limits_url" | jq -c '.data // {}') || limits="{}"
vm_limit=$(printf '%s' "$limits" | jq -r '.vm // empty')
# Wedged: runs wait for a lock and no CI pod runs, or runs wait
# for a VM while the runs hold fewer vm slots than the lock has
# (the controller counts one that no run holds). A slot changes
# hands between two steps, so it is looked at twice.
wedged() {
  l=$(locks) || return 0
  [ -n "$l" ] || return 0
  waiting=$(printf '%s' "$l" | jq .waiting)
  vm_waiting=$(printf '%s' "$l" | jq .vm_waiting)
  vm_held=$(printf '%s' "$l" | jq .vm_held)
  echo "lock: $waiting runs and $vm_waiting vm waits over $WEDGE_AFTER minutes; runs hold $vm_held of ${vm_limit:-?} vm slots" >&2
  if [ "$waiting" -gt 0 ] && [ "$(busy)" -eq 0 ]; then
    echo "$waiting runs wait for a slot or a VM and no CI pod is running"
  elif [ "$vm_waiting" -gt 0 ] && [ -n "$vm_limit" ] && [ "$vm_held" -lt "$vm_limit" ]; then
    echo "$vm_waiting wait for a VM and runs hold $vm_held of $vm_limit vm slots"
  else
    ghosts "$l"
  fi
}
why=$(wedged)
if [ -n "$why" ]; then sleep 60; why=$(wedged); fi
if [ -n "$why" ]; then
  dep="$api/apis/apps/v1/namespaces/$(WORKFLOWS_NAMESPACE)/deployments/$(WORKFLOWS_CONTROLLER)"
  # kubectl rollout restart writes local time with an offset
  # (2026-10-15T12:01:43+01:00), which fromdate refuses; one it
  # still can't read counts as long ago, and the restart below
  # writes it in UTC.
  last=$(kube_obj "$dep" | jq -r '.spec.template.metadata.annotations["kubectl.kubernetes.io/restartedAt"]
    | if . then ([try (sub("\\.[0-9]+"; "")
        | capture("^(?<t>[0-9-]{10}T[0-9:]{8})(?<z>Z|(?<s>[+-])(?<h>[0-9]{2}):?(?<m>[0-9]{2}))$")
        | (.t + "Z" | fromdate) - (if .z == "Z" then 0
            else (if .s == "-" then -1 else 1 end) * ((.h | tonumber) * 3600 + (.m | tonumber) * 60) end))
        ] | .[0] // 0) else 0 end')
  if [ $((now - last)) -lt 3600 ]; then
    echo "lock looks wedged ($why), but the controller was restarted $(((now - last) / 60)) minutes ago; leaving it"
  else
    patch "restart the workflow controller: $why" \
      "{\"spec\":{\"template\":{\"metadata\":{\"annotations\":{\"kubectl.kubernetes.io/restartedAt\":\"$(date -u +%Y-%m-%dT%H:%M:%SZ)\"}}}}}" "$dep"
  fi
fi
