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
#       poll reads it in full, not from a 304), start a poll if none ran
#       lately, and say so on the PR. Tries wait BACKOFF minutes apart.
#   poller                 no github-poller run started in POLLER_QUIET
#       seconds, or its last POLLER_FAILS runs all failed: start one.
#   pod:NAME               a Deployment's pod in the CI namespace not Ready
#       for POD_UNREADY seconds: delete it (at most POD_CAP an hour each);
#       on a NotReady node, with no grace, so it is not left Terminating.
#   node:NAME              a node NotReady: the Install's node recovery resets
#       its VM (an Overlay part); the healer moves the CI pods off it (the
#       pod playbook) and gives up after NODE_GIVE_UP seconds.
#
# It also keeps ConfigMap ci-dispatch: every open PR head that has gone
# without a Status, how long, and what the healer did, for agents and the
# job watchdog to read ("CI never reported").
#
# Settings (environment): API, SA, NS, PROMETHEUS_URL, DISPATCH_URL, GH_LIB, WWW, SELF,
# DRY_RUN, and the thresholds below.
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
# The healer's GitHub token: read the PR, comment on it. Nothing more.
HEAL_TOKEN_PERMS=${HEAL_TOKEN_PERMS:-'{"metadata":"read","pull_requests":"read","issues":"write"}'}
BACKOFF=${BACKOFF:-5 10 20 40}
HEAL_MAX=${HEAL_MAX:-4}
HEAL_GIVE_UP=${HEAL_GIVE_UP:-3}
POLLER_CRON=${POLLER_CRON:-github-poller}
POLLER_QUIET=${POLLER_QUIET:-600}
POLLER_FAILS=${POLLER_FAILS:-3}
POD_UNREADY=${POD_UNREADY:-300}
POD_CAP=${POD_CAP:-3}
NODE_GIVE_UP=${NODE_GIVE_UP:-4200}
NOW=${NOW:-$(date +%s)}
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
state=$(kube "$CM/ci-heal-state") && state=$(printf '%s' "$state" | jq -c '.data["state.json"] // "{}" | fromjson? // {}') \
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
    | select(.secs >= $after)' >"$TMP/unchecked"; then :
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
    # get the same 304. Not a try: the next pass with no poll running does it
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
  "argo_ci_heal_last_pass_ok \($ok)"' >"$WWW/heal.next" && mv "$WWW/heal.next" "$WWW/heal.prom"
[ "$failed" -eq 0 ]
