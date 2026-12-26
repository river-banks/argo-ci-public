set -eu
# The deadline counts from the pod's start.
poll_start=$(date +%s)
# Phase seconds (#893): phase_end NAME writes the seconds since the
# last phase ended to /tmp/phase-NAME, for ci_poller_phase_seconds. A
# phase the poll never reaches keeps its output's default "none", so
# it is not sampled.
phase_t=$poll_start
# Time to Notice's bound (#894): a first record of a push older than
# a day is an old head, not a slow notice.
NOTICE_MAX_SECONDS=86400
phase_end() { _now=$(date +%s); echo $(( _now - phase_t )) >"/tmp/phase-$1"; phase_t=$_now; }
# Health signals (#476): every call to GitHub, the token mint and
# the Kubernetes API is noted by dep-reason.sh, whatever the
# poll does next, and written out as the step ends.
. /ci-scripts/dep-reason.sh
trap 'dep_dump >/tmp/deps; gh_calls_left >/tmp/calls-left' EXIT
. /ci-scripts/github.sh
# The poll's own clock for GitHub (#54): the pod is killed at 400 s, so
# past 320 s no call is made and no wait ends later, whatever step asks,
# and write_back has its time. An installation whose hourly calls are used
# up is not waited for (gh_empty in github.sh): on 25 Dec 2026 two waits
# of 60 s for each call to one held back the other's new commits 11 minutes.
GH_DEADLINE=$((poll_start + 320))
gh_calls_start
# A poll has about a minute, so a GitHub call that has sent nothing
# for 10 s gives up (not after github.sh's 60) and is asked once
# more (curl retries a timeout, 429 and 5xx). After #827 step 3
# the slow polls each lost 11-35 s to one stalled read of a repo
# with 0 or 1 PRs (25 Nov 2026), which the second ask answers in
# about a second. A big answer still arriving (a long PR list) is
# not cut off until 40 s. A repeated status post or token is harmless.
CURL_LIMITS="--connect-timeout 3 --speed-limit 1 --speed-time 10 --max-time 40 --retry 1 --retry-delay 1 --retry-max-time 25"
. /ci-scripts/record.sh
# The Run Record (ADR 0018). Events are sent from the code that
# decides each thing: a PR head started (Queued), a PR CI will not
# run (Not Offered), a run ended while waiting (Stopped). With
# record-send off nothing is sent and nothing below changes. A
# lost event never fails the poll; after the first one the rest
# of this poll sends none, so a service that is down costs one
# try, not one per PR.
seen_now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
rm -f "${RECORD_FAILURES_FILE:-/tmp/record-failures}" "${RECORD_FAILURES_FILE:-/tmp/record-failures}.log"
# One look at the Run Record before anything else (#1063): when it
# is down (29 Nov 2026: its database went with a node), this poll
# makes no Run Record call at all and still starts runs and posts
# Statuses. The answer is noted as the dependency run-record, so
# ArgoCIDependencyDown names it; the Run Record catches up from the
# next poll after it is back. Not Offered events go out on full
# passes only (#34), so a poll that meant to send and could not
# keeps no runs fingerprint in the poller cache (write_back,
# record_want): the next poll is full and sends them again.
record_want=
[ "${RECORD_SEND:-}" != 1 ] || record_want=1
if [ "${RECORD_SEND:-}" = 1 ] && [ -n "${RECORD_URL:-}" ]; then
  if ! dep_curl run-record --connect-timeout 3 --max-time 5 "${RECORD_URL%/}/healthz" >/dev/null; then
    RECORD_SEND=0
    echo "run-record: not answering at ${RECORD_URL%/}/healthz; this poll posts checks without it" >&2
  fi
fi
# record_on: whether to send to the Run Record. A lost event in a
# pool job (record_failed) stops this shell sending too: a job
# can't set RECORD_SEND here, but it leaves the count behind.
record_on() {
  [ "${RECORD_SEND:-}" = 1 ] || return 1
  case "$(cat "${RECORD_FAILURES_FILE:-/tmp/record-failures}" 2>/dev/null || echo 0)" in
    0) return 0 ;;
    *) RECORD_SEND=0; return 1 ;;
  esac
}
# record_failed (record.sh) in this poll: a line per lost event,
# and the count is the lines. Pool jobs side by side would each
# read the same count and write it back one up; a line each
# loses none (the loop counts again once they end).
record_failed() {
  _rf=${RECORD_FAILURES_FILE:-/tmp/record-failures}
  echo "$2" >>"$_rf.log" 2>/dev/null || true
  wc -l <"$_rf.log" 2>/dev/null | tr -d ' ' >"$_rf" 2>/dev/null || true
  echo "run-record: $1 ($2 not recorded)" >&2
}
run_of() { printf 'ci-%s-%s' "$(printf '%s' "$1" | tr 'A-Z/_.' 'a-z---')" "$(printf '%s' "$2" | cut -c1-12)"; }
# statuses_of REPO SHA: CI's argo-ci/ Statuses on SHA (ci_statuses,
# for $who), cut to the fields the poll reads. GitHub's each carry
# about a kilobyte of links, and the list is handed to jq as an
# argument: past 128 KiB jq refused it ("Argument list too long",
# #827), and the commit was never looked at.
statuses_of() {
  ci_statuses "$1" "$2" "$who" \
    | jq -c 'map({id, context, state, description, created_at, creator: {login: .creator.login}})'
}
# flaky_seen: of the Statuses on stdin, what flaky_update reads:
# every final one, and the newest of each Check whatever it is.
# A Check's many "Running" posts don't count, and kept the list
# over 128 KiB on its own.
flaky_seen() {
  jq -c 'group_by(.context) | map(max_by(.id) as $l | map(select(.state != "pending" or .id == $l.id))) | add // []'
}
# precord TYPE REPO PR HEAD RUN ATTEMPT field=value ...
precord() {
  record_on || return 0
  _t=$1 _r=$2 _p=$3 _h=$4 _run=$5 _a=$6
  shift 6
  record_event "$_t" repo="$_r" pr="$_p" head="$_h" run="$_run" attempt="$_a" seen="$seen_now" "$@"
  case "$(cat "${RECORD_FAILURES_FILE:-/tmp/record-failures}" 2>/dev/null || echo 0)" in
    0) ;;
    *) RECORD_SEND=0; echo "run-record: not taking events; no more this poll" >&2 ;;
  esac
}
# notoffered REPO REASON TEXT: the "NUMBER HEAD" lines on stdin
# are pull requests CI will not run.
notoffered() {
  while read -r _n _h; do
    precord not_offered "$1" "$_n" "$_h" "$(run_of "$1" "$_h")" 1 check=all reason_code="$2" reason_text="$3"
  done
}
# queued_head REPO PR HEAD RUN ATTEMPT: a Queued event for each
# Check the poller can name before the run clones the repo (the
# _org ring and the repo's own), waiting for the poller to start
# it. The clone step adds the type Checks and drops the skipped.
# A ring Check the repo covers itself (pr_covered) is Skipped here.
# Each also carries the PR's plain title and blurb (the first line
# and paragraph of its body, after any attribution) and its Git
# title, so the head has them from the first moment it is seen.
queued_head() {
  record_on || return 0
  _qr=$1 _qp=$2 _qh=$3 _qrun=$4 _qa=$5
  _qpr=$(printf '%s' "$pulls" | jq -c --argjson n "$_qp" '[.[] | select(.number == $n)][0] // {}')
  # A list from the poller cache keeps no titles or bodies: read this PR.
  printf '%s' "$_qpr" | jq -e 'has("title")' >/dev/null \
    || _qpr=$(gh_api GET "/repos/$_qr/pulls/$_qp") || _qpr='{}'
  _qbody=$(printf '%s' "$_qpr" | jq -r '.body // ""')
  _qgit=$(printf '%s' "$_qpr" | jq -r '.title // ""' | cut -c1-512)
  _qtitle=$(printf '%s' "$_qbody" | pr_plain title | cut -c1-512)
  _qblurb=$(printf '%s' "$_qbody" | pr_plain blurb | cut -c1-4096)
  # In a subshell: ring_candidates sets repo, name, file and more.
  # A list of its own: starts' side work runs side by side (start_side).
  _ql=$(mktemp)
  (ring_candidates "$_qr" "") >"$_ql" 2>/dev/null || { rm -f "$_ql"; return 0; }
  while read -r _ring _file _name; do
    _lane=$(sed -n 's/^# argo-ci lane: *//p' "${CI_CHECKS:-/ci-checks}/$_file" | head -n 1 | tr -d ' ')
    # A ring Check that a Check of the repo itself covers on a
    # pull request is Skipped, not Queued (pr_covered), as setup does.
    if [ "$_ring" != repo ] && _qcov=$(pr_covered "$_qr" "$_file"); then
      set -- check="$_name" ring="$_ring" reason_code=covered_by_repo_check \
        reason_text="$(printf '%s' "$_qcov" | cut -c1-256)"
      _qt=skipped
    else
      set -- check="$_name" ring="$_ring" reason_code=poller_pending reason_text="waiting for the poller to start the run"
      _qt=queued
    fi
    [ -z "$_lane" ] || set -- "$@" lane="$_lane"
    set -- "$@" "title=$_qtitle" "blurb=$_qblurb" "git_title=$_qgit" "band=$(band_of "$_ring")" \
      "name=$(check_word "${CI_CHECKS:-/ci-checks}/$_file" name 128)" \
      "looks_for=$(check_word "${CI_CHECKS:-/ci-checks}/$_file" looks-for 512)" \
      "plain=$(check_word "${CI_CHECKS:-/ci-checks}/$_file" plain 2000)"
    precord "$_qt" "$_qr" "$_qp" "$_qh" "$_qrun" "$_qa" "$@"
  done <"$_ql"
  rm -f "$_ql"
}
# start_side REPO PR HEAD RUN ATTEMPT: what a PR head that starts
# tells the Run Record (queued_head) and GitHub (its check run).
# A Run Record failure in another job stops this one's events too
# (record_on), as precord would in series.
start_side() {
  queued_head "$@"
  post_check_run "$1" "$2" "$3"
}
# close_entries REPO PR HEAD CODE TEXT: a run that will never
# report ended, so the Entries it left Queued or Running on that
# head close as Stopped. The read is the Run Record's own API.
close_entries() {
  record_on || return 0
  _body=$(curl -sS -G --connect-timeout 3 --max-time "${RECORD_TIMEOUT:-5}" "${RECORD_URL%/}/v1/entries" \
    --data-urlencode "repo=$1" --data-urlencode "pr=$2" --data-urlencode "head=$3" 2>/dev/null) \
    || { record_failed "can't read the Entries of $1#$2" "$3"; RECORD_SEND=0; return 0; }
  # A list of its own: supersede ends older runs side by side.
  _cl=$(mktemp)
  printf '%s' "$_body" | jq -r '.entries[]? | select(.state == "Queued" or .state == "Running")
      | "\(.check) \(.run) \(.attempts[-1].attempt // 1)"' >"$_cl" 2>/dev/null || { rm -f "$_cl"; return 0; }
  while read -r _c _run _a; do
    precord stopped "$1" "$2" "$3" "$_run" "$_a" check="$_c" reason_code="$4" reason_text="$5"
  done <"$_cl"
  rm -f "$_cl"
}
sa=/var/run/secrets/kubernetes.io/serviceaccount
url="https://kubernetes.default.svc/apis/argoproj.io/v1alpha1/namespaces/$(cat "$sa/namespace")/workflows"
RUN_URL=$(ARGO_UI)/workflows/$(CI_NAMESPACE)
# kube: a call about one object, which may be gone or changed (a
# 404 or 409 still means the API server let us in). kube_list
# is the list of runs, where only a 2xx is the API server working.
kube() { DEP_OBJECT=1 dep_curl kubernetes-api --cacert "$sa/ca.crt" -H "Authorization: Bearer $(cat "$sa/token")" "$@"; }
kube_list() { DEP_OBJECT=0 dep_curl kubernetes-api --cacert "$sa/ca.crt" -H "Authorization: Bearer $(cat "$sa/token")" "$@"; }
# Names and labels only, not two days of run status. If the list
# fails, the poll fails: starting blind would bring back the retries.
runs=$(kube_list -H 'Accept: application/json;as=PartialObjectMetadataList;g=meta.k8s.io;v=v1' \
  "$url?labelSelector=app.kubernetes.io/part-of%3Dargo-ci")
