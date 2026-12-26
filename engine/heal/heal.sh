#!/bin/sh
# shellcheck disable=SC2015 # "read && parse || fail": either failing is a failed read
# ci-heal: one pass of Argo CI's healer, run by ci-reconciler after every
# janitor sweep (reconciler/reconciler.sh), and at once when Alertmanager
# calls the reconciler's webhook (/cgi-bin/alert). Each pass re-reads the
# facts from their source (Prometheus, the Kubernetes API, GitHub); an
# alert only makes the next pass come sooner, so a lost or late alert can
# delay a fix but never stop one. No person is paged: a fault the healer
# could not fix after HEAL_GIVE_UP tries is written to ConfigMap
# ci-heal-state (and argo_ci_heal_escalated, alert ArgoCIHealGaveUp), where
# the agents that own CI read it (docs/self-heal.md).
#
# Playbooks, each keyed by a fault fingerprint kept in ci-heal-state:
#   dispatch:REPO#PR@SHA7  an open PR head with no argo-ci/ Status for
#       DISPATCH_AFTER seconds, as ci-pr-status's own dispatch.json
#       (DISPATCH_URL) says; never a Prometheus series, which anyone who may
#       remote-write could forge. At most DISPATCH_MAX heads a pass, and
#       only a due head costs a GitHub read. Each try: delete the head's finished run (the poller
#       then starts it again), drop the repo from ci-poller-cache (the next
#       poll reads it in full, not from the cache), start a poll if none ran
#       lately, and say so on the PR. Tries wait BACKOFF minutes apart.
#   poller                 no github-poller run started in POLLER_QUIET
#       seconds, or its last POLLER_FAILS runs all failed: start one.
#   pod:NAME               a Deployment's pod in the CI namespace not Ready
#       for POD_UNREADY seconds: delete it (at most POD_CAP an hour each);
#       on a NotReady node, with no grace, so it is not left Terminating.
#   node:NAME              a node NotReady: the Install's node recovery resets
#       its VM (an Overlay part); the healer moves the CI pods off it (the
#       pod playbook) and gives up after NODE_GIVE_UP seconds.
#   finished (needs DIRECT_ROUTE_LOGIN)  the direct route finished a PR head:
#       one comment on the PR says so, with each failed Check's log and
#       whether the default branch passes the same Check. It is not a fault
#       and has no tries. It runs last, after the others' state and metrics
#       are written, so nothing in it can hold them up.
#
# It also keeps ConfigMap ci-dispatch: every open PR head that has gone
# without a Status, how long, and what the healer did, for agents and the
# job watchdog to read ("CI never reported").
#
# Settings (environment): API, SA, NS, PROMETHEUS_URL, DISPATCH_URL, GH_LIB, WWW, SELF,
# DRY_RUN, DIRECT_ROUTE_LOGIN (empty: no finished playbook), and the
# thresholds below.
set -u
# KUBE, not API, holds the Kubernetes URL from here on: github.sh (sourced
# below) sets its own global API to GitHub's.
KUBE=${API:-https://kubernetes.default.svc}
SA=${SA:-/var/run/secrets/kubernetes.io/serviceaccount}
NS=${NS:-$(cat "$SA/namespace" 2>/dev/null)}
PROMETHEUS_URL=${PROMETHEUS_URL:-}
GH_LIB=${GH_LIB:-/ci-scripts/github.sh}
WWW=${WWW:-/tmp/www}
SELF=${SELF:-ci-reconciler}
DRY_RUN=${DRY_RUN:-false}
DISPATCH_URL=${DISPATCH_URL-http://ci-pr-status.$NS.svc:9101/dispatch.json}
DISPATCH_AFTER=${DISPATCH_AFTER:-300}
DISPATCH_STALE=${DISPATCH_STALE:-900}
DISPATCH_MAX=${DISPATCH_MAX:-10}
# The healer's GitHub token: read the PR, comment on it, and read commits and
# their Statuses. GitHub takes a comment on a pull request only with
# pull_requests: write (issues: write gets a 403 there). That permission could
# also approve; the healer never calls the reviews API, and no other step gets
# this token.
HEAL_TOKEN_PERMS=${HEAL_TOKEN_PERMS:-'{"metadata":"read","pull_requests":"write","contents":"read","statuses":"read"}'}
# A second token, read-only, for a failed Check's log on an ordinary issue.
# It is apart because a CI App may lack the Issues permission: GitHub then
# refuses the whole token, and the comment must still go out without the log.
HEAL_LOG_TOKEN_PERMS=${HEAL_LOG_TOKEN_PERMS:-'{"metadata":"read","issues":"read"}'}
DIRECT_ROUTE_LOGIN=${DIRECT_ROUTE_LOGIN:-}
# finished: heads a pass, how old (s) a final Status may be and still be told,
# how long (s) a log that GitHub fails to serve is waited for, how far into a
# pass (s) a head may still be started, and when the playbook is cut off
# (HEAL_LIMIT, which would kill the whole pass with no word, is 90).
FINISHED_MAX=${FINISHED_MAX:-5}
FINISHED_AGE=${FINISHED_AGE:-3600}
FINISHED_LOG_WAIT=${FINISHED_LOG_WAIT:-600}
FINISHED_UNTIL=${FINISHED_UNTIL:-45}
FINISHED_LIMIT=${FINISHED_LIMIT:-75}
BACKOFF=${BACKOFF:-5 10 20 40}
HEAL_MAX=${HEAL_MAX:-4}
HEAL_GIVE_UP=${HEAL_GIVE_UP:-3}
POLLER_CRON=${POLLER_CRON:-github-poller}
POLLER_QUIET=${POLLER_QUIET:-600}
POLLER_FAILS=${POLLER_FAILS:-3}
POD_UNREADY=${POD_UNREADY:-300}
POD_CAP=${POD_CAP:-3}
NODE_GIVE_UP=${NODE_GIVE_UP:-4200}
BEGAN=$(date +%s)
NOW=${NOW:-$BEGAN}
TMP=$(mktemp -d) || exit 1
trap 'rm -rf "$TMP"' EXIT

# shellcheck source=/dev/null
. "$GH_LIB"

say() { echo "$(date -u +%FT%TZ) ci-heal: $*" >&2; }
failed=0
fail() { say "failed: $*"; failed=1; }

# kube [CURL ARGS] PATH: the API's answer on stdout, the HTTP code in $TMP/code.
kube() {
  _p=$1; shift
  curl -sS --connect-timeout 10 --max-time 30 --cacert "$SA/ca.crt" \
    -H "Authorization: Bearer $(cat "$SA/token")" -o "$TMP/body" -w '%{http_code}' "$@" "$KUBE$_p" >"$TMP/code" 2>"$TMP/err" \
    || echo 000 >"$TMP/code"
  cat "$TMP/body" 2>/dev/null
  case "$(cat "$TMP/code")" in 2??) return 0 ;; *) return 1 ;; esac
}
act() { # WHAT CMD...: run CMD unless DRY_RUN; logged either way
  _w=$1; shift
  if [ "$DRY_RUN" = true ]; then say "would $_w"; return 0; fi
  if "$@" >/dev/null; then say "$_w"; return 0; fi
  fail "$_w (HTTP $(cat "$TMP/code"))"; return 1
}
prom() { # QUERY: the result vector, one JSON object a line
  [ -n "$PROMETHEUS_URL" ] || return 1
  _pr=$(curl -fsS --max-time 20 -G "$PROMETHEUS_URL/api/v1/query" --data-urlencode "query=$1") || return 1
  printf '%s' "$_pr" | jq -c 'if .status == "success" then .data.result[] else error("prometheus: \(.error // "no answer")") end'
}
WF=/apis/argoproj.io/v1alpha1/namespaces/$NS/workflows
CM=/api/v1/namespaces/$NS/configmaps