runs=$(printf '%s' "$runs" | jq -c '[(.items // [])[].metadata | {name, resourceVersion, labels: (.labels // {}),
  created: (.creationTimestamp // ""),
  earlier: ((.annotations // {})["argo-ci/earlier-starts"] // ""),
  skip: ((.annotations // {})["argo-ci/janitor"] == "skip"),
  clear: ((.annotations // {})["argo-ci/clear"] != null),
  # ci-janitor terminated it after stopping it for an Urgent run
  # (janitor.sh, terminate_body): its Statuses are closed below.
  close: (((.annotations // {})["argo-ci/close-statuses"] // "") != ""
    and ((.annotations // {})["argo-ci/statuses-closed"] // "") == ""),
  # Why it was told to stop, as a code with no space (the loops
  # below split on spaces): argo-ci/stop-reason, set with the Stops
  # here, or ci-janitor preempted and janitor-stopped marks.
  why: ((.annotations // {}) as $a | $a["argo-ci/stop-reason"]
    // (if $a["argo-ci/preempted"] then "preempted"
        elif $a["argo-ci/janitor-stopped"] then "hung" else "queued" end))}]')
# The names of the runs, and of those not Failed or Errored (a
# run Argo refused is started again below), one a line for grep.
# Asked for every open PR head, jq over the whole run list each
# time cost the poll its CPU: 8-9 minutes, killed at its deadline
# before it printed what to start (29 Oct 2026).
run_names=$(printf '%s' "$runs" | jq -r '.[].name')
# Start bound (#1069): at most run-starts-per-hour runs per repo
# made in any hour (ci-limits, limits.yaml; 0, empty or not a
# number: no bound). The quota and the slots bound pods at once,
# not pods per hour: a burst of failing runs from one repo made
# hundreds of pods an hour on one worker until its kubelet stopped
# answering (the Overlay's limits.yaml has the numbers). Counted from the
# runs' own creation times (a ci-rerun re-run makes its run anew,
# so it counts too), plus this poll's starts. A commit held back
# gets no status and no run, so a later poll, once the hour has
# room, starts it as usual: nothing is lost, CI only slows down.
# Runs are kept 2 hours after success and a day after failure
# (repo-ci.yaml), so the last hour's are all in this list.
START_CAP=$(cat /ci-limits/run-starts-per-hour 2>/dev/null || true)
case "$START_CAP" in "" | *[!0-9]*) START_CAP=0 ;; esac
# A ci-rerun re-run takes its old run's name and carries the old
# starts in argo-ci/earlier-starts (rerun.yaml): one line a start.
recent_names=$(printf '%s' "$runs" | jq -r --argjson now "$(date +%s)" '.[]
  | .name as $n | (if .created != "" then [.created | fromdate] else [] end)
    + [.earlier | split(" ")[] | tonumber?]
  | .[] | select($now - . < 3600) | $n')
live_names=$(printf '%s' "$runs" | jq -r '.[]
  | select((.labels["workflows.argoproj.io/phase"] // "") | IN("Failed", "Error") | not) | .name')
# Finished runs of a commit the cluster took over from the direct
# route's pull host (labelled at start): their heads are read while
# the run is kept, for the late put-back below (finding F3).
taken_names=$(printf '%s' "$runs" | jq -r '.[]
  | select(.labels["workflows.argoproj.io/completed"] == "true" and .labels["argo-ci/takeover"] == "1") | .name')
# Finished runs of only the Checks a direct-route commit's pull host
# left to the cluster (route_subset; labelled at start): their
# heads are read while the run is kept, so a rerun on the pull host
# or a claim gone stale gets the right run (docs/direct-route.md).
subset_names=$(printf '%s' "$runs" | jq -r '.[]
  | select(.labels["workflows.argoproj.io/completed"] == "true" and .labels["argo-ci/subset"] == "1") | .name')
# The parents of unfinished vm runs (repo-ci-vm.yaml): their commit
# still has a run of its own, so it is not lost (head reconcile).
vm_open=$(printf '%s' "$runs" | jq -r '.[]
  | select(.labels["workflows.argoproj.io/completed"] != "true") | .labels["argo-ci/parent"] // empty')
# The runs' fingerprint (#34): each run's name, phase and the marks
# this poll acts on. The poller cache keeps the last full pass's
# (its "_runs" key), so an idle poll (below) knows no run has
# changed since then.
runs_fp=$(printf '%s' "$runs" | jq -c 'map([.name, (.labels["workflows.argoproj.io/phase"] // ""),
    (.labels["workflows.argoproj.io/completed"] // ""), (.labels["argo-ci/stopped"] // ""),
    (.labels["argo-ci/head"] // ""), (.labels["argo-ci/parent"] // ""), .skip, .clear, .close, .why]) | sort' \
  | sha1sum | cut -c1-40)
# Runs ci-janitor marked argo-ci/clear while still queued, or
# terminated with argo-ci/close-statuses: the cleanup below has
# work, so no poll is idle while there are any.
cleanup_due=$(printf '%s' "$runs" | jq -r 'any(.[]; (.skip | not) and (
    (.clear and .labels["workflows.argoproj.io/completed"] != "true"
      and (.labels["workflows.argoproj.io/phase"] // "Pending") == "Pending")
    or (.close and .labels["workflows.argoproj.io/completed"] == "true")))')
# The poll must print its list before the deadline, so the work
# that can wait for the next poll stops at a time limit:
# over N is true once N seconds have passed.
over() { [ $(( $(date +%s) - poll_start )) -ge "$1" ]; }
# raise_fast: a PR given the label $FAST_LABEL after its run was
# made. run_priority reads the label only when a run starts, so
# raise $name and its vm run, if still unfinished and not marked
# argo-ci/janitor=skip, to Urgent ($TIER_URGENT, in any watched
# repo). Argo re-reads a waiting run's priority; at Urgent,
# ci-janitor then makes room.
# The head's fast column (heads_table, below) says whether its PR
# has the label.
raise_fast() {
  [ "$f_fast" = 1 ] || return 0
  raise_runs "$TIER_URGENT" "its PR has $FAST_LABEL"
}
# clear_waiting OLD RV WHY LINK [REPO]: delete the run OLD, which
# waits for a slot or a VM Slot and holds no lock, after ending
# its Statuses the way its exit handler would have ("stopped",
# which is "error" on GitHub): Argo 3.7 leaves a Stopped waiting
# run in place for 24 hours, keeping its place in the Backlog,
# and a deleted run has no exit handler. The run says which
# repo and commit (its arguments; REPO if it names none). A run
# made for a parent (a vm run) ends the pending Statuses of its
# own checks, listed in its arguments; any other, those that
# link to it. Then argo-ci/all. LINK is where they point. The
# run is read again first and left alone if it has moved on
# since the list (RV differs: it took a slot, and its exit
# handler will report); the delete carries RV too, so one that
# moves in the last instant is not deleted (a Status posted then
# is replaced by its exit handler's). Either way it returns 1
# and the next poll finds it running. Any failure returns 1 with
# the run left for the next poll. A deleted run is counted for
# the Stopped Outcome (/tmp/stopped.jsonl, one per run; a run
# that never cloned has no Check names, so the Check is "all").
clear_waiting() {
  c_old=$1 c_rv=$2 c_why=$3 c_link=$4
  c_now=$(kube "$url/$c_old") || { echo "couldn't read $c_old" >&2; return 1; }
  printf '%s' "$c_now" | jq -e --arg rv "$c_rv" '.metadata.resourceVersion == $rv' >/dev/null \
    || { echo "$c_old has changed since the list; next poll" >&2; return 1; }
  c_arg() { printf '%s' "$c_now" | jq -r --arg n "$1" '[.spec.arguments.parameters[]? | select(.name == $n) | .value][0] // empty'; }
  c_repo=$(c_arg repo); [ -n "$c_repo" ] || c_repo=${5:-}
  c_sha=$(c_arg sha)
  c_parent=$(printf '%s' "$c_now" | jq -r '.metadata.labels["argo-ci/parent"] // empty')
  case "$(c_arg ref)" in pull/*) c_branch=pr ;; "") c_branch=pr ;; *) c_branch=default ;; esac
  if [ -n "$c_repo" ] && [ -n "$c_sha" ]; then
    if [ "$c_repo" != "$tok_repo" ]; then
      TOKEN=$(installation_token "$c_repo") && me=$(ci_login) && [ -n "$me" ] \
        || { echo "couldn't get a token for $c_repo to end $c_old" >&2; return 1; }
      tok_repo=$c_repo
    fi
    c_msg=$(printf 'Stopped before it finished (%s)' "$c_why" | cut -c1-140)
    if [ -n "$c_parent" ]; then
      c_checks=$(printf '%s' "$c_now" | jq -c '[.spec.arguments.parameters[]? | select(.name == "checks") | .value
          | try fromjson catch [] | .[]? | .name? | strings | "argo-ci/" + .]')
      c_sel='.state == "pending" and (.context | IN($checks[]))'
    else
      c_checks='[]'
      c_sel='.state == "pending" and .context != "argo-ci/all" and ((.target_url // "") | test("/" + $old + "([?#]|$)"))'
    fi
    c_open=$(ci_statuses "$c_repo" "$c_sha" "$me" \
      | jq -r --argjson checks "$c_checks" --arg old "$c_old" "sort_by(-.id) | unique_by(.context) | .[] | select($c_sel) | .context") \
      || { echo "couldn't read $c_old's statuses" >&2; return 1; }
    for c in $c_open; do
      TARGET_URL=$c_link set_status "$c_repo" "$c_sha" error "$c" "$(printf 'Did not finish. %s' "$c_msg" | cut -c1-140)" >&2 \
        || { echo "couldn't end $c of $c_old" >&2; return 1; }
    done
    TARGET_URL=$c_link set_status "$c_repo" "$c_sha" error argo-ci/all "$c_msg" >&2 \
      || { echo "couldn't end argo-ci/all of $c_old" >&2; return 1; }
  fi
  kube -X DELETE -H "Content-Type: application/json" \
    -d "$(jq -nc --arg rv "$c_rv" '{preconditions: {resourceVersion: $rv}}')" "$url/$c_old" >/dev/null \
    || return 1
  # A deleted run has no exit handler to say its Checks stopped.
  case "$(c_arg ref)" in
    pull/[0-9]*)
      case "$c_why" in
        "newer commit") c_code=newer_commit ;;
        "PR closed"*) c_code=pr_closed ;;
        "stopped for an Urgent run") c_code=preempted ;;
        *) c_code=hung ;;
      esac
      [ -n "$c_repo" ] && [ -n "$c_sha" ] \
        && close_entries "$c_repo" "$(c_arg ref | sed 's|^pull/||')" "$c_sha" "$c_code" \
          "$(printf 'Stopped before it finished (%s)' "$c_why" | cut -c1-200)" \
        && post_check_run "$c_repo" "$(c_arg ref | sed 's|^pull/||')" "$c_sha" ;;
  esac
  jq -nc --arg repo "${c_repo:-unknown}" --arg lane "$([ -n "$c_parent" ] && echo vm || echo plain)" --arg branch "$c_branch" \
    '{repo: $repo, lane: $lane, branch: $branch}' >>/tmp/stopped.jsonl
}
# close_terminated OLD WHY: end the Statuses run OLD left pending
# when ci-janitor terminated it (argo-ci/close-statuses), which
# runs no exit handler: its Checks still pending (for a vm run,
# those it owns or that link to it, such as "Waiting for the
# Sandbox Lane") and argo-ci/all, as error "Stopped before it
# finished (WHY)", as clear_waiting does. A parent run marked by
# ci-janitor as it deleted the parent's preempted vm run (#1123,
# janitor.sh hand_over) goes the same way: with its vm run gone,
# its own pending Statuses and those linked to the lost vm run
# (argo-ci/vm-lost, its uid) are closed. Unlike that, the run
# has ended and is kept: ci-rerun reads its argo-ci/preempted to
# re-run the commit, and deletes it then. Only once the run is
# finished; argo-ci/all only while still pending and not a
# re-run's. Then the run is marked argo-ci/statuses-closed, so
# this is done once; a failure leaves it for the next poll, and
# doing it again changes nothing (only pending Statuses are set).
close_terminated() {
  t_old=$1 t_why=$2
  t_now=$(kube "$url/$t_old") || { echo "couldn't read $t_old" >&2; return 1; }
  printf '%s' "$t_now" | jq -e '.metadata.labels["workflows.argoproj.io/completed"] == "true"
      and ((.metadata.annotations // {})["argo-ci/close-statuses"] // "") != ""
      and ((.metadata.annotations // {})["argo-ci/statuses-closed"] // "") == ""' >/dev/null || return 1
  # The same commit's other run may still be running (ci-janitor
  # stops one run at a time): a vm run's parent, or a parent's vm
  # run. It may still post, so wait until it has ended or is
  # gone (not found now, nor in this poll's list).
  t_parent=$(printf '%s' "$t_now" | jq -r '.metadata.labels["argo-ci/parent"] // empty')
  t_other=${t_parent:-$t_old-vm}
  if t_onow=$(kube -H 'Accept: application/json;as=PartialObjectMetadata;g=meta.k8s.io;v=v1' "$url/$t_other" 2>/dev/null); then
    printf '%s' "$t_onow" | jq -e '.metadata.labels["workflows.argoproj.io/completed"] == "true"' >/dev/null \
      || { echo "$t_old: $t_other has not ended; next poll" >&2; return 1; }
  elif printf '%s\n' "$run_names" | grep -qxF "$t_other"; then
    echo "couldn't read $t_other, beside $t_old; next poll" >&2; return 1
  fi
  t_uid=$(printf '%s' "$t_now" | jq -r '.metadata.uid // ""')
  t_rv=$(printf '%s' "$t_now" | jq -r '.metadata.resourceVersion // ""')
  t_arg() { printf '%s' "$t_now" | jq -r --arg n "$1" '[.spec.arguments.parameters[]? | select(.name == $n) | .value][0] // empty'; }
  t_repo=$(t_arg repo) t_sha=$(t_arg sha)
  if [ -n "$t_repo" ] && [ -n "$t_sha" ]; then
    if [ "$t_repo" != "$tok_repo" ]; then
      TOKEN=$(installation_token "$t_repo") && me=$(ci_login) && [ -n "$me" ] \
        || { echo "couldn't get a token for $t_repo to close $t_old" >&2; return 1; }
      tok_repo=$t_repo
    fi
    t_msg=$(printf 'Stopped before it finished (%s)' "$t_why" | cut -c1-140)
    t_checks=$(printf '%s' "$t_now" | jq -c '[.spec.arguments.parameters[]?
        | select(.name == "checks" or .name == "sandbox" or .name == "publish") | .value
        | try fromjson catch [] | .[]? | .name? | strings | "argo-ci/" + .]')
    t_st=$(ci_statuses "$t_repo" "$t_sha" "$me") || { echo "couldn't read $t_old's statuses" >&2; return 1; }
    # A parent run whose preempted vm run ci-janitor deleted
    # (#1123) carries that vm run's uid (argo-ci/vm-lost): the
    # Statuses linked to it are closed too.
    t_vm=$(printf '%s' "$t_now" | jq -r '(.metadata.annotations // {})["argo-ci/vm-lost"] // ""')
    # Not a Status of a newer run of the same name (a re-run
    # made since the read): its link names another uid.
    t_open=$(printf '%s' "$t_st" | jq -r --argjson checks "$t_checks" --arg old "$t_old" --arg uid "$t_uid" --arg vm "$t_vm" 'sort_by(-.id) | unique_by(.context) | .[]
        | def linked($run; $id): (.target_url // "") as $t
            | ($t | test("/" + $run + "([?#]|$)")) and (($t | capture("[?&]uid=(?<u>[^&#]+)") // {u: $id}) | .u == $id);
        select(.state == "pending" and .context != "argo-ci/all"
          and ((((.context | IN($checks[])) or ((.target_url // "") | test("/" + $old + "([?#]|$)")))
              and ((.target_url // "") | capture("[?&]uid=(?<u>[^&#]+)") // {u: $uid} | .u == $uid))
            or ($vm != "" and linked($old + "-vm"; $vm))))
        | .context')
    for c in $t_open; do
      TARGET_URL=$RUN_URL/$t_old set_status "$t_repo" "$t_sha" error "$c" "$(printf 'Did not finish. %s' "$t_msg" | cut -c1-140)" >&2 \
        || { echo "couldn't end $c of $t_old" >&2; return 1; }
    done
    if printf '%s' "$t_st" | jq -e '[.[] | select(.context == "argo-ci/all")] | max_by(.id) // {}
        | .state == "pending" and ((.description // "") | (startswith("Re-run") or IN("Queued", "Queued again: its run was lost")) | not)' >/dev/null \
      && kube "$url/$t_old" 2>/dev/null | jq -e --arg uid "$t_uid" '.metadata.uid == $uid' >/dev/null; then
      # Read again just before: a ci-rerun re-run of the commit
      # deletes this run first, so it is still here only while
      # no re-run has taken argo-ci/all.
      TARGET_URL=$RUN_URL/$t_old set_status "$t_repo" "$t_sha" error argo-ci/all "$t_msg" >&2 \
        || { echo "couldn't end argo-ci/all of $t_old" >&2; return 1; }
    fi
    case "$(t_arg ref)" in
      pull/[0-9]*)
        close_entries "$t_repo" "$(t_arg ref | sed 's|^pull/||')" "$t_sha" preempted \
          "$(printf 'Stopped before it finished (%s)' "$t_why" | cut -c1-200)" \
          && post_check_run "$t_repo" "$(t_arg ref | sed 's|^pull/||')" "$t_sha" ;;
    esac
  fi
  kube -X PATCH -H "Content-Type: application/merge-patch+json" \
    -d "$(jq -nc --arg t "$(date +%s)" --arg uid "$t_uid" --arg rv "$t_rv" \
      '{metadata: ({annotations: {"argo-ci/statuses-closed": $t}}
        + (if $uid != "" then {uid: $uid} else {} end) + (if $rv != "" then {resourceVersion: $rv} else {} end))}')" \
    "$url/$t_old" >/dev/null || { echo "couldn't mark $t_old closed; next poll" >&2; return 1; }
}
# supersede: deal with the older unfinished runs of this PR or
# branch ($key) now that $name is queued or exists. A run still
# waiting for a slot is ended and deleted (clear_waiting): Argo
# only acts on Stop once a run holds a slot, so a stopped run
# still waits in the queue ahead of newer ones. A run that
# holds one is stopped, and its exit handler reports. The
# delete's resourceVersion precondition makes it fail if the
# run has moved on since the list (taken a slot), and then it is
# stopped. argo-ci/stopped marks a run already told to stop, so
# it isn't patched again every poll; only its delete is retried.
# $name's own vm run (argo-ci/parent) is the same commit, so it
# is left alone.
# The default branch goes the same way as a PR. Until 16 Oct 2026
# its started runs and every vm run were kept, and its newest
# commit waited for them, so every commit got all its checks;
# but each merge added a vm run to the queue, and with PR runs
# ahead of them they waited for hours while main's newest
# commit showed no status at all.
# The older runs are ended in the pool (side_run), beside the loop:
# one cleared run is several GitHub and Run Record writes, and the
# loop waited for them before its next head (#827, 24 Nov 2026).
# One job ends them all, one after another: two older runs can be
# on the same head, and side by side both would post its check
# run. The loop waits for them all before it ends.
# run_wf NAME KEY SHA PUSHED TAKEOVER PRIORITY REPO REF ATTEMPT ONLY: the
# Workflow the start template below makes, as JSON, for find to
# make itself (#1265). tests/argo_ci_poller keeps the two equal.
run_wf() {
  jq -nc --arg name "$1" --arg key "$2" --arg sha "$3" --arg pushed "$4" --arg takeover "$5" \
    --argjson spec "$(run_tier_spec "$6")" --arg repo "$7" --arg ref "$8" --arg attempt "$9" --arg only "${10}" \
    --arg ns "$(CI_NAMESPACE)" '{
    apiVersion: "argoproj.io/v1alpha1", kind: "Workflow",
    metadata: {name: $name, namespace: $ns, labels: {
      "app.kubernetes.io/part-of": "argo-ci", "argo-ci/head": $key, "argo-ci/sha": $sha,
      "argo-ci/pushed-at": $pushed, "argo-ci/takeover": $takeover,
      "argo-ci/subset": (if $only != "" then "1" else "" end)}},
    spec: ($spec + {
      workflowTemplateRef: {name: "repo-ci"},
      arguments: {parameters: [
        {name: "repo", value: $repo}, {name: "sha", value: $sha}, {name: "ref", value: $ref},
        {name: "head", value: $key}, {name: "attempt", value: $attempt},
        {name: "only", value: $only}]}})}'
}
# The older runs are the head's olds column (heads_table, below):
# each unfinished run under $key but $name and $name's vm run, as
# [{name, rv, queued, stopped}], or "-" for none. Worked out once a
# repo, not with a jq over every run for each head (#34).
# With no olds (supersede called by itself, as the property tests
# in tests/argo_ci_properties do), they are worked out from $runs,
# $key and $name by the same rule.
supersede() {
  [ -n "${olds:-}" ] || olds=$(printf '%s' "$runs" | jq -c --arg k "$key" --arg n "$name" '[.[]
      | select(.labels["argo-ci/head"] == $k and .name != $n
        and .labels["argo-ci/parent"] != $n
        and .labels["workflows.argoproj.io/completed"] != "true")
      | {name, rv: (.resourceVersion // "null"),
         queued: ((.labels["workflows.argoproj.io/phase"] // "Pending") == "Pending"),
         stopped: (.labels["argo-ci/stopped"] != null)}
      | select(.queued or (.stopped | not))] | if . == [] then "-" else tojson end' -r)
  [ "$olds" = - ] || side_run supersede_all "$olds"
}
supersede_all() {
  for o in $(printf '%s' "$1" | jq -c '.[]'); do
    supersede_one "$o"
  done
}
# supersede_one RUN: end the older run RUN ({name, rv, queued,
# stopped}) for $name.
# A run still queued whose delete failed (it changed since the
# list: Argo rewrites a waiting run's status) is read again and,
# still queued, cleared with its new resourceVersion. If that
# fails too it is stopped like a started one, and the Stop says
# why (argo-ci/stop-reason), so ci-janitor's argo-ci/clear ends it
# as superseded, never as hung (#1052: runs that only
# waited for a slot were ended "cleared as hung", 29 Nov 2026).
supersede_one() {
  old=$(printf '%s' "$1" | jq -r .name)
  if [ "$(printf '%s' "$1" | jq .queued)" = true ]; then
    if clear_waiting "$old" "$(printf '%s' "$1" | jq -r .rv)" "newer commit" "$RUN_URL/$name" "$repo"; then
      echo "deleted $old: still queued, $name is newer" >&2
      return 0
    fi
    _now=$(kube "$url/$old" 2>/dev/null) || _now=
    if [ -n "$_now" ] && printf '%s' "$_now" | jq -e '(.status.phase // "Pending") == "Pending"
        and .metadata.labels["workflows.argoproj.io/completed"] != "true"' >/dev/null \
      && clear_waiting "$old" "$(printf '%s' "$_now" | jq -r .metadata.resourceVersion)" "newer commit" "$RUN_URL/$name" "$repo"; then
      echo "deleted $old: still queued, $name is newer (second try)" >&2
      return 0
    fi
  fi
  [ "$(printf '%s' "$1" | jq .stopped)" = false ] || return 0
  kube -X PATCH -H "Content-Type: application/merge-patch+json" \
    -d '{"metadata":{"labels":{"argo-ci/stopped":"true"},"annotations":{"argo-ci/stop-reason":"newer-commit"}},"spec":{"shutdown":"Stop"}}' \
    "$url/$old" >/dev/null || { echo "couldn't stop $old" >&2; return 0; }
  echo "stopped $old: $name is newer" >&2
}
pf=$(mktemp -d)
pf_dir() { printf '%s/%s' "$pf" "$(printf '%s' "$1" | tr / _)"; }
# The poller cache (poller-cache.yaml): one key per repo,
# owner.name, holding GitHub's last answers to the repo's own
# reads, cut to what a poll reads, each with its ETag:
#   {"repo":    {"etag": "", "body": {"default_branch": B}},
#    "pulls":   {"etag": E, "body": [{number, updated_at,
#                 labels (the Urgent one only), head: {sha,
#                 repo: {full_name}}}],
#                row, read, moved: what the repo list said when it was
#                last read, when that was, and when the row last
#                changed (pulls_due in github.sh)},
#    "commit":  {"etag": E, "body": {sha, commit: {committer: {date}}},
#                row, moved: the "BRANCH PUSHED" of the repo list it was
#                read under, and when that last changed; or, for a repo
#                with no commit, {"empty": true, row, moved}},
#    "history": {"etag": "", "body": [the same, newest first]},
#    "stale":   [the PRs pr_stale has named, by number],
#    "final":   [the heads, by sha, whose argo-ci/all was final
#                when last read and that had no run since],
#    "phfinal": [{sha, updated, read}: the heads the pull host
#                summed up (direct route), with their PR's
#                updated_at ("" for a branch head) and when they
#                were last read],
#    "settled": {sha: when its latest run began, for each of those heads
#                whose argo-ci/all passed or failed: ci-rerun leaves it
#                unread while its PR has no newer update}}
# Read once here, a file per repo, and written back after the
# loop. If it can't be read, every read is made in full and
# nothing is written.
cache_url="https://kubernetes.default.svc/api/v1/namespaces/$(cat "$sa/namespace")/configmaps/ci-poller-cache"
mkdir "$pf/cache"
pf_cache() { printf '%s/cache/%s' "$pf" "$(printf '%s' "$1" | tr / .)"; }
cache_old=$(kube "$cache_url" | jq -ce 'select(.metadata.name == "ci-poller-cache") | .data // {}') \
  || { cache_old=; echo "poller cache: can't read ci-poller-cache; every read is in full this poll" >&2; }
[ -z "$cache_old" ] || printf '%s' "$cache_old" | jq -r 'to_entries[] | "\(.key) \(.value)"' \
  | while read -r k v; do printf '%s' "$v" >"$pf/cache/$k"; done
# The repos each installation last listed ("_repos": visible_repos's lines
# in github.sh), for one whose list can't be read this time.
[ ! -s "$pf/cache/_repos" ] || jq -r '.[]' "$pf/cache/_repos" >"$GH_CALLS/repos" 2>/dev/null || rm -f "$GH_CALLS/repos"
# Every repo the CI App (or the stopgap token) can see that has
# Checks (watched_repos in scripts.yaml). Only branches inside
# them are checked; PRs from forks are not. If GitHub can't
# list them, or CI can see none, the poll fails rather than
# pass with nothing. A repo with Checks that CI can't see is
# named in this log; the repos it can see are polled, then the
# step "unwatched" fails the poll (outputs.parameters.unwatched).
echo false >/tmp/unwatched
: >/tmp/stopped.jsonl
# The repo TOKEN is for (clear_waiting may switch it).
tok_repo=
found=0
repos=$(watched_repos) || found=$?
case "$found" in
  0) ;;
  2) echo true >/tmp/unwatched ;;
  *) echo "can't find the Watched Repos" >&2; exit 1 ;;
esac
# Start at a different repo each poll, so a poll that runs out
# of time (below) doesn't always leave the same repos for last.
# The start moves one repo a poll: the time over the period of the
# Overlay's poller-schedule (POLLER_SCHEDULE: "*/N * * * *" is N
# minutes, anything else one), not over a minute, which with
# "*/2" and an even number of repos left half of them never first.
repos=$(printf '%s\n' $repos | awk -v t="$(date +%s)" -v s="${POLLER_SCHEDULE:-* * * * *}" \
  '{ r[NR] = $0 } END { p = 60; if (s ~ /^\*\/[0-9]+ /) { split(s, f, /[\/ ]/); if (f[2] > 0) p = 60 * f[2] }
      k = int(t / p); for (i = 0; i < NR; i++) print r[(i + k) % NR + 1] }')
# CI's own repos (ci_repo) first, then the rest in that order: the
# Config Repo has the most PRs and was last in 3 polls of 4, so
# a poll killed at its deadline (30 Oct 2026) never reached it.
repos=$({ for r in $repos; do ci_repo "$r" && echo "$r"; done
  for r in $repos; do ci_repo "$r" || echo "$r"; done; })
# Then those whose installation has no calls left: they are skipped
# (look_repo), and the others' new commits don't wait behind them.
repos=$({ for r in $repos; do gh_empty "/repos/$r/" || echo "$r"; done
  for r in $repos; do ! gh_empty "/repos/$r/" || echo "$r"; done; })
# The flaky list (flaky_update in scripts.yaml): read once, changed
# as each commit's statuses are read, written back after the loop.
# If it can't be read, it is left alone this poll.
flaky_url="https://kubernetes.default.svc/api/v1/namespaces/$(cat "$sa/namespace")/configmaps/ci-flaky"
# cm_write URL OLD NEW: merge-patch the ConfigMap at URL from data
# OLD to data NEW (files, each a JSON object of strings): NEW's
# keys, and null for OLD's dropped ones. Files, never arguments:
# past 128 KiB an argument is refused ("Argument list too long",
# #827), and the poller cache gets that big. Prints the answer.
cm_write() {
  jq -nc --slurpfile o "$2" --slurpfile n "$3" \
    '{data: ($n[0] + (($o[0] | keys) - ($n[0] | keys) | map({(.): null}) | add // {}))}' >"$pf/patch" \
    && kube -X PATCH -H "Content-Type: application/merge-patch+json" --data-binary @"$pf/patch" "$1"
}
flaky_old=$(kube "$flaky_url" | jq -c '(.data // {}) | map_values(try fromjson catch null) | with_entries(select(.value != null))') || flaky_old=
flaky_new=$flaky_old
# The direct route (docs/direct-route.md), only when the Overlay
# names its login: a pull host polls GitHub itself
# and claims a new head within a minute, so the cluster waits
# ROUTE_GRACE seconds (direct-route-grace-seconds, 120 by default)
# from its own first sighting of a commit with no argo-ci/ Status
# before it starts it: never from the commit's date, which a rebase
# or cherry-pick keeps old. The cluster only looks again on its next
# poll, 3 to 5 minutes on, so the pull host gets at least that
# long; at 300 a head the pull host left often waited two polls,
# 8 minutes before any run (#1265, 3 Dec 2026). The first sightings live in the
# ConfigMap ci-first-seen (first-seen.yaml), one key per commit,
# epoch seconds, read once here and written back after the loop. If
# it can't be read, no commit passes the grace this poll: it only
# delays the fallback, where guessing could run a commit twice.
seen_url="https://kubernetes.default.svc/api/v1/namespaces/$(cat "$sa/namespace")/configmaps/ci-first-seen"
seen_old= seen_new=
case "${DIRECT_ROUTE_GRACE:-}" in "" | *[!0-9]*) ROUTE_GRACE=120 ;; *) ROUTE_GRACE=$DIRECT_ROUTE_GRACE ;; esac
if [ -n "${DIRECT_ROUTE_LOGIN:-}" ]; then
  # kube answers a 404 too: only the ConfigMap itself counts.
  seen_old=$(kube "$seen_url" | jq -ce 'select(.metadata.name == "ci-first-seen")
      | (.data // {}) | with_entries(select(.value | test("^[0-9]+$")))') \
    || { seen_old=; echo "direct route: can't read ci-first-seen; no commit passes the grace this poll" >&2; }
  # Sightings older than a day are dropped: the commit has moved on.
  [ -z "$seen_old" ] || seen_new=$(printf '%s' "$seen_old" \
    | jq -c --argjson now "$(date +%s)" 'with_entries(select(($now - (.value | tonumber)) < 86400))')
fi
# Per repo the loop below needs GitHub's answers to a token, the
# default branch, the open PRs, the branch's head and history,
# who CI posts as, and the Statuses of each head with no run.
# One after another, about a second each, they made the poll
# longer than its cycle: 4m40s for 31 repos (4 Nov 2026), and
# with 53 repos a serial 1.4 s a repo even with nothing new
# (#827, 23 Nov 2026). So they are made up front, 12 at a time
# (pool_run below), into files: first each repo's own reads,
# then the Statuses of every repo's heads at once. The loop
# reads a file and makes the call itself only if there is none,
# so a repo whose
# prefetch failed behaves as before. Who CI posts as is the
# same for every repo.
# The last full pass's runs fingerprint ("_runs": no repo's key
# starts with "_").
runs_fp_old=$(cat "$pf/cache/_runs" 2>/dev/null) || runs_fp_old=
# When the last full pass ran ("_full", epoch seconds; #34 review
# of 176adf6d). A poll is idle only while it is under 10 minutes
# old: that bounds what the idle test cannot know about (a repo
# with no Checks, whose new PR is due a Not Offered event; a read
# that failed or was cut off by the time limit on the last full
# pass).
full_old=$(cat "$pf/cache/_full" 2>/dev/null) || full_old=
case "$full_old" in ''|*[!0-9]*) full_old=0 ;; esac
# How long a head the pull host summed up is passed unread
# ("phfinal" above): past it, or once its PR was updated, it is
# read again, so a rerun on the pull host that hands Checks to
# the cluster, or whose claim goes stale, is seen.
ph_final_ttl=300
# Every pull-host final this pass reads is cached with one read time
# (ph_read): the oldest one still held, else now. So they all fall
# due together, one full pass for them all every ph_final_ttl seconds
# (#34 spec review of f69c14d: each kept its own read time, so heads
# finished at different minutes each forced a full poll), also when
# only some repos' are read (#56). Their age is judged at one moment
# for every repo (ph_now), or some would fall due a poll late.
ph_now=$(date +%s)
ph_read=$(cat "$pf"/cache/[!_]* 2>/dev/null | jq -s --argjson now "$ph_now" --argjson ttl "$ph_final_ttl" '
  [.[] | objects | .phfinal[]?.read | numbers | select($now - . < $ttl)] | min // $now') || ph_read=$ph_now
# cached_read NAME PATH: GitHub's answer to PATH into $d/NAME,
# asked with the ETag the cache holds for NAME. A 304, nothing
# new, puts the cached answer there and marks $d/NAME.same. The
# answer's ETag goes to $d/NAME.etag. Anything else returns 1
# with the HTTP code in $d/NAME.code, and the loop makes the
# plain call (gh_api) itself. A 304 is a bonus, never what a saving
# rests on: GitHub's ETags change with the token, and each poll of
# the App mints new ones (#56), so every caller also compares.
cached_read() {
  ! gh_closed "$2" || { printf 'skipped' >"$d/$1.code"; return 1; }
  _e=$(jq -r --arg n "$1" '.[$n].etag // empty' "$cf" 2>/dev/null) || _e=
  _code=$(curl -sS $CURL_LIMITS -H "Authorization: Bearer $TOKEN" -H "Accept: application/vnd.github+json" \
    -H "X-GitHub-Api-Version: 2022-11-28" -H "If-None-Match:${_e:+ $_e}" \
    -D "$d/$1.h" -o "$d/$1.tmp" -w '%{http_code}' "$API$2") || _code=000
  printf '%s' "$_code" >"$d/$1.code"
  gh_note "$2" "$d/$1.h"
  case "$_code" in
    200) dep_seen github-api ok
      mv "$d/$1.tmp" "$d/$1"
      tr -d '\r' <"$d/$1.h" | awk 'tolower($1) == "etag:" { sub(/^[^:]*: */, ""); v = $0 } END { print v }' >"$d/$1.etag" ;;
    304) dep_seen github-api ok
      jq -c --arg n "$1" '.[$n].body' "$cf" >"$d/$1" && printf '%s' "$_e" >"$d/$1.etag" && : >"$d/$1.same" ;;
    409) dep_seen github-api ok; return 1 ;;
    *) return 1 ;;
  esac
}
# pulls_lite: the PR list on stdin, cut to what the cache keeps of it.
pulls_lite() {
  jq -c --arg fl "$FAST_LABEL" 'map({number, updated_at, labels: [.labels[]? | select(.name == $fl) | {name}],
    head: {sha: .head.sha, repo: {full_name: .head.repo.full_name}}})'
}
# read_pulls REPO ROW: its open PRs into $d/pulls, from the cache unless
# they can have changed (pulls_due), and $d/pulls.same if they have not:
# a full answer is compared, as its ETag changes with the token (#54:
# each poll mints new ones, so no list ever came back 304 and no poll was
# idle). $d/list is what the cache keeps beside them, and $d/list.new
# says an idle poll must write it: a move, or a list read for its age. A
# repo with nothing open (OPEN 0) needs no read for age: the next PR
# moves the row.
read_pulls() {
  _was=$(jq -r 'select(.pulls.body | type == "array") | .pulls | "\(.read // 0) \(.moved // 0) \(.row // "")"' "$cf" 2>/dev/null) || _was=
  read -r _read _moved _row <<LIST
$_was
LIST
  if [ -n "$_was" ]; then
    _max=300
    case "$2" in *" 0") [ "$(jq '.pulls.body | length' "$cf")" != 0 ] || _max=999999999 ;; esac
    if ! pulls_due "$2" "$_row" "$_read" "$_moved" "$_max"; then
      jq -c .pulls.body "$cf" >"$d/pulls" && jq -r '.pulls.etag // ""' "$cf" >"$d/pulls.etag" && : >"$d/pulls.same"
      return 0
    fi
  else
    _row= _read=0 moved=$(date +%s)
  fi
  cached_read pulls "/repos/$1/pulls?state=open&per_page=100" || return 1
  if ! [ -e "$d/pulls.same" ] && [ -n "$_was" ] && pulls_lite <"$d/pulls" >"$d/pulls.lite" \
      && jq -c .pulls.body "$cf" | cmp -s - "$d/pulls.lite"; then
    : >"$d/pulls.same"
  fi
  _now=$(date +%s)
  jq -nc --arg row "$2" --argjson read "$_now" --argjson moved "$moved" '{row: $row, read: $read, moved: $moved}' >"$d/list"
  if [ "$2" != "$_row" ] || [ $((_now - _read)) -ge 300 ]; then : >"$d/list.new"; fi
}
# read_commit REPO BRANCH ROW: its default branch's head into $d/commit,
# from the cache unless it can have changed: a push moves the repo list's
# pushed_at (#56). It is read for 5 minutes after a move all the same, as
# the PR list is, for an answer that lags the list. $d/commit.same says it
# is the cached one, $d/empty that the repo has no commit (409).
# $d/commit.at is what the cache keeps beside it: the row it was read
# under is its own, not the PR list's, so a read that failed is made again.
read_commit() {
  _two=$(printf '%s' "$3" | cut -d' ' -f1,2)
  _was=$(jq -r '.commit | select(.empty or .body.sha) | "\(.moved // 0) \(.row // "")"' "$cf" 2>/dev/null) || _was=
  _moved= _row=
  read -r _moved _row <<LIST
$_was
LIST
  if ! pulls_due "$_two" "$_row" 0 "$_moved" 999999999999; then
    if jq -e '.commit.empty' "$cf" >/dev/null; then : >"$d/empty"
    else jq -c .commit.body "$cf" >"$d/commit" && jq -r '.commit.etag // ""' "$cf" >"$d/commit.etag"; fi
    : >"$d/commit.same"
  elif cached_read commit "/repos/$1/commits/$2"; then
    [ "$(jq -r .sha "$d/commit")" != "$(jq -r '.commit.body.sha // ""' "$cf" 2>/dev/null)" ] || : >"$d/commit.same"
  elif [ "$(cat "$d/commit.code")" = 409 ]; then
    : >"$d/empty"
  else
    return 1
  fi
  jq -nc --arg row "$_two" --argjson moved "$moved" '{row: $row, moved: $moved}' >"$d/commit.at"
  [ "$_two" = "$_row" ] || : >"$d/list.new"
}
prefetch_repo() {
  d=$(pf_dir "$1") cf=$(pf_cache "$1"); mkdir -p "$d"
  # The cache's final heads, one a line, after an empty line, so
  # the file is never empty (awk reads it as its first file).
  { echo; jq -r '.final[]?' "$cf" 2>/dev/null || :; } >"$d/final.old"
  # The commit the history walk last stopped at on CI's own
  # Statuses (repo_reads, the walk below).
  jq -r '.walked // empty' "$cf" >"$d/walked.old" 2>/dev/null || :
  ! gh_closed "/repos/$1/" || return 0
  TOKEN=$(installation_token "$1") || return 0
  [ -n "$TOKEN" ] || return 0
  printf '%s' "$TOKEN" >"$d/token"
  # The default branch is in the repo list already (#54); the repo itself
  # is read only if that left it out.
  _rw=$(repo_row "$1") || _rw=
  if [ -n "$_rw" ]; then
    b=${_rw%% *}
    jq -nc --arg b "$b" '{default_branch: $b}' >"$d/repo"
    [ "$b" != "$(jq -r '.repo.body.default_branch // ""' "$cf" 2>/dev/null)" ] || : >"$d/repo.same"
  else
    cached_read repo "/repos/$1" || return 0
    b=$(jq -r .default_branch "$d/repo") && [ -n "$b" ] || return 0
    [ "$b" != "$(jq -r '.repo.body.default_branch // ""' "$cf" 2>/dev/null)" ] || : >"$d/repo.same"
  fi
  printf '%s' "$b" >"$d/branch"
  read_pulls "$1" "$_rw" || :
  # The pull host's finals that still hold (#34 review of
  # 176adf6d): read under ph_final_ttl seconds ago, and their PR
  # not updated since (a branch head has no PR: "" either way).
  # They join final.old, so they are passed unread while their repo
  # has nothing new (ph_ok in look_repo); the rest are due a read.
  # An unreadable PR list holds none of a PR's.
  # Several PRs on one sha: the newest updated_at, as the write
  # below keeps it (#34 review of 6894f72e).
  jq -c '.phfinal[]?' "$cf" >"$d/phfinal.old" 2>/dev/null || : >"$d/phfinal.old"
  _pl="$d/pulls"; [ -s "$_pl" ] || _pl=/dev/null
  jq -r --argjson now "$ph_now" --argjson ttl "$ph_final_ttl" --slurpfile p "$_pl" '
      (($p[0] // []) | if type == "array" then group_by(.head.sha) | map({(.[0].head.sha): (map(.updated_at // "") | max)}) | add // {} else {} end) as $u
      | select((.read | type) == "number" and ($now - .read) < $ttl and ($u[.sha] // "") == (.updated // ""))
      | .sha' "$d/phfinal.old" >"$d/phfinal.ok" 2>/dev/null || : >"$d/phfinal.ok"
  cat "$d/phfinal.ok" >>"$d/final.old"
  # A repo with no commit answers 409: marked empty, it has no
  # head and no history to read, this poll or in the loop.
  read_commit "$1" "$b" "$_rw" || return 0
  if [ -s "$d/commit" ]; then
    # The history follows from the head: the same head, the same history.
    # Not one that starts at another commit: the two are separate reads,
    # and the list can lag the head. An idle poll keeps it (list.new).
    if [ -e "$d/commit.same" ] && jq -e '.commit.body.sha as $h | .history.body | type == "array" and .[0].sha == $h' "$cf" >/dev/null 2>&1; then
      jq -c '.history.body' "$cf" >"$d/history"
    else
      : >"$d/list.new"
      gh_api GET "/repos/$1/commits?sha=$b&per_page=10" >"$d/history.tmp" && mv "$d/history.tmp" "$d/history"
    fi
  fi
  return 0
}
# pool_run CMD...: run CMD in the background, never more than 12
# at once, starting the next as soon as any one ends. Batches of
# 12 that each waited for their slowest read made the prefetch's
# p95 60 s against a mean of 31 s (#827, 24 Nov 2026). The 12
# slots are lines in a pipe on fd 9 (pool_open puts them there):
# a job takes one to start and its EXIT trap puts it back however
# the job ends, so CMD still stops at its first failure (set -e),
# as a plain background job did. A plain `wait` after the last
# waits for the rest. The prefetch, the statuses reads and the
# loop's side work (start_side, supersede) use it; fd 9 is closed
# when the loop ends. With pool_note set, the job also writes
# that line to fd 7 as it ends, however it ends: how the reads
# tell reads_done (below) they have landed.
pool_open() {
  _fifo=$(mktemp -u) && mkfifo "$_fifo" && exec 9<>"$_fifo" && rm -f "$_fifo"
  _i=0; while [ "$_i" -lt 12 ]; do echo >&9; _i=$((_i + 1)); done
  _fifo=$(mktemp -u) && mkfifo "$_fifo" && exec 7<>"$_fifo" && rm -f "$_fifo"
}
pool_note=
pool_run() { read -r _ <&9; { _job=$1 _note=$pool_note; trap '_rc=$?; [ "$_rc" = 0 ] || echo "pool: $_job ended with $_rc" >&2; echo >&9; [ -z "$_note" ] || echo "$_note" >&7' EXIT; "$@"; } & }
# side_run CMD...: a start's side work (start_side, supersede_all)
# in the pool. The poll's first runs here instead, so a Run Record
# that is down is found before jobs try it side by side, and each
# job after it sends nothing (record_on).
side_run() {
  if [ -n "$side_probed" ]; then pool_run "$@"; else side_probed=1; "$@"; fi
}
pool_open
phase_end setup
# pr_heads REPO: of the open PRs on stdin, the heads CI looks at,
# one {sha, ref, labels} a line: branches of REPO itself (PRs from
# forks are not run), updated in the last $STALE_PR_DAYS days. A
# push updates its PR, so an older one has had no push for that
# long: it is skipped, never closed, and a push to it moves the
# list's ETag, so the poll that reads it starts it. Its updated_at
# is in the list already; its commit's date would cost a read,
# and a push of an older commit keeps that old. Comments update a PR
# too, so a quiet PR people still talk on is not skipped, and a
# quiet head whose run was lost is queued again by the poll after
# any comment or label (#895). Of its
# labels only the Urgent one is kept: a line holds no spaces.
stale_cut=$(( $(date +%s) - STALE_PR_DAYS * 86400 ))
pr_jq='def own: (.head.repo.full_name // "" | ascii_downcase) == ($r | ascii_downcase);
  def quiet: (.updated_at | fromdate) < $cut;'
pr_heads() {
  jq -c --arg r "$1" --arg fl "$FAST_LABEL" --argjson cut "$stale_cut" "$pr_jq"' .[] | select(own and (quiet | not))
    | {sha: .head.sha, ref: ("pull/" + (.number | tostring)), labels: [.labels[]?.name | select(. == $fl)]}'
}
# pr_stale REPO: those pr_heads skips, "NUMBER UPDATED_AT" a line.
pr_stale() {
  jq -r --arg r "$1" --argjson cut "$stale_cut" "$pr_jq"' .[] | select(own and quiet) | "\(.number) \(.updated_at)"'
}
# The Statuses the loop will read: each head with no run (a
# commit with a run needs no look), and the newest-but-one
# default-branch commit, the first the history walk below reads,
# when it has no run and is under a day old. A run that Failed or
# Errored is not counted: it may be one Argo refused, which the
# loop deletes to start the commit again. Past 150 s the rest are
# read one at a time in the loop, each followed by its start, so
# reads done are never wasted.
printf '%s\n' "$live_names" >"$pf/live"
printf '%s\n' "$run_names" >"$pf/runs"
# What heads_table (below) reads of the run list, a name a line:
# the takeover and subset runs, the parents of unfinished vm runs,
# and every unfinished run; and of each unfinished run with an
# argo-ci/head, "HEAD NAME RV QUEUED STOPPED PARENT" ("-" for no
# parent), for supersede.
printf '%s\n' "$taken_names" >"$pf/taken"
printf '%s\n' "$subset_names" >"$pf/subset"
printf '%s\n' "$vm_open" >"$pf/vmopen"
printf '%s' "$runs" | jq -r '.[] | select(.labels["workflows.argoproj.io/completed"] != "true") | .name' >"$pf/unfinished"
printf '%s' "$runs" | jq -r '.[] | select(.labels["workflows.argoproj.io/completed"] != "true"
    and (.labels["argo-ci/head"] // "") != "")
  | [.labels["argo-ci/head"], .name, (.resourceVersion // "null"),
     ((.labels["workflows.argoproj.io/phase"] // "Pending") == "Pending" | tostring),
     (.labels["argo-ci/stopped"] != null | tostring), (.labels["argo-ci/parent"] // "-")] | join(" ")' >"$pf/open"
# repo_reads REPO: those commits of REPO, one a line, into its
# prefetch dir's "reads", once its own reads are in. The history's
# commit is left out when the cache's "walked" names it: the
# history walk (below) found CI's own Statuses on it (or the pull
# host's, with the direct route on), and those are never taken
# away, so the walk stops there unread (#34).
repo_reads() {
  _d=$(pf_dir "$1") _slug=$(printf '%s' "$1" | tr 'A-Z/_.' 'a-z---')
  { { [ -s "$_d/pulls" ] && pr_heads "$1" <"$_d/pulls" | jq -r .sha
      [ -s "$_d/commit" ] && jq -r .sha "$_d/commit"
    } | awk 'NR == FNR { final[$0] = 1; next } !($0 in final)' "$_d/final.old" - \
      | awk -v slug="$_slug" 'NR == FNR { live[$0] = 1; next } !(("ci-" slug "-" substr($0, 1, 12)) in live)' "$pf/live" -
    [ -s "$_d/history" ] && jq -r --argjson now "$(date +%s)" --arg w "$(cat "$_d/walked.old" 2>/dev/null)" \
        '.[1] // empty | select(($now - (.commit.committer.date | fromdate)) < 86400) | .sha | select(. != $w)' "$_d/history" \
      | awk -v slug="$_slug" 'NR == FNR { runs[$0] = 1; next } !(("ci-" slug "-" substr($0, 1, 12)) in runs)' "$pf/runs" -
  } >"$_d/reads" 2>/dev/null || true
}
# heads_table REPO DIR PULLS BRANCH COMMIT: the heads the loop looks
# at, into DIR/heads.txt, one a line, with what the loop asks of
# each worked out at once (#34): a full pass forked jq, tr, cut,
# grep and sha1sum several times a head. PULLS is the open PRs'
# file, COMMIT the default branch's head's ("" for an empty repo).
# Each line is
#   SHA REF NAME KEY LIVE FINAL FAST TAKEN SUBSET VMOPEN RAISE OLDS H
# NAME is the run's, KEY its argo-ci/head; LIVE, FINAL, FAST,
# TAKEN, SUBSET and VMOPEN are 1 or 0: whether NAME is a live run
# (not Failed or Errored), the cache holds SHA as final, its PR
# has the Urgent label, NAME is a finished takeover or subset run,
# or the parent of an unfinished vm run. RAISE is 1 when FAST and
# NAME or its vm run is unfinished (raise_fast has work). OLDS is
# supersede's list, H the head's {sha, ref, labels}. Also
# DIR/keys, "REF KEY" for every open PR (the first 100) and the
# default branch, as the orphans below count them.
heads_table() {
  _r=$1 _d=$2 _pl=$3 _b=$4 _cm=$5
  _slug=$(printf '%s' "$_r" | tr 'A-Z/_.' 'a-z---')
  { [ -s "$_pl" ] && jq -r '.[] | "pull/\(.number)"' "$_pl"; printf '%s\n' "$_b"; } >"$_d/refs"
  rm -rf "$_d/k" && mkdir "$_d/k"
  _i=0
  while IFS= read -r _ref; do printf '%s %s' "$_r" "$_ref" >"$_d/k/$_i"; _i=$((_i + 1)); done <"$_d/refs"
  rm -f "$_d/heads.txt"
  (cd "$_d/k" && sha1sum *) >"$_d/k.sums" \
    && awk 'NR == FNR { ref[NR - 1] = $0; next } { print ref[$2], $1 }' "$_d/refs" "$_d/k.sums" >"$_d/keys" \
    || return 1
  if [ -s "$_pl" ]; then pr_heads "$_r" <"$_pl" >"$_d/heads.json" || return 1; else : >"$_d/heads.json"; fi
  [ -z "$_cm" ] || jq -c --arg b "$_b" '{sha: .sha, ref: $b, labels: []}' "$_cm" >>"$_d/heads.json" || return 1
  jq -rn --arg slug "$_slug" --arg fl "${FAST_LABEL:-}" --rawfile live "$pf/live" --rawfile fin "$_d/final.old" \
      --rawfile taken "$pf/taken" --rawfile subset "$pf/subset" --rawfile vm "$pf/vmopen" --rawfile unf "$pf/unfinished" '
      def set: split("\n") | map(select(length > 0) | {(.): true}) | add // {};
      def bit: if . then "1" else "0" end;
      ($live | set) as $L | ($fin | set) as $F | ($taken | set) as $T | ($subset | set) as $S
      | ($vm | set) as $V | ($unf | set) as $U
      | inputs | ("ci-" + $slug + "-" + .sha[0:12]) as $n
      | ($fl != "" and any(.labels[]?; . == $fl)) as $fast
      | [.sha, .ref, $n, ($L[$n] | bit), ($F[.sha] | bit), ($fast | bit), ($T[$n] | bit), ($S[$n] | bit),
         ($V[$n] | bit), (($fast and ($U[$n] or $U[$n + "-vm"])) | bit), tojson] | join(" ")' \
      <"$_d/heads.json" >"$_d/heads.cols" || return 1
  awk -v keys="$_d/keys" -v open="$pf/open" '
        BEGIN { while ((getline l < keys) > 0) { split(l, f, " "); key[f[1]] = f[2] }
                while ((getline l < open) > 0) { split(l, f, " "); n[f[1]]++; o[f[1], n[f[1]]] = l } }
        { k = key[$2]; s = ""
          for (i = 1; i <= n[k]; i++) {
            split(o[k, i], f, " ")
            # A started run told to stop already needs nothing more
            # (supersede_one leaves it): it is not listed.
            if (f[2] != $3 && f[6] != $3 && !(f[4] == "false" && f[5] == "true"))
              s = s (s == "" ? "" : ",") "{\"name\":\"" f[2] "\",\"rv\":\"" f[3] "\",\"queued\":" f[4] ",\"stopped\":" f[5] "}"
          }
          print $1, $2, $3, k, $4, $5, $6, $7, $8, $9, $10, (s == "" ? "-" : "[" s "]"), $11 }' \
    "$_d/heads.cols" >"$_d/heads.tmp" && mv "$_d/heads.tmp" "$_d/heads.txt"
}
# repo_quiet DIR: the repo has nothing new and nothing carried
# over (#34): its branch, PR list and head are unchanged (read_pulls,
# read_commit) and it has no commit whose Statuses are due a read, no older run
# to stop, no run to raise for the Urgent label, no takeover run
# whose head is not cached final yet or subset run whose head the
# direct route reads again, and under
# 100 open PRs (past them, the loop reads more pages).
repo_quiet() {
  [ -e "$1/repo.same" ] && [ -e "$1/pulls.same" ] && { [ -e "$1/commit.same" ] || [ -e "$1/empty" ]; } \
    && [ -e "$1/heads.txt" ] && ! [ -s "$1/reads" ] \
    && jq -e 'length < 100' "$1/pulls" >/dev/null 2>&1 \
    && awk -v d="${DIRECT_ROUTE_LOGIN:+1}" '$12 != "-" || $11 == "1" || (d == "1" && (($8 == "1" && $6 != "1") || $9 == "1")) { bad = 1 }
        END { exit bad }' "$1/heads.txt"
}
# Each prefetch notes when it ended, so the prefetch phase ends
# with the last of them, not when reads_done (maybe waiting for
# a pool slot for another repo's reads) got to its note.
prefetch_job() {
  prefetch_repo "$1"
  repo_reads "$1"
  _pd=$(pf_dir "$1")
  if [ -s "$_pd/pulls" ] && [ -s "$_pd/branch" ] && { [ -s "$_pd/commit" ] || [ -e "$_pd/empty" ]; }; then
    if heads_table "$1" "$_pd" "$_pd/pulls" "$(cat "$_pd/branch")" "$([ -e "$_pd/empty" ] || echo "$_pd/commit")"; then
      ! repo_quiet "$_pd" || : >"$_pd/quiet"
    fi
  fi
  date +%s >"$_pd/t-pf"
}
# read_st REPO SHA: SHA's Statuses into its repo's prefetch dir;
# nothing once past 150 s, as a read may wait for a slot.
read_st() {
  over 150 && return 0
  _d=$(pf_dir "$1")
  TOKEN=$(cat "$_d/token" 2>/dev/null) && statuses_of "$1" "$2" >"$_d/st-$2.tmp" 2>/dev/null \
    && mv "$_d/st-$2.tmp" "$_d/st-$2"
}
# The pull host's finals the prefetch left unread (phfinal.ok) are
# read again on a full pass in a repo with something new, side by
# side in the pool, never one at a time in the loop (#34 backup
# review of d89940a: 30 of them made a push wait 22.7 s against
# 11.2 s). In a quiet repo they stay unread until they are
# ph_final_ttl old (#56: on a working day some repo has always
# moved, and each poll read those of every repo). Once the poll is
# known to be full ($pf/full), the first to take a repo's ph-claim
# puts its reads in the pool: reads_done, for a repo whose prefetch
# it hears end after that (the repo is then handed to the loop once
# they land, like its other reads), or ph_start, for the repos
# already prefetched.
# read_ph REPO SHA: read_st, then the mark phd-SHA however the
# read went, which ph_wait waits for.
read_ph() { read_st "$1" "$2" || :; : >"$(pf_dir "$1")/phd-$2"; }
# ph_start: the poll is full; the pull-host finals of the repos
# already prefetched go in the pool, each marked phs-SHA.
ph_start() {
  : >"$pf/full"
  [ -n "${DIRECT_ROUTE_LOGIN:-}" ] || return 0
  [ -n "$me_cached" ] || { me_cached=$(cat "$pf/me" 2>/dev/null) || me_cached=
    who="$me_cached${DIRECT_ROUTE_LOGIN:+ $DIRECT_ROUTE_LOGIN}"; }
  [ -n "$me_cached" ] || return 0
  for _r in $repos; do
    _d=$(pf_dir "$_r")
    [ -e "$_d/t-pf" ] && [ -s "$_d/phfinal.ok" ] && ! [ -e "$_d/quiet" ] && mkdir "$_d/ph-claim" 2>/dev/null || continue
    while read -r _c; do
      over 150 && break
      : >"$_d/phs-$_c"; pool_run read_ph "$_r" "$_c"
    done <"$_d/phfinal.ok"
  done
}
# ph_wait: in look_repo, the pull-host final $sha that ph_start
# put in the pool has been read (or its read failed: the loop
# then reads it itself, as before).
ph_wait() {
  [ -e "$pfd/phs-$sha" ] || return 0
  while ! [ -e "$pfd/phd-$sha" ] && ! over 300; do sleep 0.05 2>/dev/null || sleep 1; done
}
# The loop looked at each repo only once every repo's reads had
# landed, so one slow GitHub answer held up all of them: of the
# 10 polls over 100 s measured on 24 Nov 2026, 3 spent
# 72-83 s in the prefetch and the other 7 began a 48-89 s loop
# only after 40-60 s of reads. Now a repo is looked at as soon
# as its own reads have landed (#827 step 3), while the others'
# are still being made. Two jobs beside the loop: one puts each
# repo's prefetch in the pool, in the order of $repos; the other,
# reads_done, hears each prefetch end (a "P REPO" line on fd 7),
# puts that repo's Statuses reads in the pool, hears each of them
# end ("R REPO"), and once none of the repo's is left, writes
# the repo to fd 8, which the loop reads; a "." line there,
# however reads_done ends, tells the loop no more are coming.
# Who CI posts as is the same for every repo: the App's own name,
# or (the stopgap) the token's user, so the first repo with a
# token will do.
reads_done() {
  trap 'echo . >&8' EXIT
  _total=$(printf '%s\n' $repos | grep -c .) || _total=0
  _prefetched=0 _ready=0 _reads=0 _me_asked=
  [ "$_total" -gt 0 ] || date +%s >"$pf/t-prefetch"
  while [ "$_ready" -lt "$_total" ] && read -r _kind _r <&7; do
    _d=$(pf_dir "$_r")
    case "$_kind" in
      P)
        _prefetched=$((_prefetched + 1))
        if [ -z "$_me_asked" ] && [ -s "$_d/token" ]; then
          _me_asked=1
          me_cached=$(TOKEN=$(cat "$_d/token"); ci_login) || me_cached=
          printf '%s' "$me_cached" >"$pf/me"
          # Whose Statuses are read: CI's own, and the direct route's when it is on.
          who="$me_cached${DIRECT_ROUTE_LOGIN:+ $DIRECT_ROUTE_LOGIN}"
        fi
        _n=0
        if [ -n "${me_cached:-}" ] && [ -s "$_d/reads" ]; then
          while read -r _c; do
            over 150 && break
            pool_note="R $_r"; pool_run read_st "$_r" "$_c"; pool_note=
            _n=$((_n + 1))
          done <"$_d/reads"
        fi
        # The poll is full: its pull-host finals too (read_ph).
        if [ -n "${me_cached:-}" ] && [ -e "$pf/full" ] && [ -s "$_d/phfinal.ok" ] && ! [ -e "$_d/quiet" ] \
            && mkdir "$_d/ph-claim" 2>/dev/null; then
          while read -r _c; do
            over 150 && break
            pool_note="R $_r"; pool_run read_ph "$_r" "$_c"; pool_note=
            _n=$((_n + 1))
          done <"$_d/phfinal.ok"
        fi
        echo "$_n" >"$_d/left"
        _reads=$((_reads + _n))
        if [ "$_n" = 0 ]; then echo "$_r" >&8; _ready=$((_ready + 1)); fi
        if [ "$_prefetched" = "$_total" ]; then
          _t=$(cat "$pf"/*/t-pf 2>/dev/null | sort -n | tail -n 1) || _t=
          [ -n "$_t" ] || _t=$(date +%s)
          echo "$_t" >"$pf/t-prefetch"
          echo "prefetched $_total repos, $(( _t - poll_start ))s in" >&2
        fi ;;
      R)
        _n=$(( $(cat "$_d/left") - 1 ))
        echo "$_n" >"$_d/left"
        if [ "$_n" = 0 ]; then echo "$_r" >&8; _ready=$((_ready + 1)); fi ;;
    esac
  done
  date +%s >"$pf/t-statuses"
  echo "statuses read for $_reads commits, $(( $(date +%s) - poll_start ))s in" >&2
}
me_cached= who=
: >"$pf/me"
{ for repo in $repos; do
    pool_note="P $repo"; pool_run prefetch_job "$repo" 2>/dev/null
  done; } &
# fd 8 is opened read-write, as fd 7 and fd 9 are: opening a FIFO
# for read only or write only waits for the other end, and
# busybox ash gives up on that open when a job ending interrupts
# it ("can't open ...: Interrupted system call"), which left
# reads_done waiting for a reader forever. So the loop never sees
# the FIFO end; it stops at reads_done's "." line instead.
_fifo=$(mktemp -u) && mkfifo "$_fifo" && exec 8<>"$_fifo" && rm -f "$_fifo"
reads_done &
# push_time REPO SHA REF: when SHA was pushed, epoch seconds, for
# Time to Notice and Time to Feedback from the push (#823): the
# oldest PushEvent of that head in the repo's events feed (read
# at most once a poll, into $pfd/events), else the commit's
# committer time. Empty if neither can be read. GitHub's feed can
# lag minutes to hours, so it is read once, at the commit's first
# record, and carried from there, never read again.
push_time() {
  [ -e "$pfd/events" ] || { gh_api GET "/repos/$1/events?per_page=100" >"$pfd/events.tmp" 2>/dev/null \
    && mv "$pfd/events.tmp" "$pfd/events" || echo '[]' >"$pfd/events"; }
  _pt=$(jq -r --arg s "$2" '[.[]? | select(.type == "PushEvent" and .payload.head == $s)
      | .created_at | fromdate] | min // empty' "$pfd/events" 2>/dev/null) || _pt=
  [ -n "$_pt" ] || _pt=$(if [ "$3" = "$branch" ] && [ -s "$pfd/commit" ]; then cat "$pfd/commit"
      else gh_api GET "/repos/$1/commits/$2" 2>/dev/null; fi \
    | jq -r --arg s "$2" 'select(.sha == $s) | .commit.committer.date // empty | fromdate' 2>/dev/null) || _pt=
  printf '%s' "$_pt"
}
out='[]'
# The argo-ci/head keys of every open PR and default branch seen,
# and whether every repo was read in full (see orphans below). A
# repo with Checks that CI can't see isn't read, so its runs
# must not count as orphans either.
: >"$pf/keys"
: >"$pf/names"
seen_all=1
[ "$found" = 0 ] || seen_all=0
side_probed=
looked=0
# look_repo REPO: the loop's work on one repo. It sets stop once
# the poll is out of time, and the loop below takes no more repos.
look_repo() {
  repo=$1
  if over 270; then echo "out of time: $repo and the repos after it wait for the next poll" >&2; seen_all=0; stop=1; return 0; fi
  # An installation with no calls left: its repos wait for a poll after
  # the reset, and what the cache holds of them stays (write_cache).
  if gh_skip "$repo"; then seen_all=0; return 0; fi
  # Per repo: the App may be installed on several accounts.
  pfd=$(pf_dir "$repo")
  # This repo's runs made in the last hour (the start bound): its
  # commit runs only, not their vm runs (<name>-vm).
  started_n=$(printf '%s\n' "$recent_names" \
    | grep -c "^ci-$(printf '%s' "$repo" | tr 'A-Z/_.' 'a-z---')-[0-9a-f]\{12\}\$" || true)
  if [ -s "$pfd/token" ]; then TOKEN=$(cat "$pfd/token")
  else TOKEN=$(installation_token "$repo") || { echo "skip $repo: no token" >&2; seen_all=0; return 0; }
  fi
  tok_repo=$repo
  [ -n "$me_cached" ] || { me_cached=$(cat "$pf/me" 2>/dev/null) || me_cached=
    who="$me_cached${DIRECT_ROUTE_LOGIN:+ $DIRECT_ROUTE_LOGIN}"; }
  if [ -z "$me_cached" ]; then
    me_cached=$(ci_login)
    who="$me_cached${DIRECT_ROUTE_LOGIN:+ $DIRECT_ROUTE_LOGIN}"
  fi
  me=$me_cached
  [ -n "$me" ] || { echo "skip $repo: can't tell which account CI posts as" >&2; seen_all=0; return 0; }
  if [ -s "$pfd/branch" ]; then branch=$(cat "$pfd/branch")
  else branch=$(gh_api GET "/repos/$repo" | jq -r .default_branch) && [ -n "$branch" ] \
    || { echo "skip $repo: can't read it" >&2; seen_all=0; return 0; }
  fi
  if [ -s "$pfd/pulls" ]; then pulls=$(cat "$pfd/pulls")
  else pulls=$(gh_api GET "/repos/$repo/pulls?state=open&per_page=100") \
    || { echo "skip $repo: can't list its PRs" >&2; seen_all=0; return 0; }
  fi
  npulls=$(printf '%s' "$pulls" | jq length)
  # A second page isn't read: with 100 open PRs, some may be
  # missing, so their runs must not count as orphans.
  [ "$npulls" -lt 100 ] || seen_all=0
  if record_on; then
    printf '%s' "$pulls" | jq -r --arg r "$repo" '.[]
        | select(((.head.repo.full_name // "") | ascii_downcase) != ($r | ascii_downcase))
        | "\(.number) \(.head.sha)"' >/tmp/forks.list
    notoffered "$repo" fork_pr "pull request from a fork: CI runs only branches of the repo itself" </tmp/forks.list
    # Past the first 100 the poller never reads the list; read it
    # for this alone, a page at a time, while there is time.
    pg=2
    while [ "$npulls" -ge 100 ] && [ "$pg" -le 6 ] && ! over 250; do
      more=$(gh_api GET "/repos/$repo/pulls?state=open&per_page=100&page=$pg") || break
      printf '%s' "$more" | jq -r '.[] | "\(.number) \(.head.sha)"' >/tmp/late.list
      notoffered "$repo" past_first_100 "past the first 100 open pull requests, which are all CI reads" </tmp/late.list
      [ "$(printf '%s' "$more" | jq length)" -ge 100 ] || break
      pg=$((pg + 1))
    done
  fi
  # The heads, worked out in the prefetch (heads_table), or here
  # from what the loop read itself.
  if ! [ -e "$pfd/heads.txt" ]; then
    printf '%s' "$pulls" >"$pfd/pulls.loop"
    _cm=
    if [ -e "$pfd/empty" ]; then :
    elif [ -s "$pfd/commit" ]; then _cm=$pfd/commit
    elif gh_api GET "/repos/$repo/commits/$branch" >"$pfd/commit.loop"; then _cm=$pfd/commit.loop
    fi
    heads_table "$repo" "$pfd" "$pfd/pulls.loop" "$branch" "$_cm" \
      || { echo "skip $repo: couldn't list its heads" >&2; seen_all=0; return 0; }
  fi
  # The argo-ci/head keys of its open PRs and default branch, for
  # the orphans below.
  awk '{ print $2 }' "$pfd/keys" >>"$pf/keys"
  # One compact JSON object per line, split on whitespace below,
  # so nothing in it may hold a space: of a PR's labels, only
  # the Urgent label (no spaces in fast-label) is kept.
  echo "poll: $repo, $npulls open PRs, $((  $(date +%s) - poll_start ))s in" >&2
  # The PRs pr_heads skips, each said once: the cache keeps the
  # numbers said until the PR is updated or closed.
  printf '%s' "$pulls" | pr_stale "$repo" >"$pfd/stale.list"
  said=$(jq -c '.stale // []' "$(pf_cache "$repo")" 2>/dev/null) || said='[]'
  [ -s "$pfd/stale.list" ] && jq -rRn --argjson said "$said" --arg r "$repo" --arg d "$STALE_PR_DAYS" '
      inputs | split(" ") | select((.[0] | tonumber) as $n | $said | index($n) | not)
      | "skip \($r)#\(.[0]): no push in \($d) days (updated \(.[1])); a push or a comment starts it"' \
    <"$pfd/stale.list" >&2 || true
  awk '{ print $1 }' "$pfd/stale.list" | jq -sc . >"$pfd/stale"
  # The heads this poll finds final, for the cache's "final", and
  # those the pull host summed up, for its "phfinal".
  : >"$pfd/final"
  : >"$pfd/phfinal"
  : >"$pfd/settled"
  # settle STATUSES: $sha passed or failed; the time ci-rerun counts a
  # comment from ($newest in rerun.yaml): its newest pending argo-ci/all,
  # so a comment written while the run was going is still looked for, else
  # its newest Status.
  settle() {
    printf '%s' "$1" | jq -c --arg s "$sha" '(map(select(.context == "argo-ci/all")) | max_by(.id) // {}).state as $st
      | select($st == "success" or $st == "failure") | {($s): (([.[] | select(.context == "argo-ci/all" and .state == "pending") | .created_at] | max)
          // (map(.created_at) | max))}' >>"$pfd/settled" 2>/dev/null || true
  }
  # keep_final: a head passed unread as final stays final, in the
  # list it was in: the pull host's keeps when it was last read.
  keep_final() {
    case "$ph_kept" in
      *" $sha "*) jq -c --arg s "$sha" 'select(.sha == $s)' "$pfd/phfinal.old" >>"$pfd/phfinal" ;;
      *) echo "$sha" >>"$pfd/final" ;;
    esac
  }
  # The pull host's finals the prefetch left unread: read again
  # here (ph_ok) if the repo has something new, else kept as they
  # are (ph_kept). (None when the prefetch never got that far.)
  ph_ok=$( { tr '\n' ' ' <"$pfd/phfinal.ok"; } 2>/dev/null) || ph_ok=
  ph_kept=
  ! [ -e "$pfd/quiet" ] || { ph_kept=" $ph_ok "; ph_ok=; }
  ph_ok=" $ph_ok "
  # One line a head (heads_table): its run's NAME, its KEY (the
  # same for every run of this PR or branch, a label value), and
  # what the branches below ask of it.
  while read -r sha ref name key f_live f_final f_fast f_taken f_subset f_vm f_raise olds h <&6; do
    if over 300; then echo "out of time: the rest of $repo's commits wait for the next poll" >&2; seen_all=0; break; fi
    case "$ph_ok" in *" $sha "*) f_final=0; ph_wait ;; esac
    echo "$name" >>"$pf/names"
    # Run once per commit: skip it if CI itself has posted on it,
    # or if it already has a run. The "Queued" status below
    # doesn't count, nor its direct-route form "cluster: claimed
    # <time>", so a commit whose start failed is tried again.
    # Head reconcile (#401): a commit with no live run whose
    # argo-ci/all has stayed pending (not "Queued" or "cluster:
    # claimed") for 10 minutes
    # lost its run (deleted after its exit handler failed, or
    # never made it past a controller restart): nothing would ever
    # end that Status. It counts as not run, with a Status that says
    # so below. "Queued again" is as good as "Queued": the commit
    # starts without a second post, so a start that keeps failing
    # doesn't re-post it every 10 minutes. Not while a run of its
    # own (a vm run) is unfinished, and not when the run object still exists with pods: ci-rerun
    # and the branch below deal with those.
    # A head whose argo-ci/all the cache holds as final has had no
    # run since (a run, as /argo-ci rerun makes, drops it from the
    # cache), so its Statuses read now would be those that sent it
    # down the "CI has posted" branch below: it goes that way
    # unread. #838: once its run is deleted, a day after it ends,
    # a quiet head cost a read every poll.
    cur= bak= owner=
    if [ "$f_live" = 0 ]; then
      if [ "$f_final" = 1 ]; then
        keep_final
        supersede
        raise_fast
        continue
      fi
      cur=$(if [ -s "$pfd/st-$sha" ]; then cat "$pfd/st-$sha"; else statuses_of "$repo" "$sha"; fi) || cur=
    elif [ -n "${DIRECT_ROUTE_LOGIN:-}" ] && [ "$f_taken" = 1 ]; then
      # A finished takeover run is kept for a day, and its head
      # went down the "CI has posted" branch unread: read it, so a
      # late post from the pull host is put back (finding F3),
      # until the head is cached final.
      if [ "$f_final" = 1 ]; then keep_final
      else cur=$(if [ -s "$pfd/st-$sha" ]; then cat "$pfd/st-$sha"; else statuses_of "$repo" "$sha"; fi) || cur=
      fi
    elif [ -n "${DIRECT_ROUTE_LOGIN:-}" ] && [ "$f_subset" = 1 ]; then
      cur=$(if [ -s "$pfd/st-$sha" ]; then cat "$pfd/st-$sha"; else statuses_of "$repo" "$sha"; fi) || cur=
    fi
    # With the direct route on, cur is split: bak holds the pull
    # host's Statuses, owner says who owns the commit (route_owner), and
    # cur keeps CI's own, so everything below reads it as before.
    if [ -n "${DIRECT_ROUTE_LOGIN:-}" ] && [ -n "$cur" ]; then
      owner=$(printf '%s' "$cur" | route_owner)
      bak=$(printf '%s' "$cur" | jq -c --arg b "$DIRECT_ROUTE_LOGIN" 'map(select(.creator.login == $b))')
      cur=$(printf '%s' "$cur" | jq -c --arg b "$DIRECT_ROUTE_LOGIN" 'map(select(.creator.login != $b))')
    fi
    # A finished run of only the Checks the pull host left to the
    # cluster, on a commit the pull host still owns: the pull host
    # sums the commit up, so it is left alone, unless the pull host
    # hands Checks over again (a rerun asked of it) or its claim has
    # gone stale (it will never sum up). Then the run is deleted, so
    # the next poll starts the right one: those Checks again, or the
    # whole commit as a takeover. The run's name is the commit's, so
    # it has to go first. Not while its vm run is unfinished: the
    # new run's create-vm-run would find it, fail on a 409 that
    # isn't its own and close the vm Check "Did not finish", and
    # the old vm run would post later (backup review of #1264).
    # Only a run made 10 minutes ago or more, as for a refused run
    # below: one Argo refused before any step ran, or whose exit
    # handler broke, never answers its Checks, so the gate keeps
    # saying subset, and without the floor it would be re-made
    # every poll.
    # Its head is read every poll while the run is kept, and is
    # never cached final: a rerun on the pull host that hands
    # Checks over again would go unseen. (A head the pull host
    # summed up with no run of the cluster's left is cached
    # final: the gate below.)
    # A pull-only repo (direct-route-pull-only-repos) deletes it
    # only on subset (a fresh hand-over). On stale or stalled no
    # takeover run would replace it there (the pull-only guard
    # below), so deleting it would only lose the run, its logs and
    # the page its Check Statuses link to.
    if [ -n "$owner" ] && [ "$owner" != cluster ] && [ "$f_subset" = 1 ]; then
      gate=$(printf '%s' "$bak" | route_gate "$cur" "$owner" "$pfd/mine.json" "$(date +%s)") || gate=
      case "$gate" in
        stale | stalled)
          if route_pull_only "$repo"; then
            echo "direct route: $name: $owner's claim is $gate; its run of only some Checks is kept: $repo is pull-only (direct-route-pull-only-repos), so no takeover run would replace it" >&2
            gate=kept
          fi ;;
      esac
      case "$gate" in
        subset | stale | stalled)
          if [ "$f_vm" = 1 ]; then
            echo "direct route: $name: $owner's claim is $gate; waits for its vm run to finish" >&2
          elif ! r=$(kube "$url/$name"); then
            echo "direct route: couldn't read $name ($gate); next poll" >&2
          elif ! printf '%s' "$r" | jq -e '(now - (.metadata.creationTimestamp | fromdate)) >= 600' >/dev/null; then
            echo "direct route: $name: $owner's claim is $gate; its run of only some Checks is under 10 minutes old, so it stays until then" >&2
          elif kube -X DELETE -H "Content-Type: application/json" \
              -d "$(printf '%s' "$r" | jq -c '{preconditions: {uid: .metadata.uid, resourceVersion: .metadata.resourceVersion}}')" \
              "$url/$name" >/dev/null; then
            echo "direct route: deleted $name, its run of only some Checks: $owner's claim is $gate; the next poll starts it again" >&2
          else
            echo "direct route: couldn't delete $name ($gate); next poll" >&2
          fi ;;
      esac
      supersede
      continue
    fi
    # A commit whose statuses are read here (no run left for it)
    # may have been re-run and flipped from failed to passed.
    if [ -n "$flaky_new" ] && [ -n "$cur" ]; then
      _fl=$(flaky_update "$flaky_new" "$repo" "$sha" "$(printf '%s' "$cur" | flaky_seen)" "$(date +%s)") && flaky_new=$_fl \
        || echo "flaky list: couldn't read the statuses of $name" >&2
    fi
    lost=0
    # Never on a commit the pull host owns: its claim is not CI's run.
    if [ -n "$cur" ] && { [ -z "$owner" ] || [ "$owner" = cluster ]; } \
        && ! [ "$f_vm" = 1 ] \
        && printf '%s' "$cur" | jq -e --argjson now "$(date +%s)" '
        (map(select(.context == "argo-ci/all")) | .[0]) as $a
        | $a != null and $a.state == "pending"
          and ($a.description // "" | (IN("Queued", "Queued again: its run was lost") or startswith("cluster: claimed ")) | not)
          and ($now - ($a.created_at | fromdate)) >= 600' >/dev/null; then
      lost=1
    fi
    # Not on a commit the pull host owns: the cluster's Statuses on it
    # are those of a run of only some Checks, and the pull host's
    # claim still decides (the gate below).
    if [ "$f_live" = 1 ] \
        || { [ "$lost" = 0 ] && [ -n "$cur" ] && { [ -z "$owner" ] || [ "$owner" = cluster ]; } && printf '%s' "$cur" \
          | jq -e '((map(select(.context == "argo-ci/all")) | .[0].description // "") != "Queued again: its run was lost")
            and any(.[]; .context != "argo-ci/all"
              or (.description // "" | (IN("Queued", "Queued again: its run was lost") or startswith("cluster: claimed ")) | not))' >/dev/null; }; then
      # Never a pending one: the lost-run reconcile above reads it.
      if [ -n "$cur" ] && printf '%s' "$cur" | jq -e '(map(select(.context == "argo-ci/all")) | .[0].state)
          | IN("success", "failure", "error")' >/dev/null; then
        # The direct route, after a takeover (docs/argo-ci-invariants,
        # finding F3): a pull host that froze while posting can land
        # that post after the cluster's final argo-ci/all, and nothing
        # else would ever end it. Any context whose newest Status is
        # the pull host's and newer than the takeover gets the
        # cluster's own newest Status of it again, argo-ci/all last
        # (route_putback, as ci-report does before its final). Such a
        # head stays out of the final cache for 2 hours after the
        # takeover, so a late post is still read; by then the pull
        # host's 30-minute fence has stopped it. Best effort: a
        # failed post is tried again next poll.
        tk=
        if [ -n "${DIRECT_ROUTE_LOGIN:-}" ]; then
          tk=$(printf '%s' "$cur" | jq -r '[.[] | select(.context == "argo-ci/all"
              and ((.description // "") | startswith("cluster: took over from")))]
            | max_by(.id) | .created_at // empty | fromdate' 2>/dev/null) || tk=
        fi
        _pb=
        if [ -n "$tk" ] && [ "$(printf '%s' "$bak" | jq length)" -gt 0 ]; then
          _pb=$(printf '%s\n%s' "$bak" "$cur" | jq -sc add \
            | route_putback "$DIRECT_ROUTE_LOGIN" "$(printf '%s' "$cur" | jq -c 'group_by(.context) | map(max_by(.id))')" all) || _pb=
        fi
        if [ -n "$_pb" ]; then
          # statuses_of drops target_url, so read the links of just
          # these Statuses again: a Check put back keeps its pod-log
          # link (ci-report's), not the run page.
          _ln=$(ci_statuses "$repo" "$sha" "$who" | jq -c --argjson ids "$(printf '%s\n' "$_pb" | jq -sc 'map(.id)')" \
            'map(select(.id | IN($ids[])) | {key: (.id | tostring), value: (.target_url // "")}) | from_entries') || _ln=
          [ -n "$_ln" ] || _ln='{}'
          printf '%s\n' "$_pb" \
            | while IFS= read -r r; do
                _pc=$(printf '%s' "$r" | jq -r .context)
                TARGET_URL=$(printf '%s' "$r" | jq -r --argjson l "$_ln" --arg u "$RUN_URL/$name" '$l[.id | tostring] // "" | if . == "" then $u else . end') \
                  set_status "$repo" "$sha" "$(printf '%s' "$r" | jq -r .state)" "$_pc" \
                  "$(printf '%s' "$r" | jq -r '.description // ""')" >&2 \
                  && echo "direct route: put the cluster's $_pc back on $name over a late post from the pull host" >&2 \
                  || echo "direct route: couldn't put $_pc back on $name; next poll" >&2
              done
        fi
        if [ -z "$tk" ] || [ $(( $(date +%s) - tk )) -ge 7200 ]; then
          echo "$sha" >>"$pfd/final"
          settle "$cur"
        fi
      fi
      supersede
      raise_fast
      continue
    fi
    if printf '%s\n' "$run_names" | grep -qxF "$name"; then
      # A run that failed before any step ran (Argo refused it:
      # an invalid spec, a template missing during an outage)
      # posted nothing, so the commit has only "Queued" and
      # ci-rerun leaves it to us; but its name is taken, so it
      # was never started again (17 Oct 2026: eight PR heads
      # stuck after an outage). Delete it so the next poll
      # starts the commit afresh. Only one made 10 minutes ago
      # or more, so a spec that is always refused is tried once
      # every 10 minutes, not every poll. Nodes compressed or
      # offloaded out of .status.nodes don't count as none.
      if printf '%s' "$runs" | jq -e --arg n "$name" 'any(.[]; .name == $n and (.skip | not)
          and .labels["workflows.argoproj.io/completed"] == "true"
          and (.labels["workflows.argoproj.io/phase"] | IN("Failed", "Error")))' >/dev/null \
        && r=$(kube "$url/$name") \
        && printf '%s' "$r" | jq -e '([(.status.nodes // {})[] | select(.type == "Pod")] | length) == 0
            and (.status.compressedNodes // "") == "" and (.status.offloadNodeStatusVersion // "") == ""
            and (now - (.metadata.creationTimestamp | fromdate)) >= 600' >/dev/null; then
        if kube -X DELETE -H "Content-Type: application/json" \
            -d "$(printf '%s' "$r" | jq -c '{preconditions: {uid: .metadata.uid, resourceVersion: .metadata.resourceVersion}}')" \
            "$url/$name" >/dev/null; then
          echo "deleted $name: it failed before any step ran ($(printf '%s' "$r" | jq -r '.status.message // "no message"' | cut -c1-120)); the next poll starts it again" >&2
        else
          echo "couldn't delete $name, which failed before any step ran; next poll" >&2
        fi
        continue
      fi
      supersede
      raise_fast
      continue
    fi
    # the direct route (docs/direct-route.md). The cluster would
    # start this commit now. With the route on it does so only when:
    #   - the pull host has posted nothing and it has waited out
    #     the grace (ROUTE_GRACE from its first sighting,
    #     ci-first-seen above). Then it posts the claim
    #     "cluster: claimed <time>" where it would post "Queued",
    #     reads the Statuses back and yields unless its claim is
    #     the lowest id (route_owner, the pull host's own rule);
    #   - or it owns the commit already (its claim won, and the
    #     start failed);
    #   - or the pull host owns it, argo-ci/all is still pending,
    #     and the claim is stale (route_gate: no refresh for 15
    #     minutes, or held 30 minutes with no Check result, nor a
    #     refresh that says "running <n>", for 15), or stalled
    #     (only refreshes without it for 90 minutes,
    #     pull-host-1-runner #173). Then it posts "cluster: took over
    #     from <name> <time>", which the pull host's fencing
    #     obeys, and runs every Check but those the pull host
    #     already passed on the commit (route_kept, which repo-ci's
    #     clone asks; #48);
    #   - or the pull host owns it and a Check is "<name>: needs the
    #     cluster": it runs only those Checks (route_subset, the
    #     run's only), posts nothing on argo-ci/all, and the pull
    #     host sums the commit up once their results are in.
    # A pull-only repo (direct-route-pull-only-repos) gets neither
    # the claim after the grace nor any takeover: only the pull
    # host's argo-ci/all counts on it. A run of only the Checks
    # handed over takes nothing over, so it still runs there.
    # Whenever it leaves the commit, it still stops this PR's
    # older runs (supersede): a newer head exists either way.
    # CI's own "Queued" (a start that failed) is its claim: no grace.
    # Nor a repo the route doesn't claim (direct-route-repos).
    takeover= readback=0 notice= pushed= held_at= only=
    if [ -n "${DIRECT_ROUTE_LOGIN:-}" ] && [ "$lost" = 0 ]; then
      [ -n "$cur" ] || { echo "skip $name: can't read its statuses" >&2; continue; }
      if [ "$(printf '%s' "$bak" | jq length)" -gt 0 ]; then
        [ -z "$seen_new" ] || seen_new=$(printf '%s' "$seen_new" | jq -c --arg s "$sha" 'del(.[$s])')
        gate=$(printf '%s' "$bak" | route_gate "$cur" "$owner" "$pfd/mine.json" "$(date +%s)") || gate=
        # A run of only some Checks gone (deleted, or never kept)
        # whose vm run is still unfinished: a new run under the
        # same name would fail on that vm run's 409 (the kept-run
        # branch above), so it waits for it to finish.
        case "$gate" in
          subset | stale | stalled)
            if [ "$f_vm" = 1 ]; then
              echo "direct route: $name: ${owner:-the pull host}'s claim is $gate; waits for its vm run to finish" >&2
              supersede
              continue
            fi ;;
        esac
        case "$gate" in
          ours) why= ;;
          stale) why="its claim is stale: no refresh for 15 minutes, or held 30 minutes with no result for 15" ;;
          stalled) why="it has only refreshed its claim, with no other post, for 90 minutes" ;;
          subset)
            why=
            only=$(printf '%s\n%s' "$bak" "$cur" | jq -sc add | route_subset "$DIRECT_ROUTE_LOGIN" | tr '\n' ' ' | sed 's/ *$//')
            [ -n "$only" ] || { supersede; continue; }
            echo "direct route: $name: running only $only, which ${owner:-the pull host} left to the cluster" >&2 ;;
          # The pull host still waits, but on Checks a run of only
          # some Checks marked pending and then lost (no run of
          # this commit is left here: a live or kept one never
          # reaches the gate). Nothing else would end them, and
          # the pull host keeps renewing its claim, so it never
          # goes stale: they run again, as a new hand-over. Not
          # while its vm run is unfinished.
          fresh)
            only=
            if ! [ "$f_vm" = 1 ]; then
              only=$(printf '%s\n%s' "$bak" "$cur" | jq -sc add | route_lost "$DIRECT_ROUTE_LOGIN" "$(date +%s)" | tr '\n' ' ' | sed 's/ *$//')
            fi
            [ -n "$only" ] || { supersede; continue; }
            why=
            echo "direct route: $name: the run of only $only was lost (pending 10 minutes, no run left); running them again" >&2 ;;
          # done: the commit's newest argo-ci/all is final, mostly
          # the pull host's own result. With no run of the
          # cluster's left (none reaches this gate), it is cached
          # in the pull host's own list ("phfinal"), so later
          # polls pass it unread and can be idle (#34): an Install
          # with the direct route on had every poll full while
          # such a head was open. Not for good, as a head CI
          # itself finished: the pull host can rerun it with no
          # run here, and that rerun may hand Checks over or let
          # its claim go stale. So it is read again once its PR
          # is updated, or ph_final_ttl seconds after this read
          # (#34 review of 176adf6d). Never "error": the pull
          # host retries those itself, maybe with no PR update.
          done)
            if printf '%s\n%s' "$bak" "$cur" | jq -se 'add | map(select(.context == "argo-ci/all"))
                | (max_by(.id) // {}).state // "" | IN("success", "failure")' >/dev/null 2>&1; then
              # The PR list the loop read (the prefetch's, or
              # its own plain call when the prefetch had none).
              # A PR head whose PR it does not hold is not
              # cached: with no updated_at, it would never match
              # the next poll's list (#34 spec review of f69c14d).
              _up=$(printf '%s' "$pulls" | jq -r --arg s "$sha" '[.[]? | select(.head.sha == $s) | .updated_at // ""] | max // ""' 2>/dev/null) || _up=
              case "$ref:$_up" in
                pull/*:) ;;
                *) jq -nc --arg s "$sha" --arg u "$_up" --argjson r "$ph_read" '{sha: $s, updated: $u, read: $r}' >>"$pfd/phfinal"
                  settle "$(printf '%s\n%s' "$bak" "$cur" | jq -sc add)" ;;
              esac
            fi
            supersede
            continue ;;
          *) supersede; continue ;;
        esac
        # A pull-only repo (direct-route-pull-only-repos): its
        # required argo-ci/all is pinned to the pull host's App,
        # so the cluster's result would never count, and its
        # takeover would fence the pull host off the head for
        # good. No takeover, whatever the reason: the head stays
        # the pull host's.
        if [ -n "$why" ] && route_pull_only "$repo"; then
          echo "direct route: not taking over $name from ${owner:-direct} ($why): $repo is pull-only (direct-route-pull-only-repos), only the pull host's argo-ci/all counts there" >&2
          supersede
          continue
        fi
        if [ -n "$why" ]; then
          takeover="cluster: took over from ${owner:-direct} $(date -u +%H:%M:%SZ)"
          echo "direct route: taking over $name from ${owner:-direct}: $why" >&2
        fi
      elif [ "$(printf '%s' "$cur" | jq length)" -eq 0 ] && route_pull_only "$repo"; then
        # A pull-only repo's new head is never claimed, however
        # long it waits: the pull host claims it when it has a
        # slot (in its backup window it may have none for an
        # hour; #1331).
        echo "direct route: $name is left for the pull host to claim: $repo is pull-only (direct-route-pull-only-repos), the cluster never claims it" >&2
        supersede
        continue
      elif [ "$(printf '%s' "$cur" | jq length)" -eq 0 ] && route_repo "$repo"; then
        [ -n "$seen_old" ] || { supersede; continue; }
        first=$(printf '%s' "$seen_new" | jq -r --arg s "$sha" '.[$s] // empty')
        if [ -z "$first" ]; then
          first=$(date +%s)
          seen_new=$(printf '%s' "$seen_new" | jq -c --arg s "$sha" --arg t "$first" '.[$s] = $t')
        fi
        if [ $(( $(date +%s) - first )) -lt "$ROUTE_GRACE" ]; then
          echo "direct route: $name waits for the pull host to claim it, first seen $(( $(date +%s) - first ))s ago" >&2
          supersede
          continue
        fi
        readback=1
      fi
    fi
    # The PR's current head (#1265). The PR list was read when the
    # poll began, a minute or more before this: a head the PR has
    # moved past since is neither claimed nor started, since its
    # clone could only fail ("has moved past") and the new head
    # would wait a whole poll behind it (3 Dec 2026: a takeover
    # ran a head its PR had moved past minutes before). With the
    # direct route on, the new head counts as having waited out
    # the grace, so the next poll claims it at once unless the
    # pull host has. Its PR's older runs still stop (supersede),
    # as when a head waits for the grace. Not a lost run, whose
    # pending Status this start ends; and a read that fails
    # changes nothing.
    if [ "$lost" = 0 ]; then
      case "$ref" in
        pull/[0-9]*)
          now_head=$(gh_api GET "/repos/$repo/pulls/${ref#pull/}" 2>/dev/null | jq -r '.head.sha // empty' 2>/dev/null) || now_head=
          if [ -n "$now_head" ] && [ "$now_head" != "$sha" ]; then
            echo "skip $name: PR ${ref#pull/} has moved on to $(printf '%s' "$now_head" | cut -c1-12); the next poll takes that head" >&2
            [ -z "$seen_new" ] || seen_new=$(printf '%s' "$seen_new" \
              | jq -c --arg o "$sha" --arg s "$now_head" --argjson due "$(( $(date +%s) - ROUTE_GRACE ))" \
                'del(.[$o]) | .[$s] = ([(.[$s] // empty | tonumber), $due] | min | tostring)')
            supersede
            continue
          fi ;;
      esac
    fi
    # The start bound (above): over it, the commit waits for a
    # later poll. Its PR's older runs still stop. A PR with
    # $FAST_LABEL is never held: CI's own fixes must not queue
    # behind the churn they fix (29 Nov 2026: 27 heads of one repo held
    # for 90 minutes, the self-heal PR among them). A held commit
    # gets "Queued" once, so its PR shows CI saw it; "Queued" counts
    # as not run (above), so a later poll starts it as usual. Not
    # on a direct-route repo, whose claim is "cluster: claimed".
    if [ "$START_CAP" -gt 0 ] && [ "${started_n:-0}" -ge "$START_CAP" ]; then
      if [ -n "${FAST_LABEL:-}" ] && printf '%s' "$h" \
          | jq -e --arg l "$FAST_LABEL" 'any(.labels // [] | .[]; . == $l)' >/dev/null 2>&1; then
        echo "start $name over the bound: its PR has $FAST_LABEL ($repo made $started_n runs in the last hour)" >&2
      else
        echo "hold $name: $repo made $started_n runs in the last hour (run-starts-per-hour $START_CAP); next poll" >&2
        # Only on a statuses read that worked: an empty $cur is
        # also a failed read, and "Queued" over a final would
        # make a finished commit run again.
        if { [ -z "${DIRECT_ROUTE_LOGIN:-}" ] || ! route_repo "$repo"; } && [ -n "$cur" ] \
            && ! printf '%s' "$cur" | jq -e 'any(.[]; .context == "argo-ci/all")' >/dev/null 2>&1 \
            && [ "$f_live" = 0 ]; then
          TARGET_URL= set_status "$repo" "$sha" pending argo-ci/all "Queued" >&2 \
            || echo "hold $name: couldn't mark it queued" >&2
        fi
        supersede
        continue
      fi
    fi
    # Argo's semaphores go by priority, then age. Urgent work
    # (a labelled PR, or a change to CI itself) goes first, then
    # CI Main, then Normal: everything else (run_priority).
    priority=$(run_priority "$repo" "$ref" "$sha" "$(printf '%s' "$h" | jq -c '.labels // []')")
    # A run waits for a slot with nothing on GitHub, so the PR
    # looked dead. Never over another argo-ci/all status. If it
    # can't be posted, the start waits for the next poll: once
    # the run exists, nothing posts it.
    st=$(gh_api GET "/repos/$repo/commits/$sha/status?per_page=100") \
      || { echo "skip $name: can't read its statuses" >&2; continue; }
    if [ "$lost" = 1 ]; then
      TARGET_URL="$RUN_URL/$name" set_status "$repo" "$sha" pending argo-ci/all "Queued again: its run was lost" >&2 \
        || { echo "skip $name: couldn't mark it queued again" >&2; continue; }
      echo "reconcile $name: argo-ci/all was pending with no run; queued again" >&2
    elif [ -n "$takeover" ]; then
      TARGET_URL="$RUN_URL/$name" set_status "$repo" "$sha" pending argo-ci/all "$takeover" >&2 \
        || { echo "skip $name: couldn't post its takeover" >&2; continue; }
    elif ! printf '%s' "$st" | jq -e 'any(.statuses[]; .context == "argo-ci/all")' >/dev/null \
        || held_at=$(printf '%s' "$st" | jq -er '[.statuses[] | select(.context == "argo-ci/all"
            and .description == "Queued" and (.target_url // "") == "")][0].created_at
            | fromdateiso8601'); then
      # No argo-ci/all yet, or only the start bound's "Queued"
      # (no link): this is the commit's first record. A held
      # commit was noticed when it was held, so its Time to
      # Notice runs to that post, and its run link goes on now.
      # Before the read-back it is a claim, so the pull host's own
      # read-back sees it too and both sides agree on the owner.
      q=Queued
      [ "$readback" = 0 ] || q="cluster: claimed $(date -u +%H:%M:%SZ)"
      TARGET_URL="$RUN_URL/$name" set_status "$repo" "$sha" pending argo-ci/all "$q" >&2 \
        || { echo "skip $name: couldn't mark it queued" >&2; continue; }
      # The commit's first record: Time to Notice, push to now.
      noticed=${held_at:-$(date +%s)}
      pushed=$(push_time "$repo" "$sha" "$ref")
      case "$pushed" in
        "" | *[!0-9]*) pushed= ;;
        *) notice=$(( noticed > pushed ? noticed - pushed : 0 )) ;;
      esac
      # A push more than a day old is an old head recorded for
      # the first time (a newly watched repo, a head with no
      # earlier record), not a slow notice (#894): neither Time
      # to Notice nor, through pushed-at, Time to Feedback from
      # the push counts it.
      if [ -n "$notice" ] && [ "$notice" -gt "$NOTICE_MAX_SECONDS" ]; then
        echo "first record of $name: pushed ${notice}s ago, too old to count for Time to Notice" >&2
        notice= pushed=
      fi
    fi
    # The read-back (direct route): the pull host may have claimed
    # the commit in the same moment. The lowest id wins, as the
    # pull host reads it.
    if [ "$readback" = 1 ]; then
      rb=$(ci_statuses "$repo" "$sha" "$who") \
        || { echo "skip $name: can't read its statuses back" >&2; continue; }
      o=$(printf '%s' "$rb" | route_owner)
      # Only a read-back that shows the cluster's own claim as
      # the owner starts it. GitHub's list can lag a post: a
      # read-back that shows no claim at all may be missing an
      # older pull host claim too, and starting then ran the
      # commit twice (docs/argo-ci-invariants, finding F2). The
      # claim stays, so the next poll starts it as its own.
      if [ "$o" != cluster ]; then
        if [ -n "$o" ]; then
          echo "direct route: $o claimed $name as it was queued; leaving it to $o" >&2
        else
          echo "direct route: the read-back of $name doesn't show its claim yet; next poll" >&2
        fi
        supersede
        continue
      fi
      seen_new=$(printf '%s' "$seen_new" | jq -c --arg s "$sha" 'del(.[$s])')
    fi
    supersede
    started_n=$(( ${started_n:-0} + 1 ))
    echo "start $name for $repo $ref" >&2
    # A run after a takeover, now or earlier, is labelled so: once it
    # ends, its head is still read for late pull host posts.
    tko=
    if [ -n "$takeover" ] || { [ -n "${DIRECT_ROUTE_LOGIN:-}" ] && printf '%s' "$cur" | jq -e 'any(.[]; .context == "argo-ci/all"
        and ((.description // "") | startswith("cluster: took over from")))' >/dev/null 2>&1; }; then
      tko=1
    fi
    # The Run Record Attempt of this try: seconds since 2026-01-01,
    # also given to the run, so every step of it names the same one.
    attempt=$(( $(date +%s) - 1767225600 ))
    # Its Run Record Queued events and GitHub check run go in the
    # pool, beside the loop: nothing below reads them, and in
    # series each start held up the next head by several writes.
    # Not for a run of only some Checks: the pull host owns the
    # commit's record, and its Checks were Queued there already.
    case "$only:$ref" in
      :pull/[0-9]*) side_run start_side "$repo" "${ref#pull/}" "$sha" "$name" "$attempt" ;;
    esac
    # The run is made here, as soon as find decides (#1265). The
    # start step runs only once the whole find has ended, 3 to 5
    # minutes on (3 Dec 2026: a run came 3m20s after its
    # claim, by when its PR had moved on). It is the start
    # template's own Workflow (a test keeps the two equal); that
    # step still makes any run find couldn't, and a run that exists
    # already (409) is left as it is, as its create would leave it.
    made=
    if run_wf "$name" "$key" "$sha" "$pushed" "$tko" "$priority" "$repo" "$ref" "$attempt" "$only" \
        | kube -X POST -H "Content-Type: application/json" --data-binary @- "$url" >/dev/null 2>"$pf/made.err"; then
      made=1
      echo "made $name" >&2
    elif grep -q 'HTTP 409' "$pf/made.err"; then
      made=1
      echo "made $name: it exists already" >&2
    else
      cat "$pf/made.err" >&2
      echo "couldn't make $name here; the start step makes it" >&2
    fi
    out=$(printf '%s' "$out" | jq -c --arg repo "$repo" --arg name "$name" --arg key "$key" \
      --argjson priority "$priority" --argjson attempt "$attempt" --argjson h "$h" \
      --arg notice "$notice" --arg pushed "$pushed" --arg takeover "$tko" --arg only "$only" --arg made "$made" \
      '. + [$h + {repo: $repo, name: $name, key: $key, priority: $priority, attempt: $attempt,
          notice: $notice, pushed: $pushed, takeover: $takeover, only: $only, made: $made}]')
  done 6<"$pfd/heads.txt"
  # Head reconcile, history (#401): commits merged between two
  # polls were never a head, so they never got a run or a Status.
  # Walk the newest ten default-branch commits from the second
  # one back, no older than a day, and give each that CI never
  # looked at (no run, no argo-ci/ Status) a "Superseded" Status
  # that points at the newest commit's run, until one CI did
  # look at. That is one list and, once caught up, one Status read
  # per repo per poll.
  newest=
  # Not once the poll has used up its time.
  for c in $(over 200 || [ -e "$pfd/empty" ] || {
        if [ -s "$pfd/history" ]; then cat "$pfd/history"
        else gh_api GET "/repos/$repo/commits?sha=$branch&per_page=10"; fi; } \
      | jq -r --argjson now "$(date +%s)" '.[] | select(($now - (.commit.committer.date | fromdate)) < 86400) | .sha'); do
    [ -n "$newest" ] || { newest=$c; continue; }
    cname="ci-$(printf '%s' "$repo" | tr 'A-Z/_.' 'a-z---')-$(printf '%s' "$c" | cut -c1-12)"
    printf '%s\n' "$run_names" | grep -qxF "$cname" && break
    # The commit where the walk last stopped on CI's own Statuses
    # or the pull host's (the cache's "walked"): they are still
    # there, so it stops there again, unread (#34).
    if [ "$c" = "$(cat "$pfd/walked.old" 2>/dev/null)" ]; then echo "$c" >"$pfd/walked"; break; fi
    # Anything but a clean "CI never posted here" ends the walk, so
    # a failed read can't end a commit that has a result.
    # Every page, as ci_statuses reads them: CI's result may be
    # past the first hundred statuses of other bots.
    sts=$(if [ -s "$pfd/st-$c" ]; then cat "$pfd/st-$c"; else statuses_of "$repo" "$c"; fi) || break
    # The pull host's Statuses (the direct route) are never taken
    # away either: a commit only it posted on is recorded too.
    _sn=$(printf '%s' "$sts" | jq -r --arg me "$me" --arg b "${DIRECT_ROUTE_LOGIN:-}" 'if type != "array" then "unreadable"
        elif any(.[]; .creator.login == $me or ($b != "" and .creator.login == $b)) then "mine" else length end')
    [ "$_sn" != mine ] || echo "$c" >"$pfd/walked"
    [ "$_sn" = 0 ] || break
    nname="ci-$(printf '%s' "$repo" | tr 'A-Z/_.' 'a-z---')-$(printf '%s' "$newest" | cut -c1-12)"
    TARGET_URL="$RUN_URL/$nname" set_status "$repo" "$c" error argo-ci/all \
      "Superseded by $(printf '%s' "$newest" | cut -c1-12): never ran" >&2 \
      || { echo "reconcile: couldn't end $c" >&2; break; }
    echo "reconcile $repo: $c was merged between polls; ended as superseded by $newest" >&2
  done
}
# Repos are looked at as their reads land. While every repo so far
# is quiet (repo_quiet), no run has changed since the last full
# pass (runs_fp) and the cleanup has no work, they wait: if every
# repo turns out quiet, and no run is an orphan, the poll is idle
# and ends below without the loop, not_offered, cleanup and
# write_back (#34). The first repo that is not quiet makes it a
# full pass: that repo is looked at at once, then those that
# waited, and the rest as they land, as before.
stop= waiting= path=full
if [ -n "$runs_fp_old" ] && [ "$runs_fp" = "$runs_fp_old" ] && [ "$cleanup_due" = false ]; then
  if [ $(( $(date +%s) - full_old )) -lt 600 ]; then path=idle
  else echo "full pass: the last full pass is over 10 minutes old" >&2; fi
fi
[ "$path" = idle ] || ph_start
while [ -z "$stop" ] && read -r repo <&8 && [ "$repo" != . ]; do
  looked=$((looked + 1))
  if [ "$path" = idle ] && [ -e "$(pf_dir "$repo")/quiet" ]; then
    waiting="$waiting $repo"
    continue
  fi
  if [ "$path" = idle ]; then
    path=full
    echo "full pass: $repo has something new" >&2
    ph_start
  fi
  look_repo "$repo"
  for r in $waiting; do
    [ -z "$stop" ] || break
    look_repo "$r"
  done
  waiting=
done
# Every repo quiet: one more look, for orphans (the cleanup's
# first part), which only the keys and run names of every repo
# tell. Any, or a repo never handed over, and the waiting repos
# are looked at after all.
if [ "$path" = idle ]; then
  cat "$pf"/*/keys 2>/dev/null | awk '{ print $2 }' >"$pf/idle-keys"
  cat "$pf"/*/heads.txt 2>/dev/null | awk '{ print $3 }' >"$pf/idle-names"
  if [ "$looked" -lt "$(printf '%s\n' $repos | grep -c .)" ] || printf '%s' "$runs" | jq -e \
      --rawfile k "$pf/idle-keys" --rawfile n "$pf/idle-names" '
      def set: split("\n") | map(select(length > 0) | {(.): true}) | add // {};
      ($k | set) as $K | ($n | set) as $N
      | any(.[]; (.labels["argo-ci/head"] // "") != "" and ($K[.labels["argo-ci/head"]] | not)
          and ($N[.name] | not) and ($N[.labels["argo-ci/parent"] // ""] | not)
          and .labels["workflows.argoproj.io/completed"] != "true" and (.skip | not)
          # One started and told to stop already is left (as below).
          and (((.labels["workflows.argoproj.io/phase"] // "Pending") != "Pending"
            and .labels["argo-ci/stopped"] != null) | not))' >/dev/null; then
    path=full
    echo "full pass: a run may be an orphan, or a repo was not handed over" >&2
    ph_start
    for r in $waiting; do
      [ -z "$stop" ] || break
      look_repo "$r"
    done
  fi
fi
echo "$path" >/tmp/path
echo "poll path: $path" >&2
# The starts' side work and the older runs ended (supersede) are
# still in the pool, and maybe reads the loop never got to: wait
# for them, then close it.
wait
exec 9>&- 8<&- 7>&-
# reads_done ended early (it is not meant to): the repos it never
# handed over wait for the next poll.
if [ "$seen_all" = 1 ] && [ "$looked" -lt "$(printf '%s\n' $repos | grep -c .)" ]; then
  echo "only $looked repos were looked at; the rest wait for the next poll" >&2
  seen_all=0
fi
# Jobs that lost events side by side each added a line; the
# count each wrote can be short (record_failed).
if [ -s "${RECORD_FAILURES_FILE:-/tmp/record-failures}.log" ]; then
  wc -l <"${RECORD_FAILURES_FILE:-/tmp/record-failures}.log" | tr -d ' ' >"${RECORD_FAILURES_FILE:-/tmp/record-failures}"
fi
# The loop ran beside the reads, so its phases end where they
# did: prefetch when the last repo's own reads landed, statuses
# when its Statuses did, and loop is the time the loop took after
# that. They still add up to the poll's time.
phase_at() { echo $(( $2 - phase_t )) >"/tmp/phase-$1"; phase_t=$2; }
_t=$(date +%s)
_tp=$(cat "$pf/t-prefetch" 2>/dev/null) || _tp=
_ts=$(cat "$pf/t-statuses" 2>/dev/null) || _ts=
phase_at prefetch "${_tp:-${_ts:-$_t}}"
phase_at statuses "${_ts:-$_t}"
# An idle poll has no loop, not_offered, cleanup or write_back
# phase: their outputs keep "none", so they are not sampled, and
# ci_poller_polls_total counts the poll by its path.
[ "$path" = idle ] || phase_end loop
# What GitHub answered the prefetch's cached reads (#893): 304 is an
# ETag hit (#838), which costs no rate limit; a PR list or a commit the poll
# did not ask for (read_pulls, read_commit) is not counted. And how many
# repos had a token, and of those how many have no open PR.
c200=0 c304=0 cother=0 polled=0 zero_prs=0
for repo in $repos; do
  _d=$(pf_dir "$repo")
  [ -s "$_d/token" ] || continue
  polled=$((polled + 1))
  [ "$(jq -r 'if type == "array" then length else -1 end' "$_d/pulls" 2>/dev/null)" != 0 ] || zero_prs=$((zero_prs + 1))
  for part in repo pulls commit; do
    [ -e "$_d/$part.code" ] || continue
    case "$(cat "$_d/$part.code")" in
      skipped) ;;
      200) c200=$((c200 + 1)) ;;
      304) c304=$((c304 + 1)) ;;
      *) cother=$((cother + 1)) ;;
    esac
  done
done
echo "$c200" >/tmp/requests-200; echo "$c304" >/tmp/requests-304; echo "$cother" >/tmp/requests-other
echo "$(printf '%s\n' $repos | grep -c .)" >/tmp/repos-watched; echo "$polled" >/tmp/repos-polled; echo "$zero_prs" >/tmp/repos-zero-prs
echo "github answers: $c200 full, $c304 not modified, $cother other; $polled repos polled, $zero_prs with no open PR" >&2
# The open PRs the 30-day quiet skip (#838) named this poll.
stale_prs=0
for repo in $repos; do
  _d=$(pf_dir "$repo")
  # An idle poll's loop never ran: count them from the PR list.
  [ -e "$_d/stale" ] || [ ! -s "$_d/pulls" ] || pr_stale "$repo" <"$_d/pulls" | awk '{ print $1 }' | jq -sc . >"$_d/stale" || true
  _n=$(jq 'length' "$_d/stale" 2>/dev/null) || _n=0
  stale_prs=$((stale_prs + ${_n:-0}))
done
echo "$stale_prs" >/tmp/stale-prs
if [ "$path" = full ]; then
# Not Offered: the open PRs of a repo CI can see but has no Check
# for. Nothing else reads them, so this is only for the Run
# Record, and it waits for the time that is left.
if record_on; then
  # From the list this poll began with, never a new one (#54: this step
  # waited out an empty installation until the pod was killed).
  # A repo with nothing open (OPEN 0) has none.
  for r in $(awk '$3 != "1" && $8 != "0" { print $4 }' "$GH_CALLS/repos" 2>/dev/null); do
    over 240 && break
    printf '%s\n' "$repos" | grep -qxiF "$r" && continue
    ! gh_skip "$r" || continue
    TOKEN=$(installation_token "$r") || continue
    gh_api GET "/repos/$r/pulls?state=open&per_page=100" 2>/dev/null \
      | jq -r '.[] | "\(.number) \(.head.sha)"' >/tmp/np.list 2>/dev/null || continue
    notoffered "$r" repo_not_watched "CI has no Check for this repo, so it is not watched" </tmp/np.list
  done
  tok_repo=
fi
phase_end not_offered
# Orphans: unfinished runs of a PR that was closed or merged, or
# of a repo or branch no longer watched. supersede only looks at
# open PRs and the default branch, so these waited in the queue
# for ever (a run of #173's older head, still queued at priority
# 2 hours after the merge, 16 Oct). Only when every repo was read
# in full: a failed read must not make every run an orphan. A
# queued one is deleted (its PR is gone, so nobody reads its
# "Queued"); a started one is stopped, so its exit handler ends
# its statuses. Not runs marked argo-ci/janitor=skip, nor hand
# runs (no argo-ci/head), nor the run of a commit that is a head
# now under another key (a PR head pushed to the default branch
# as it is keeps its PR's key). A stopped run still queued is
# deleted too, as supersede does: Argo would keep it in the queue.
if [ "$seen_all" = 1 ] && [ -s "$pf/keys" ] && ! over 270; then
  # The keys are hashed already (heads_table).
  live=$(jq -Rsc 'split("\n") | map(select(length > 0))' "$pf/keys")
  names=$(jq -Rsc 'split("\n") | map(select(length > 0))' "$pf/names")
  for o in $(printf '%s' "$runs" | jq -c --argjson live "$live" --argjson names "$names" '.[]
      | select((.labels["argo-ci/head"] // "") != ""
        and (.labels["argo-ci/head"] as $k | $live | index($k) | not)
        and (.name as $n | $names | index($n) | not)
        and ((.labels["argo-ci/parent"] // "") as $p | $names | index($p) | not)
        and .labels["workflows.argoproj.io/completed"] != "true" and (.skip | not))
      | {name, rv: .resourceVersion,
         queued: ((.labels["workflows.argoproj.io/phase"] // "Pending") == "Pending"),
         stopped: (.labels["argo-ci/stopped"] != null)}'); do
    over 300 && break
    old=$(printf '%s' "$o" | jq -r .name)
    if [ "$(printf '%s' "$o" | jq .queued)" = true ] \
        && clear_waiting "$old" "$(printf '%s' "$o" | jq -r .rv)" "PR closed or branch gone" "$RUN_URL/$old"; then
      echo "deleted $old: still queued, and its PR or branch is gone" >&2
      continue
    fi
    [ "$(printf '%s' "$o" | jq .stopped)" = false ] || continue
    kube -X PATCH -H "Content-Type: application/merge-patch+json" \
      -d '{"metadata":{"labels":{"argo-ci/stopped":"true"},"annotations":{"argo-ci/stop-reason":"pr-closed"}},"spec":{"shutdown":"Stop"}}' \
      "$url/$old" >/dev/null && echo "stopped $old: its PR or branch is gone" >&2 \
      || echo "couldn't stop $old" >&2
  done
fi
# Runs ci-janitor marked argo-ci/clear: told to stop while still
# queued, which Argo never acts on. Ended and deleted like a
# superseded run, with the reason it was told to stop (why
# above): "newer commit" or "PR closed or branch gone" for the
# Stops here, "cleared as hung" only for one ci-janitor stopped for
# its age. One already deleted above fails to read and is skipped.
for o in $(printf '%s' "$runs" | jq -c '.[]
    | select(.clear and (.skip | not) and .labels["workflows.argoproj.io/completed"] != "true"
      and (.labels["workflows.argoproj.io/phase"] // "Pending") == "Pending")
    | {name, rv: .resourceVersion, why}'); do
  over 300 && break
  old=$(printf '%s' "$o" | jq -r .name)
  case "$(printf '%s' "$o" | jq -r .why)" in
    newer-commit) _why="newer commit" ;;
    pr-closed) _why="PR closed or branch gone" ;;
    preempted) _why="stopped for an Urgent run" ;;
    hung) _why="cleared as hung" ;;
    *) _why="told to stop while still queued" ;;
  esac
  clear_waiting "$old" "$(printf '%s' "$o" | jq -r .rv)" "$_why" "$RUN_URL/$old" \
    && echo "deleted $old: ci-janitor marked it, and it still waits ($_why)" >&2
done
# Runs ci-janitor terminated after stopping them for an Urgent
# run (argo-ci/close-statuses, #1114), once they have ended:
# their Statuses are closed (close_terminated).
for o in $(printf '%s' "$runs" | jq -c '.[]
    | select(.close and (.skip | not) and .labels["workflows.argoproj.io/completed"] == "true")
    | {name, why}'); do
  over 300 && break
  old=$(printf '%s' "$o" | jq -r .name)
  case "$(printf '%s' "$o" | jq -r .why)" in
    preempted) _why="stopped for an Urgent run" ;;
    *) _why="terminated by ci-janitor" ;;
  esac
  close_terminated "$old" "$_why" \
    && echo "closed $old's Statuses: ci-janitor terminated it ($_why)" >&2
done
phase_end cleanup
fi
# Expire the flaky list (its exits and deadlines), then write back
# what changed: new and changed entries, and null for dropped
# ones. Never fails the poll.
if [ -n "$flaky_old" ]; then
  flaky_new=$(flaky_update "$flaky_new" - 0000000 '[]' "$(date +%s)") || flaky_new=
  if [ -n "$flaky_new" ] && [ "$(printf '%s' "$flaky_new" | jq -cS .)" != "$(printf '%s' "$flaky_old" | jq -cS .)" ]; then
    printf '%s' "$flaky_old" >"$pf/flaky.old"
    printf '%s' "$flaky_new" | jq -c 'map_values(tojson)' >"$pf/flaky.new"
    cm_write "$flaky_url" "$pf/flaky.old" "$pf/flaky.new" >/dev/null \
      && echo "flaky list: $(printf '%s' "$flaky_new" | jq -r '[to_entries[] | select(.value.state == "in") | .key] | "\(length) in: \(join(", "))"')" >&2 \
      || echo "couldn't write the flaky list; next poll" >&2
  fi
fi
# The poller cache, written back as the first sightings are: per
# watched repo, this poll's answers cut to what the next poll
# reads (the cache's shape is above), or its old entry if this
# poll read none; repos no longer watched are dropped. At most
# 512 KiB in all, so the ConfigMap stays well inside its 1 MiB:
# past that, the repos last in this poll's order go uncached
# and are read in full. Answers are what GitHub said, whatever
# the loop did with them, so a poll cut short still writes. What this
# poll could not read of a repo (its installation ran out of calls) stays
# as it was. FULL is when the last full pass ran.
write_cache() {
  [ -n "$cache_old" ] || return 0
  # The runs fingerprint first, so the size cap never drops it.
  # None when the Run Record was meant to get this pass's events
  # and did not (down, or an event lost): with no fingerprint the
  # next poll is full, so its Not Offered events go out again.
  _rfp=$runs_fp
  [ -z "$record_want" ] || record_on || { _rfp=; echo "run-record: events lost this pass; the next poll is a full pass" >&2; }
  cache_new=$({ [ -z "$_rfp" ] || jq -nc --arg v "$_rfp" '{key: "_runs", value: $v}'
    # When the full pass ran: the next polls are idle only for
    # 10 minutes after it.
    jq -nc --arg v "$1" '{key: "_full", value: $v}'
    [ ! -s "$GH_CALLS/repos" ] || jq -Rsc '{key: "_repos", value: (split("\n") | map(select(length > 0)) | tojson)}' "$GH_CALLS/repos"
    for repo in $repos; do
      d=$(pf_dir "$repo") cf=$(pf_cache "$repo")
      if [ -s "$d/repo" ]; then
        { # Its entry as it was, under what this poll read; a history
          # never outlives its commit.
          jq -c "$({ [ -s "$d/commit" ] || [ -e "$d/empty" ]; } && echo 'del(.history)' || echo .)" "$cf" 2>/dev/null || :
          for part in repo pulls commit history; do
            [ -s "$d/$part" ] || continue
            if [ "$part" = pulls ]; then
              { pulls_lite <"$d/pulls"; if [ -s "$d/list" ]; then cat "$d/list"; else jq -c '.pulls | {row, read, moved}' "$cf" 2>/dev/null; fi; } \
                | jq -sc --arg e "$(cat "$d/pulls.etag" 2>/dev/null)" '{pulls: ({etag: $e, body: .[0]} + (.[1] // {}))}'
              continue
            fi
            jq -c --arg p "$part" --arg e "$(cat "$d/$part.etag" 2>/dev/null)" '
              def lite: {sha, commit: {committer: {date: .commit.committer.date}}};
              {($p): {etag: $e, body: (
                  if $p == "repo" then {default_branch}
                  elif $p == "commit" then lite
                  else map(lite) end)}}' "$d/$part" \
              | if [ "$part" = commit ] && [ -s "$d/commit.at" ]; then jq -c --slurpfile at "$d/commit.at" '.commit += $at[0]'; else cat; fi
          done
          [ ! -e "$d/empty" ] || [ ! -s "$d/commit.at" ] || jq -c '{commit: ({empty: true} + .)}' "$d/commit.at"
          if [ -e "$d/final" ]; then jq -Rsc '{final: (split("\n") | map(select(length > 0)) | unique)}' "$d/final"
          else jq -c '{final: (.final // [])}' "$cf" 2>/dev/null; fi
          if [ -e "$d/phfinal" ]; then jq -sc '{phfinal: unique_by(.sha)}' "$d/phfinal"
          else jq -c '{phfinal: (.phfinal // [])}' "$cf" 2>/dev/null; fi
          # The settled ones among those two lists: found now, or before.
          if [ -e "$d/final" ]; then
            { jq -c '.settled // {}' "$cf" 2>/dev/null || :; cat "$d/settled"; } | jq -sc --rawfile f "$d/final" --slurpfile p "$d/phfinal" '
              (($f | split("\n")) + ($p | map(.sha)) | map({(.): true}) | add // {}) as $keep
              | {settled: (add // {} | with_entries(select($keep[.key])))}'
          fi
          if [ -s "$d/stale" ]; then jq -c '{stale: .}' "$d/stale"
          else jq -c '{stale: (.stale // [])}' "$cf" 2>/dev/null; fi
          # The history walk's last stop on CI's own Statuses.
          if [ -s "$d/walked" ]; then jq -Rc '{walked: (split("\n")[0])}' "$d/walked"
          else jq -c 'if .walked then {walked} else {} end' "$cf" 2>/dev/null; fi
        } | jq -sc --arg k "$(printf '%s' "$repo" | tr / .)" '{key: $k, value: (add | tojson)}'
      elif [ -s "$cf" ]; then
        jq -Rc --arg k "$(printf '%s' "$repo" | tr / .)" '{key: $k, value: .}' "$cf"
      fi
    done; } | jq -sc 'reduce .[] as $e ({}; if ([.[] | length] | add // 0) + ($e.value | length) > 524288 then .
        else .[$e.key] = $e.value end)') || cache_new=
  if [ -n "$cache_new" ] && [ "$(printf '%s' "$cache_new" | jq -cS .)" != "$(printf '%s' "$cache_old" | jq -cS .)" ]; then
    printf '%s' "$cache_old" >"$pf/cache.old"
    printf '%s' "$cache_new" >"$pf/cache.new"
    cm_write "$cache_url" "$pf/cache.old" "$pf/cache.new" \
        | jq -e '.metadata.name == "ci-poller-cache"' >/dev/null \
      || echo "poller cache: couldn't write ci-poller-cache; next poll reads in full what changed" >&2
  fi
}
if [ "$path" = full ]; then
# The first sightings (direct route), written back as the flaky
# list is: changed and new keys, and null for dropped ones.
if [ -n "$seen_old" ] && [ -n "$seen_new" ] \
    && [ "$(printf '%s' "$seen_new" | jq -cS .)" != "$(printf '%s' "$seen_old" | jq -cS .)" ]; then
  printf '%s' "$seen_old" >"$pf/seen.old"
  printf '%s' "$seen_new" >"$pf/seen.new"
  cm_write "$seen_url" "$pf/seen.old" "$pf/seen.new" \
      | jq -e '.metadata.name == "ci-first-seen"' >/dev/null \
    || echo "direct route: couldn't write ci-first-seen; next poll" >&2
fi
write_cache "$(date +%s)"
phase_end write_back
elif ls "$pf"/*/list.new >/dev/null 2>&1; then
  # An idle poll keeps when it read a PR list, and the row it read it
  # under, or every idle poll after it would read that list again.
  write_cache "$full_old"
fi
jq -sc . /tmp/stopped.jsonl >/tmp/stopped
printf '%s\n' "$out" | jq -c 'unique_by(.name)'