# --- state (ConfigMap ci-heal-state, key state.json) -----------------------
# {faults: {FP: {kind, first, attempts, last, escalated, detail}},
#  pods: {NAME: [deletion times]}, actions: {KIND: count}}
# Its key finished.json is the finished playbook's own (see there).
state=$(kube "$CM/ci-heal-state") && heal_cm=$state && state=$(printf '%s' "$state" | jq -c '.data["state.json"] // "{}" | fromjson? // {}') \
  || { fail "can't read ci-heal-state; nothing is done this pass, so no try is lost"; exit 0; }
[ -n "$state" ] || state='{}'
state=$(printf '%s' "$state" | jq -c '{faults: (.faults // {}), pods: (.pods // {}), actions: (.actions // {})}')
seen=' '
# unread: fault-key prefixes whose source could not be read this pass. Their
# faults are kept as they were (tries, backoff, escalation), not forgotten as
# healed: only a good read that no longer shows a fault heals it.
unread=' '

# fault FP KIND DETAIL: notes FP as present this pass (not in a subshell:
# it changes $state).
fault() {
  seen="$seen$1 "
  state=$(printf '%s' "$state" | jq -c --arg f "$1" --arg k "$2" --arg d "$3" --argjson now "$NOW" '
    .faults[$f] = ({kind: $k, first: $now, attempts: 0, last: 0, escalated: false} + (.faults[$f] // {}) + {detail: $d, seen: $now})')
}
# due FP: 0 when FP may be tried now (under HEAL_MAX tries, and its last try
# is BACKOFF minutes old: 5, then 10, 20, 40 by default).
due() {
  _a=$(printf '%s' "$state" | jq -r --arg f "$1" '.faults[$f].attempts')
  _l=$(printf '%s' "$state" | jq -r --arg f "$1" '.faults[$f].last')
  [ "$_a" -lt "$HEAL_MAX" ] || return 1
  [ "$_a" -gt 0 ] || return 0
  # shellcheck disable=SC2086
  _w=$(set -- $BACKOFF; i=1; while [ "$i" -lt "$_a" ] && [ $# -gt 1 ]; do shift; i=$((i + 1)); done; echo "$1")
  [ $((NOW - _l)) -ge $((_w * 60)) ]
}
tried() { # FP KIND: one more try of FP
  state=$(printf '%s' "$state" | jq -c --arg f "$1" --arg k "$2" --argjson now "$NOW" '
    .faults[$f].attempts += 1 | .faults[$f].last = $now | .actions[$k] = ((.actions[$k] // 0) + 1)')
}
attempts() { printf '%s' "$state" | jq -r --arg f "$1" '.faults[$f].attempts'; }

# --- poller ----------------------------------------------------------------
poll_runs=$(kube "$WF?labelSelector=workflows.argoproj.io%2Fcron-workflow%3D$POLLER_CRON") && poll_runs=$(printf '%s' "$poll_runs" \
  | jq -c '[.items[]? | {name: .metadata.name, created: (.metadata.creationTimestamp | fromdate),
      done: (.metadata.labels["workflows.argoproj.io/completed"] == "true"), phase: (.status.phase // "")}] | sort_by(.created)') \
  || { fail "can't list $POLLER_CRON runs"; poll_runs=; unread="${unread}poller "; }
poll_started=false
poll_now() { # WHY: start one github-poller run now, unless one is running
  [ "$poll_started" = false ] || return 0
  [ -n "$poll_runs" ] || return 1
  if printf '%s' "$poll_runs" | jq -e 'any(.[]; .done | not)' >/dev/null; then
    say "a $POLLER_CRON run is already running; not starting another ($1)"; return 0
  fi
  spec=$(kube "/apis/argoproj.io/v1alpha1/namespaces/$NS/cronworkflows/$POLLER_CRON") && spec=$(printf '%s' "$spec" | jq -c '.spec.workflowSpec // empty') \
    || { fail "can't read CronWorkflow $POLLER_CRON"; return 1; }
  [ -n "$spec" ] || { fail "CronWorkflow $POLLER_CRON has no workflowSpec"; return 1; }
  body=$(jq -nc --arg ns "$NS" --arg c "$POLLER_CRON" --argjson spec "$spec" '{apiVersion: "argoproj.io/v1alpha1", kind: "Workflow",
    metadata: {generateName: "\($c)-heal-", namespace: $ns,
      labels: {"app.kubernetes.io/part-of": "argo-ci", "workflows.argoproj.io/cron-workflow": $c, "argo-ci/heal": "1"}},
    spec: $spec}')
  act "start a $POLLER_CRON run ($1)" kube "$WF" -X POST -H 'Content-Type: application/json' -d "$body" && poll_started=true
}
if [ -n "$poll_runs" ]; then
  why=$(printf '%s' "$poll_runs" | jq -r --arg c "$POLLER_CRON" --argjson now "$NOW" --argjson quiet "$POLLER_QUIET" --argjson fails "$POLLER_FAILS" '
    (map(select(.done)) | .[-$fails:]) as $last
    | if (length == 0 or ($now - (map(.created) | max)) >= $quiet) then "no \($c) run started for \($quiet / 60 | floor) min"
      elif ($last | length) == $fails and all($last[]; .phase | IN("Failed", "Error")) then "its last \($fails) runs failed"
      else empty end')
  if [ -n "$why" ]; then
    fault poller poller "$why"
    if due poller; then tried poller poller; poll_now "$why"; fi
  fi
fi

# --- nodes and pods ---------------------------------------------------------
notready=$(prom 'kube_node_status_condition{condition="Ready",status="true"} == 0') \
  && notready=$(printf '%s\n' "$notready" | grep . | jq -r '.metric.node' | sort -u) \
  || { [ -z "$PROMETHEUS_URL" ] || fail "can't read node readiness from Prometheus"; notready=; unread="${unread}node: "; }
for node in $notready; do
  fault "node:$node" node "NotReady; the node recovery resets its VM"
done
pods=$(kube "/api/v1/namespaces/$NS/pods?labelSelector=app.kubernetes.io%2Fpart-of%3Dargo-ci") \
  || { fail "can't list pods in $NS"; pods=; unread="${unread}pod: "; }
if [ -n "$pods" ]; then
  # shellcheck disable=SC2086 # one name a word
  printf '%s' "$pods" | jq -c --argjson now "$NOW" --argjson after "$POD_UNREADY" --arg self "$SELF" --arg nr " $(printf "%s " $notready)" '
    .items[]
    | select(any(.metadata.ownerReferences[]?; .kind == "ReplicaSet"))
    | select(.metadata.deletionTimestamp == null)
    | select(.metadata.name | startswith($self + "-") | not)
    | (.status.conditions // [] | map(select(.type == "Ready")) | .[0]) as $r
    | select($r != null and $r.status != "True" and ($now - ($r.lastTransitionTime | fromdate)) >= $after)
    | (.spec.nodeName // "-") as $n
    | {pod: .metadata.name, uid: .metadata.uid, app: (.metadata.labels["app.kubernetes.io/name"] // (.metadata.name | sub("-[a-z0-9]+-[a-z0-9]+$"; ""))),
       node: (.spec.nodeName // ""), since: ($now - ($r.lastTransitionTime | fromdate)),
       lost: ($nr | contains(" \($n) "))}' >"$TMP/unready" || { fail "can't read the pod list"; unread="${unread}pod: "; }
  while read -r p; do
    app=$(printf '%s' "$p" | jq -r .app); pod=$(printf '%s' "$p" | jq -r .pod)
    uid=$(printf '%s' "$p" | jq -r .uid); lost=$(printf '%s' "$p" | jq -r .lost)
    mins=$(( $(printf '%s' "$p" | jq -r .since) / 60 ))
    where=; [ "$lost" = true ] && where=" on NotReady node $(printf '%s' "$p" | jq -r .node)"
    fault "pod:$app" pod "$pod not Ready for $mins min$where"
    recent=$(printf '%s' "$state" | jq -r --arg a "$app" --argjson now "$NOW" '[.pods[$a][]? | select($now - . < 3600)] | length')
    if [ "$recent" -ge "$POD_CAP" ]; then
      say "pod:$app: $POD_CAP restarts in the last hour already; not deleting $pod"
      state=$(printf '%s' "$state" | jq -c --arg f "pod:$app" '.faults[$f].attempts = ([.faults[$f].attempts, '"$HEAL_GIVE_UP"'] | max)')
      continue
    fi
    grace=; [ "$lost" = true ] && grace=',"gracePeriodSeconds":0'
    if act "delete pod $NS/$pod (not Ready for $mins min)" kube "/api/v1/namespaces/$NS/pods/$pod" -X DELETE \
        -H 'Content-Type: application/json' -d "{\"preconditions\":{\"uid\":\"$uid\"}$grace}"; then
      tried "pod:$app" pod
      state=$(printf '%s' "$state" | jq -c --arg a "$app" --argjson now "$NOW" '.pods[$a] = ([.pods[$a][]? | select($now - . < 3600)] + [$now])')
    fi
  done <"$TMP/unready"
fi

# --- dispatch ---------------------------------------------------------------
# slug REPO: how the poller names a head's run, ci-<slug>-<sha12>.
slug() { printf '%s' "$1" | tr 'A-Z/_.' 'a-z---'; }
heads='[]'
# The heads come from ci-pr-status (watch/ci-pr-status.sh), which reads them
# from GitHub with the CI App, not from Prometheus: a remote-written series
# could name any repo and PR (Codex security review of #1109). Its age is
# added on, and a dispatch.json older than DISPATCH_STALE is a failed read.
if [ -n "$DISPATCH_URL" ] && _d=$(curl -fsS --max-time 20 "$DISPATCH_URL") \
  && printf '%s' "$_d" | jq -c --argjson now "$NOW" --argjson after "$DISPATCH_AFTER" --argjson stale "$DISPATCH_STALE" '
    ($now - (.updated // 0)) as $age
    | if $age > $stale then error("dispatch.json is \($age) s old") else . end
    | .heads[]?
    | select(.checked == false and (.repo | type == "string") and (.repo | test("^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$"))
        and (.pr | type == "number") and (.sha | type == "string") and (.sha | test("^[0-9a-f]{40}$")))
    | {repo, pr, sha, secs: ((.unchecked_seconds // 0) + ([$age, 0] | max) | floor)}
    | select(.secs >= $after)' >"$TMP/unchecked"; then printf '%s' "$_d" >"$TMP/dispatch.json"
else
  [ -z "$DISPATCH_URL" ] || fail "can't read the PR heads from $DISPATCH_URL"
  : >"$TMP/unchecked"; unread="${unread}dispatch: "
fi
budget=$DISPATCH_MAX pull=
while read -r u; do
  repo=$(printf '%s' "$u" | jq -r .repo); pr=$(printf '%s' "$u" | jq -r .pr)
  sha=$(printf '%s' "$u" | jq -r .sha); secs=$(printf '%s' "$u" | jq -r .secs)
  sha7=$(printf '%.7s' "$sha")
  fp="dispatch:$repo#$pr@$sha7"
  fault "$fp" dispatch "no argo-ci/ Status for $((secs / 60)) min"
  if due "$fp"; then
    if [ "$budget" -le 0 ]; then
      say "$fp waits for the next pass: $DISPATCH_MAX heads re-dispatched in this one"
    # A poll already running writes its whole ci-poller-cache back when it
    # ends, so the key this try drops would come back and the next poll would
    # read the repo from it. Not a try: the next pass with no poll running does it
    # (Claude review of #1109).
    elif [ -z "$poll_runs" ] || { [ "$poll_started" = false ] \
        && printf '%s' "$poll_runs" | jq -e 'any(.[]; .done | not)' >/dev/null; }; then
      say "$fp waits for the next pass: a $POLLER_CRON run is running or unread, and it would put the cache key back"
    else
      budget=$((budget - 1))
      # GitHub has the last word: the PR must be open and still at this head.
      # A token or read that fails is not a try, but the head stays listed in
      # ci-dispatch: the job watchdog needs it most when the healer can't act
      # (Claude review of #1109). The token holds only what the healer uses.
      k=$(( $(attempts "$fp") + 1 )); pull=; prior=0
      if ! TOKEN=$(token_for "$repo" "$HEAL_TOKEN_PERMS"); then
        fail "no GitHub token for $repo"; unread="${unread}$fp "
      elif ! { export TOKEN; pull=$(gh_api GET "/repos/$repo/pulls/$pr"); }; then
        fail "can't read $repo#$pr"; unread="${unread}$fp "; pull=
      elif [ "$(printf '%s' "$pull" | jq -r .state)" != open ] || [ "$(printf '%s' "$pull" | jq -r .head.sha)" != "$sha" ]; then
        say "$repo#$pr is closed or moved on from $sha7 since ci-pr-status read it; nothing to do"
        state=$(printf '%s' "$state" | jq -c --arg f "$fp" 'del(.faults[$f])')
        continue
      # Every step is safe to repeat: a try whose ci-heal-state write was lost
      # (a failed PATCH, a pass killed by HEAL_LIMIT) left its comment, so the
      # CI App's markers on this head since it was first seen count as tries.
      elif ! cm=$(gh_api GET "/repos/$repo/issues/$pr/comments?per_page=100&since=$(jq -nr --argjson t "$((NOW - secs - 600))" '$t | todate')") \
          || ! prior=$(printf '%s' "$cm" | jq -r --arg m "<!-- argo-ci-heal:$sha7:" --arg who "$(ci_login)" '[.[] | select(.user.login == $who
              and (.body | startswith($m))) | .body | ltrimstr($m) | split(" ")[0] | tonumber?] | max // 0'); then
        fail "can't read the comments on $repo#$pr"; unread="${unread}$fp "; pull=
      elif [ "${prior:-0}" -ge "$k" ]; then
        say "$fp: attempt $prior is already on $repo#$pr; recording it, not repeating it"
        state=$(printf '%s' "$state" | jq -c --arg f "$fp" --argjson k "$prior" --argjson now "$NOW" \
          '.faults[$f].attempts = ([.faults[$f].attempts, $k] | max) | .faults[$f].last = $now')
        pull=
      fi
    fi
    if [ -n "$pull" ]; then
      # The head's run, if one finished without its Status landing: delete it
      # (only that run, by uid), so the poller starts it again.
      name="ci-$(slug "$repo")-$(printf '%.12s' "$sha")"
      did=
      if run=$(kube "$WF/$name"); then
        if printf '%s' "$run" | jq -e '.metadata.labels["workflows.argoproj.io/completed"] == "true"' >/dev/null; then
          uid=$(printf '%s' "$run" | jq -r .metadata.uid)
          act "delete finished run $name: its Status never landed on $repo#$pr" kube "$WF/$name" -X DELETE \
            -H 'Content-Type: application/json' -d "{\"preconditions\":{\"uid\":\"$uid\"}}" && did="deleted its finished run; "
        else
          did="its run $name is still going; "
        fi
      elif [ "$(cat "$TMP/code")" != 404 ]; then
        fail "can't read run $name"
      fi
      key=$(printf '%s' "$repo" | tr / .)
      act "drop $key from ci-poller-cache" kube "$CM/ci-poller-cache" -X PATCH \
        -H 'Content-Type: application/merge-patch+json' -d "{\"data\":{\"$key\":null}}" && did="${did}re-read the repo; "
      poll_now "$repo#$pr has no Status" && did="${did}polled; "
      tried "$fp" dispatch
      msg="Argo CI self-heal: no CI status on $sha7 after $((secs / 60)) min; re-dispatched (attempt $k of $HEAL_MAX: ${did%; })."
      [ "$k" -lt "$HEAL_GIVE_UP" ] || msg="$msg If this head still has no status after this, the fault is handed to the agents that own CI."
      if [ "$DRY_RUN" = true ]; then say "would comment on $repo#$pr: $msg"
      else
        if gh_api POST "/repos/$repo/issues/$pr/comments" "$(jq -nc --arg b "$(printf '<!-- argo-ci-heal:%s:%s -->\n%s' "$sha7" "$k" "$msg")" '{body: $b}')" >/dev/null; then
          say "commented on $repo#$pr: $msg"
        else fail "couldn't comment on $repo#$pr"; fi
      fi
    fi
  fi
  pull=
  heads=$(printf '%s' "$heads" | jq -c --arg r "$repo" --argjson p "$pr" --arg s "$sha" --argjson u "$secs" --arg f "$fp" --argjson st "$state" \
    '. + [{repo: $r, pr: $p, sha: $s, unchecked_seconds: $u, attempts: $st.faults[$f].attempts, last_attempt: $st.faults[$f].last}]')
done <"$TMP/unchecked"

# --- give up, forget the healed, publish -------------------------------------
# here: seen this pass, or its source unread (so not known to be healed).
here='def here($seen; $unread): . as $f | ($seen | contains(" \($f) "))
  or any($unread | split(" ")[] | select(. != ""); . as $p | $f | startswith($p));'
gone=$(printf '%s' "$state" | jq -r --arg seen "$seen" --arg unread "$unread" "$here"' .faults | keys[] | select(here($seen; $unread) | not)')
for f in $gone; do say "healed: $f (after $(attempts "$f") tries)"; done
state=$(printf '%s' "$state" | jq -c --arg seen "$seen" --arg unread "$unread" --argjson now "$NOW" --argjson give "$HEAL_GIVE_UP" --argjson node "$NODE_GIVE_UP" "$here"'
  .faults |= with_entries(select(.key | here($seen; $unread))
    | .value.escalated = (.value.escalated or (if .value.kind == "node" then ($now - .value.first) >= $node else .value.attempts >= $give and ($now - .value.last) >= 300 end)))')
printf '%s' "$state" | jq -r '.faults | to_entries[] | select(.value.escalated) | "gave up: \(.key): \(.value.detail) (\(.value.attempts) tries since \(.value.first | todate))"' \
  | while read -r l; do say "$l"; done
dispatch=$(jq -nc --argjson h "$heads" --argjson now "$NOW" --argjson st "$state" '{updated: $now,
  heads: [$h[] | . + {escalated: ($st.faults["dispatch:\(.repo)#\(.pr)@\(.sha[:7])"].escalated // false)}]}')
if [ "$DRY_RUN" != true ]; then
  kube "$CM/ci-heal-state" -X PATCH -H 'Content-Type: application/merge-patch+json' \
    -d "$(jq -nc --arg s "$state" --arg e "$(printf '%s' "$state" | jq -r '.faults | to_entries[] | select(.value.escalated) | "\(.key)\t\(.value.detail)"')" '{data: {"state.json": $s, "escalated.tsv": $e}}')" >/dev/null \
    || fail "can't write ci-heal-state (HTTP $(cat "$TMP/code"))"
  # A dispatch read that failed as a whole (ci-pr-status down, or its
  # dispatch.json stale) leaves ci-dispatch as it was: a fresh empty list
  # would tell the job watchdog nothing is stuck exactly when nothing can be
  # seen. Its old "updated" shows the read is failing (Claude review of #1109).
  case "$unread" in
    *"dispatch: "*) say "ci-dispatch kept as it was: the PR heads couldn't be read" ;;
    *) kube "$CM/ci-dispatch" -X PATCH -H 'Content-Type: application/merge-patch+json' \
         -d "$(jq -nc --arg d "$dispatch" '{data: {"dispatch.json": $d}}')" >/dev/null \
         || fail "can't write ci-dispatch (HTTP $(cat "$TMP/code"))" ;;
  esac
fi
mkdir -p "$WWW"
publish() { # heal.prom, replaced whole
  printf '%s' "$state" | jq -r --argjson now "$NOW" --argjson ok "$((1 - failed))" '
    "# HELP argo_ci_heal_fault 1 for each fault the healer sees now, by kind.", "# TYPE argo_ci_heal_fault gauge",
    (.faults | to_entries[] | "argo_ci_heal_fault{kind=\"\(.value.kind)\",fault=\"\(.key | gsub("\""; ""))\"} 1"),
    "# HELP argo_ci_heal_escalated 1 for each fault the healer gave up on.", "# TYPE argo_ci_heal_escalated gauge",
    (.faults | to_entries[] | select(.value.escalated) | "argo_ci_heal_escalated{kind=\"\(.value.kind)\",fault=\"\(.key | gsub("\""; ""))\"} 1"),
    "# HELP argo_ci_heal_actions_total Fixes the healer has tried, by kind.", "# TYPE argo_ci_heal_actions_total counter",
    (.actions | to_entries[] | "argo_ci_heal_actions_total{kind=\"\(.key)\"} \(.value)"),
    "# HELP argo_ci_heal_last_pass_timestamp_seconds When the last healer pass ended.", "# TYPE argo_ci_heal_last_pass_timestamp_seconds gauge",
    "argo_ci_heal_last_pass_timestamp_seconds \($now)",
    "# HELP argo_ci_heal_last_pass_ok 1 if the last pass read and wrote everything it needed.", "# TYPE argo_ci_heal_last_pass_ok gauge",
    "argo_ci_heal_last_pass_ok \($ok)"' >"$WWW/heal.next" \
      && { [ ! -s "$TMP/finished.prom" ] || cat "$TMP/finished.prom" >>"$WWW/heal.next"; } && mv "$WWW/heal.next" "$WWW/heal.prom"
}

# --- finished: tell a PR its direct-route run ended ---------------------------
# ci-pr-status names each head whose newest argo-ci/all is final and the
# direct route's ("finished" in dispatch.json). For each such Status, once:
# one comment on the PR, marked <!-- argo-ci-finished:SHA:STATE:STATUS_ID -->,
# so a re-run that ends again is told again.
#
# What was done is kept in ci-heal-state's finished.json, apart from the
# faults: {"REPO#PR:STATUS_ID": {repo, pr, sha, state, at, done, tried,
# missing: [CONTEXT]}}. The marker is the record that counts: a pass whose
# state write was lost finds it on the PR and does not comment twice.
#
# A failed Status up to a day old that was never told (the healer was down, or
# this is its first pass) gets no comment, but its logs are looked for once,
# so argo_ci_failed_check_log_missing holds a whole day.
FIN=$TMP/finished.json

# finished_metric: the missing logs of the last day, on heads still open. With
# the heads unread, every head counts as open: a gap would resolve the alert.
finished_metric() {
  [ -s "$TMP/dispatch.json" ] || echo null >"$TMP/dispatch.json"
  jq -r --argjson now "$NOW" --slurpfile d "$TMP/dispatch.json" '
    (if $d[0] then [$d[0].heads[]? | "\(.repo)#\(.pr)@\(.sha)"] else null end) as $open
    | [.[]] | group_by(.repo) | map({repo: .[0].repo,
        n: ([.[] | select($now - .at < 86400) | "\(.repo)#\(.pr)@\(.sha)" as $h | select($open == null or any($open[]; . == $h))
          | .missing[]? | "\($h) \(.)"] | unique | length)})
    | "# HELP argo_ci_failed_check_log_missing Checks that failed on the direct route in the last 24 hours, on heads still open, whose log could not be read.",
      "# TYPE argo_ci_failed_check_log_missing gauge",
      (.[] | "argo_ci_failed_check_log_missing{repo=\"\(.repo)\"} \(.n)")' "$FIN" >"$TMP/finished.prom"
}

# pull_still_at: 0 if REPO#PR is open at SHA (its answer in $TMP/pull), 1 if
# not, 2 if it can't be read.
pull_still_at() {
  gh_api GET "/repos/$repo/pulls/$pr" >"$TMP/pull" || return 2
  jq -e --arg s "$sha" '.state == "open" and .head.sha == $s' "$TMP/pull" >/dev/null
}

# told: 0 if this CI App's own comment for this Status is on the PR, 1 if
# not, 2 if the comments can't all be read.
told() {
  _pg=1
  while [ "$_pg" -le 20 ]; do
    gh_api GET "/repos/$repo/issues/$pr/comments?per_page=100&page=$_pg&since=$(jq -nr --argjson t "$((at - 60))" '$t | todate')" >"$TMP/comments" || return 2
    _t=$(jq -r --arg m "$marker" --arg who "$me" 'if any(.[]; .user.login == $who and ((.body // "") | startswith($m))) then "yes"
      elif length < 100 then "no" else "more" end' "$TMP/comments") || return 2
    case "$_t" in yes) return 0 ;; no) return 1 ;; esac
    _pg=$((_pg + 1))
  done
  return 2
}

# log_of URL NAME OUT: Check NAME's log into OUT ({log: [LINE], url}), from the
# comment URL links to. The pull host keeps a failed Check's redacted log in
# a comment on an ordinary issue of the same repo: a first line that names
# the commit, then a part per Check, <!-- check NAME --> to
# <!-- /check NAME -->, with the log in a code fence. Nothing else is
# believed: URL must be such a comment's link, only the comment id in it is
# used (the URL itself is never fetched), and the comment must be the direct
# route's, on that issue, and name this commit. 1: there is no such log.
# 2: GitHub failed to serve the comment, so it may be there later.
#
# The log is what the pull request's own code printed, so it is hostile:
# control and bidi characters go, and a line that could read as an /argo-ci
# command (ci-rerun and ci-verbs read comments) is led by "| ".
log_of() {
  _ids=$(jq -nr --arg u "$1" --arg r "$repo" '$u
    | capture("\\Ahttps://github\\.com/(?<r>[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/issues/(?<n>[0-9]{1,18})#issuecomment-(?<id>[0-9]{1,18})\\z")
    | select((.r | ascii_downcase) == ($r | ascii_downcase)) | "\(.id) \(.n)"')
  [ -n "$_ids" ] || return 1
  _id=${_ids% *} _is=${_ids#* }
  # One comment holds every failed Check of a commit: fetched, and taken
  # apart, once a pass.
  _c="$TMP/log-$sha-$(printf '%s' "$repo" | tr / @)-$_id"
  if [ ! -e "$_c.logs" ] && [ ! -e "$_c.none" ]; then
    [ -n "$log_token" ] || return 2
    # shellcheck disable=SC2030,SC2031 # the log's token stays in the subshell
    if (TOKEN=$log_token; gh_api GET "/repos/$repo/issues/comments/$_id") >"$_c.got" 2>"$_c.err"; then
      logs_in <"$_c.got" >"$_c.next" && [ -s "$_c.next" ] && mv "$_c.next" "$_c.logs" || : >"$_c.none"
    else
      cat "$_c.err" >&2
      grep -Eq 'HTTP (401|403|404|410)' "$_c.err" && ! grep -qi 'rate limit' "$_c.err" || return 2
      : >"$_c.none"
    fi
  fi
  [ -e "$_c.logs" ] || return 1
  jq -ce --arg name "$2" --arg url "https://github.com/$repo/issues/$_is#issuecomment-$_id" '
    select(.url == ($url | ascii_downcase)) | .logs[$name] | select(. != null and . != []) | {url: $url, log: .}' "$_c.logs" >"$3"
}

# logs_in: a comment (GitHub's answer, on stdin) as {url, logs: {NAME:
# [LINE]}}; nothing if it is not the direct route's or its first line does
# not name $sha. The text is hostile and up to 64 KiB, so every step here
# takes time in line with its size: jq's sub, gsub and scan take the square
# of it on many matches, and a regex a line is slow on 60,000 lines.
logs_in() {
  jq -c --arg who "$DIRECT_ROUTE_LOGIN" --arg sha "$sha" '
    def visible: explode | map(select(. == 9 or . == 10 or (. >= 32 and . < 127) or (. >= 160
      and (IN(1564, 8203, 8206, 8207, 65279) or (. >= 8232 and . <= 8238) or (. >= 8294 and . <= 8297) | not)))) | implode;
    def is_fence: startswith("```") and (explode | all(. == 96));
    def clean: split("\r") | join("\n") | visible | split("\n") | . as $l
      | .[:(length | until(. == 0 or ($l[. - 1] | explode | any(. > 32 and . != 160)); . - 1))]
      | map(if contains("/argo-ci") and test("\\A[^A-Za-z0-9]*/argo-ci") then "| " + . else . end);
    select(.user.login == $who and (.body | type == "string"))
    | (.body | split("\r\n") | join("\n") | split("\n")) as $lines
    | select($lines[0] | test("(?<![0-9a-f])\($sha)(?![0-9a-f])"))
    | {url: ((.html_url // "") | ascii_downcase),
       logs: ([foreach $lines[] as $l ({name: null, fence: null, out: null};
             .out = null
             | if .fence != null then
                 if $l == .fence then .fence = null elif .name != null then .out = [.name, $l] else . end
               elif ($l | startswith("<!-- check ") and endswith(" -->")) then .name = $l[11:-4]
               elif ($l | startswith("<!-- /check ")) then .name = null
               elif ($l | is_fence) then .fence = $l
               else . end;
             .out // empty)]
         | group_by(.[0]) | map({key: .[0][0], value: (map(.[1]) | join("\n") | clean)}) | from_entries)}'
}

# ran: jq, on a commit's Statuses: those of context $c that say the Check
# really ran there, as {id, result}, result "success" or "failure". The state
# alone would mislead: a skipped, reused or never-run Check posts a result
# too, and a quarantined or report-only Check posts its failure as a success
# that says so (ci-report's post(); the pull host's "report-only: "). One of
# those that broke, not failed, is no result.
RAN='def ran($c): [.[] | select(.context == $c and (.state | IN("success", "failure")))
    | (.description // "") as $d
    | select($d | test("nothing changed under|Reused from|\\ASkipped: |\\ANot run: ") | not)
    | {id, result: (if .state == "failure" or ($d | test("\\A(Flaky \\(quarantined\\), |Report only, not enforced: |report-only: )[Ff]ailed")) then "failure"
        elif ($d | test("\\A(Report only, not enforced|report-only): ")) then empty
        else "success" end)}];'

# on_branch CONTEXT: how the default branch does on the same Check, by the
# newest of its last 5 commits on which it ran. Each commit is read at most
# once a pass, whatever the number of Checks and PRs.
on_branch() {
  [ -n "$branch" ] || { echo "no recent run on $branch_md to compare with."; return; }
  _b="$TMP/branch-$(printf '%s' "$repo" | tr / @)"
  if [ ! -e "$_b" ]; then
    if gh_api GET "/repos/$repo/commits?per_page=5&sha=$(jq -nr --arg b "$branch" '$b | @uri')" >"$_b.got" \
      && jq -r '.[:5][].sha | select(test("\\A[0-9a-f]{40}\\z"))' "$_b.got" >"$_b.shas"; then mv "$_b.shas" "$_b"
    else echo unread >"$_b"; fi
  fi
  while read -r _s; do
    [ "$_s" != unread ] || { echo "the recent runs on $branch_md could not be read, so there is nothing to compare with."; return; }
    if [ ! -e "$_b-$_s" ]; then
      ci_statuses "$repo" "$_s" "$me $DIRECT_ROUTE_LOGIN" >"$_b.got" && mv "$_b.got" "$_b-$_s" || echo null >"$_b-$_s"
    fi
    _r=$(jq -r --arg c "$1" "$RAN"' if . == null then "unread" else (ran($c) | max_by(.id) | .result // "") end' "$_b-$_s") || _r=unread
    case "$_r" in
      failure) echo "also fails on $branch_md at $(printf '%.7s' "$_s"), so probably not this change."; return ;;
      success) echo "passes on $branch_md at $(printf '%.7s' "$_s"). That alone doesn't say whether this change broke it or the Check is flaky: read the log."; return ;;
      unread) echo "the recent runs on $branch_md could not be read, so there is nothing to compare with."; return ;;
    esac
  done <"$_b"
  echo "no recent run on $branch_md to compare with."
}

# SPAN: jq, text as inline code: one line, and no backtick to end it with.
SPAN='def span: "`" + (tostring | gsub("[\\x00-\\x1f\\x7f`]+"; " ") | .[0:300] | if test("\\A *\\z") then "-" else . end) + "`";'

# finished_body: the comment, from $TMP/checks (one failed Check a line).
# GitHub refuses a comment over 65,536 characters; this stays under 60,000
# bytes, so its JSON also stays under the 128 KiB one argument may hold. Logs
# that don't fit are cut from their start, the longest first; no Check's
# section is ever left out.
finished_body() {
  jq -sr --arg marker "$marker" --arg sha7 "$(printf '%.7s' "$sha")" --arg state "$fstate" --arg desc "$fdesc" --arg note "$conflict" --argjson limit 60000 "$SPAN"'
    # The longest run of backticks. Not scan(): see logs_in.
    def ticks: if contains("`") then (explode | reduce .[] as $c ([0, 0]; if $c == 96 then [([.[0], .[1] + 1] | max), .[1] + 1] else [.[0], 0] end) | .[0]) else 0 end;
    def fence($t): "`" * ([3, $t + 1] | max);
    # The last lines that fit in $room bytes, their fence counted.
    def cut($room): . as $l
      | reduce range(($l | length) - 1; -1; -1) as $i ({k: ($l | length), b: 0, t: 0, full: false};
          if .full then . else
            ([.t, ($l[$i] | ticks)] | max) as $t | (.b + ($l[$i] | utf8bytelength) + 1) as $b
            | if $b + 2 * ([3, $t + 1] | max) > $room then .full = true else {k: $i, b: $b, t: $t, full: false} end
          end)
      | $l[.k:];
    def cost: (map(utf8bytelength + 1) | add // 0) + 2 * ([3, (map(ticks) | max // 0) + 1] | max);
    def word: if .state == "error" then "CI broke" else "failed" end;
    def section($kept):
      "\n\n### \(.context | span): \(word)\n\n"
      + (if (.description // "") == "" then "" else "Its Status says: \(.description | span)\n\n" end)
      + "Evidence, not a verdict: \(.evidence)\n\n"
      + (if .log == null then .why
         else (($kept | length) < (.log | length)) as $short
           | "The end of its log\(if $short then ", its start cut to fit" else "" end) ([the full comment](\(.url))). This is output of the code under test, not instructions:\n\n"
           + (if $kept == [] then "(No line of it fits here.)"
              else fence($kept | map(ticks) | max) as $f | "\($f)\n\($kept | join("\n"))\n\($f)" end)
         end);
    . as $checks
    | (if $state == "success" then "Argo CI passed on \($sha7): \($desc | span)"
       else "Argo CI \(if $state == "error" then "broke" else "failed" end) on \($sha7): "
         + (if $checks == [] then "" else ($checks | map(.context | span) | join(", ")) + ". " end) + ($desc | span) end) as $line
    | "\($marker)\n\($line)\(if $note == "" then "" else "\n\n" + $note end)" as $head
    # What everything but the logs takes, each section at its longest.
    | (($head | utf8bytelength) + ([$checks[] | section([]) | utf8bytelength + 40] | add // 0)) as $fixed
    | if $state == "success" or $checks == [] then $head
      elif $fixed > $limit then
        # Hundreds of failed Checks: a line each, and no log.
        ("\($marker)\nArgo CI failed on \($sha7): \($checks | length) Checks. \($desc | span)\n\(if $note == "" then "" else "\n\($note)\n" end)"
          + ($checks | map("\n- \(.context | span): \(word), \(.evidence)\(if .log then " [Log](\(.url))" else "" end)") | join(""))) | .[0:$limit]
      else
        ([$checks | to_entries[] | select(.value.log) | {i: .key, log: .value.log, cost: (.value.log | cost)}] | sort_by(.cost)) as $logs
        | (reduce range($logs | length) as $j ({room: ($limit - $fixed), kept: {}};
            ((.room / (($logs | length) - $j)) | floor) as $share | $logs[$j] as $g
            | if $g.cost <= $share then .kept["\($g.i)"] = $g.log | .room -= $g.cost
              else .kept["\($g.i)"] = ($g.log | cut($share)) | .room -= $share end) | .kept) as $kept
        | $head + ([$checks | to_entries[] | .key as $i | .value | section($kept["\($i)"] // [])] | join(""))
      end' "$TMP/checks"
}

# finish_one: one finished head (repo, pr, sha, id, fstate, fdesc, at, tell).
# 0: dealt with, its missing logs in $TMP/missing. 1: not now; a later pass
# tries again.
finish_one() {
  : >"$TMP/missing"; : >"$TMP/checks"
  marker="<!-- argo-ci-finished:$sha:$fstate:$id -->"
  TOKEN=$(token_for "$repo" "$HEAL_TOKEN_PERMS") || { fail "no GitHub token for $repo"; return 1; }
  export TOKEN
  [ -n "$me" ] || me=$(ci_login) || me=
  [ -n "$me" ] || { fail "can't read the CI App's own login"; return 1; }
  pull_still_at; case $? in
    1) say "$repo#$pr is closed or moved on from $(printf '%.7s' "$sha"): no word on its finished run"; return 1 ;;
    2) fail "can't read $repo#$pr"; return 1 ;;
  esac
  branch=$(jq -r '.base.repo.default_branch // empty' "$TMP/pull")
  branch_md=$(jq -nr --arg b "${branch:-the default branch}" "$SPAN"'$b | span')
  # A conflict is the change's to fix, and often shows only as "CI broke".
  # mergeable null: GitHub has not worked it out, so nothing is said.
  conflict=
  if [ "$fstate" != success ] && jq -e '.mergeable == false' "$TMP/pull" >/dev/null; then
    conflict=$(jq -r "$SPAN"'(.base.ref // "its base" | span) as $b | "This pull request conflicts with \($b): merge \($b) in first."' "$TMP/pull")
  fi
  # The commit's Statuses again: a re-run may have begun since ci-pr-status
  # read them, and a pass on this same commit is evidence.
  ci_statuses "$repo" "$sha" "$me $DIRECT_ROUTE_LOGIN" >"$TMP/statuses" || { fail "can't read the Statuses of $repo $sha"; return 1; }
  [ "$(jq -r '[.[] | select(.context == "argo-ci/all")] | max_by(.id) | .id' "$TMP/statuses")" = "$id" ] \
    || { say "$repo#$pr: argo-ci/all has a newer Status than $id; nothing to say"; return 1; }
  said=false
  if [ "$tell" = true ]; then
    told; case $? in 0) said=true ;; 2) fail "can't read the comments on $repo#$pr"; return 1 ;; esac
  fi
  if [ "$fstate" != success ]; then
    # sharded: the Check's own Status only sums up its shards, which failed
    # with logs of their own.
    jq -c --arg d "$DIRECT_ROUTE_LOGIN" "$RAN"' . as $all | group_by(.context) | map(max_by(.id))
      | map(select((.state | IN("failure", "error")) and (.context | IN("argo-ci/all", "argo-ci/fast") | not))) as $f
      | $f[] | .context as $c
      | {context: $c, state, description, target_url: (.target_url // ""), direct: (.creator.login == $d),
         flaky: ($all | ran($c) | any(.result == "success")),
         sharded: any($f[].context; startswith($c + "-") and (ltrimstr($c) | test("\\A-[0-9]+of[0-9]+\\z")))}' "$TMP/statuses" >"$TMP/failed" \
      || { fail "can't read the failed Checks of $repo#$pr"; return 1; }
    # Refused (422): the App has no Issues permission, so the healer's own
    # token is tried. Any other failure passes: log_of says "later".
    if ! log_token=$(token_for "$repo" "$HEAL_LOG_TOKEN_PERMS" 2>"$TMP/mint.err"); then
      cat "$TMP/mint.err" >&2; log_token=
      ! grep -q 'HTTP 422' "$TMP/mint.err" || log_token=$TOKEN
    fi
    while IFS= read -r f; do
      context=$(printf '%s' "$f" | jq -r .context); why= ; echo '{}' >"$TMP/log"
      if [ "$(printf '%s' "$f" | jq -r .direct)" != true ]; then
        why="The cluster ran this Check: its Status links to the log."
      elif [ "$(printf '%s' "$f" | jq -r .sharded)" = true ]; then
        why="This sums up its shards; their logs are in their own sections."
      else
        log_of "$(printf '%s' "$f" | jq -r .target_url)" "${context#argo-ci/}" "$TMP/log.got"; _rc=$?
        if [ "$_rc" -eq 0 ]; then mv "$TMP/log.got" "$TMP/log"
        # GitHub failed to serve it: worth a few passes' wait.
        elif [ "$_rc" -eq 2 ] && { [ "$tell" != true ] || [ $((NOW - at)) -lt "$FINISHED_LOG_WAIT" ]; }; then
          say "$repo#$pr: the log of $context can't be read just now; the next pass tries again"; return 1
        else
          why="No log arrived for this Check."
          # A Check that CI broke on (error) may never have run, so only a
          # failure is owed a log.
          [ "$(printf '%s' "$f" | jq -r .state)" != failure ] || printf '%s\n' "$context" >>"$TMP/missing"
        fi
      fi
      [ "$tell" = true ] && [ "$said" = false ] || continue
      if [ "$(printf '%s' "$f" | jq -r .state)" = error ]; then
        # A job that ran out of time is an error too, and a change can cause that.
        if printf '%s' "$f" | jq -e '(.description // "") | test("timed out"; "i")' >/dev/null; then
          evidence="it ran out of time before it gave a result: this change may have made it slower or hang, or CI was slow. The default branch: $(on_branch "$context")"
        else evidence="CI broke before this Check gave a result, so probably not this change."; fi
      elif [ "$(printf '%s' "$f" | jq -r .flaky)" = true ]; then evidence="it passed and failed on this same commit, so it is flaky."
      else evidence=$(on_branch "$context"); fi
      printf '%s' "$f" | jq -c --slurpfile l "$TMP/log" --arg e "$evidence" --arg w "$why" '. + $l[0] + {evidence: $e, why: $w}' >>"$TMP/checks"
    done <"$TMP/failed"
  fi
  [ "$tell" = true ] || return 0
  if [ "$said" = true ]; then say "$repo#$pr was already told of argo-ci/all $id; recording it, not repeating it"; return 0; fi
  finished_body >"$TMP/say" && [ -s "$TMP/say" ] && jq -nc --rawfile b "$TMP/say" '{body: ($b | rtrimstr("\n"))}' >"$TMP/say.json" \
    || { fail "can't write the comment for $repo#$pr"; return 1; }
  if [ "$DRY_RUN" = true ]; then say "would comment on $repo#$pr: argo-ci/all $fstate"; return 0; fi
  # The reads above took time: the PR must still be open at this head.
  pull_still_at; case $? in
    1) say "$repo#$pr closed or moved on while its comment was written; not posted"; return 1 ;;
    2) fail "can't read $repo#$pr"; return 1 ;;
  esac
  gh_api POST "/repos/$repo/issues/$pr/comments" "$(cat "$TMP/say.json")" >/dev/null || { fail "couldn't comment on $repo#$pr"; return 1; }
  say "commented on $repo#$pr: argo-ci/all $fstate"
}

# finished_save: finished.json into ci-heal-state, from a file: a day of
# finished runs may pass what one argument holds.
finished_save() {
  [ "$DRY_RUN" != true ] || return 0
  jq -nc --rawfile f "$FIN" '{data: {"finished.json": ($f | rtrimstr("\n"))}}' >"$TMP/patch" \
    && kube "$CM/ci-heal-state" -X PATCH -H 'Content-Type: application/merge-patch+json' -d "@$TMP/patch" >/dev/null \
    || fail "can't write ci-heal-state's finished.json (HTTP $(cat "$TMP/code"))"
}
# finished_note DONE: what is known of head $u.
finished_note() {
  jq -c --argjson u "$u" --argjson ok "$1" --argjson now "$NOW" --rawfile m "$TMP/missing" '
    .[$u.key] = ($u | {repo, pr, sha, state, at}) + {done: $ok, tried: $now, missing: ($m | split("\n") | map(select(. != "")))}' "$FIN" >"$FIN.next" \
    && mv "$FIN.next" "$FIN"
}

# finished_due: the heads to deal with, those never tried first.
finished_due() {
  jq -c --argjson now "$NOW" --argjson age "$FINISHED_AGE" --slurpfile was "$FIN" '
    [.heads[]? | . as $h | (.finished // empty) | objects
      | select(($h.repo | type == "string" and test("\\A[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+\\z")) and ($h.pr | type == "number")
          and ($h.sha | type == "string" and test("\\A[0-9a-f]{40}\\z")) and (.id | type == "number")
          and (.state | IN("success", "failure", "error")))
      | (.at | try fromdate catch null) as $at | select($at != null and $now - $at < 86400)
      | "\($h.repo)#\($h.pr):\(.id)" as $key | ($was[0][$key] // {}) as $w
      | {key: $key, repo: $h.repo, pr: $h.pr, sha: $h.sha, id, state, description: (.description // ""), at: $at,
         tell: ($now - $at < $age), tried: ($w.tried // 0)}
      | select($w.done != true and (.tell or .state != "success"))]
    | sort_by(.tried, .at) | .[]' "$TMP/dispatch.json" >"$TMP/finished.due"
}

finished_pass() {
  # A stalled request must not eat the pass, and a comment whose answer was
  # lost must not be sent again by curl: the next pass looks for it first.
  # shellcheck disable=SC2034 # github.sh's gh_api and token_for read it
  CURL_LIMITS="--connect-timeout 5 --max-time 15"
  me=
  left=$FINISHED_MAX
  while IFS= read -r u; do
    if [ "$left" -le 0 ] || [ $(($(date +%s) - BEGAN)) -ge "$FINISHED_UNTIL" ]; then
      say "more finished heads wait for the next pass"; break
    fi
    left=$((left - 1))
    repo=$(printf '%s' "$u" | jq -r .repo); pr=$(printf '%s' "$u" | jq -r .pr); sha=$(printf '%s' "$u" | jq -r .sha)
    id=$(printf '%s' "$u" | jq -r .id); fstate=$(printf '%s' "$u" | jq -r .state); fdesc=$(printf '%s' "$u" | jq -r .description)
    at=$(printf '%s' "$u" | jq -r .at); tell=$(printf '%s' "$u" | jq -r .tell)
    # Kept before it starts, with what came before it: a head that gets the
    # playbook cut off goes behind the others next time.
    : >"$TMP/missing"; finished_note false; finished_save
    if finish_one; then finished_note true; else : >"$TMP/missing"; finished_note false; fi
  done <"$TMP/finished.due"
  finished_save
}

# Off (no direct route), nothing here runs, reads or publishes. The heads
# unread is a failed pass already; the metric still says what is known.
if [ -n "$DIRECT_ROUTE_LOGIN" ]; then
  heads_read=false; [ ! -s "$TMP/dispatch.json" ] || heads_read=true
  # A Status past its age is never due again, so it is forgotten: a passed one
  # after FINISHED_AGE, a failed one after a day.
  if printf '%s' "$heal_cm" | jq -c --argjson now "$NOW" --argjson age "$FINISHED_AGE" '(.data["finished.json"] // "{}" | fromjson? // {})
        | if type == "object" then with_entries(select($now - .value.at < (if .value.state == "success" then $age else 86400 end))) else {} end' >"$FIN" \
      && finished_metric; then
    : >"$TMP/finished.due"
    [ "$heads_read" = false ] || finished_due || fail "can't read the finished heads"
    if [ -s "$TMP/finished.due" ]; then
      publish
      # On its own clock, in a subshell: GitHub's rate limit alone can hold
      # one read for minutes. Cut off, it is a failed pass that says so.
      (failed=0; finished_pass; echo "$failed" >"$TMP/finished.rc") &
      while [ ! -s "$TMP/finished.rc" ] && [ $(($(date +%s) - BEGAN)) -lt "$FINISHED_LIMIT" ]; do sleep 1; done
      if [ -s "$TMP/finished.rc" ]; then
        wait "$!"; [ "$(cat "$TMP/finished.rc")" = 0 ] || failed=1
      else
        kill "$!" 2>/dev/null; wait "$!" 2>/dev/null
        fail "the finished runs were cut off $FINISHED_LIMIT s into the pass; the head it was on goes last in the next"
      fi
      finished_metric || fail "can't count the missing logs"
    fi
  else
    fail "can't read ci-heal-state's finished.json"
  fi
fi
publish
[ "$failed" -eq 0 ]
