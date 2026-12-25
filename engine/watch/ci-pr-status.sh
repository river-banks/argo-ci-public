#!/bin/sh
# ci-pr-status: Prometheus metrics for the state of every open PR in the
# Watched Repos (pr-status.yaml), so the live board can show PR status
# without anyone opening GitHub. Every INTERVAL seconds it lists each
# Watched Repo's open PRs and reads the combined commit status of each head,
# and serves the numbers on :PORT/metrics.txt (busybox httpd serves .txt as
# text/plain, which Prometheus reads), and each head's dispatch state on
# :PORT/dispatch.json. It only reads: its tokens are limited
# to metadata, pull requests and commit statuses, all read. It never posts.
#
# It also says how long each head CI should have checked has gone without
# a single argo-ci/ Status from CI's own login (or the direct route's), for
# ArgoCIStatusesNotLanding: the end-to-end check that statuses really land
# on GitHub, whatever part of CI broke (#1063). A head counts as the poller
# would start it: a branch of the repo itself (not a fork), on a PR updated
# in the last STALE_PR_DAYS days. Its wait counts from the first read that
# saw it, kept in HEADS between reads (a restart starts the count again).
#
# With a direct route, each head whose newest argo-ci/all is final and the
# direct route's also says so in dispatch.json ("finished": the Status's id,
# state, time and description, and the Checks that failed), from the
# Statuses read above: no request of its own. The healer tells the pull
# request (heal/heal.sh, docs/self-heal.md).
#
# What can't have changed is not read again (#54): a PR list only when the
# repo list says something moved, for 5 minutes after, or 10 minutes on
# (pulls_due in github.sh), and a head's Statuses only 15 minutes on once
# they are final, unless its PR was updated in the last 10 minutes. An
# installation with no calls left is skipped until its reset, its repos
# reported as unread. argo_ci_github_calls_left_ratio says what each had.
#
# Settings (environment):
#   PORT, INTERVAL
#   STALE_PR_DAYS        the poller's quiet-PR cut (overlay stale-pr-days)
#   DIRECT_ROUTE_LOGIN   the direct route's login, whose Statuses count too
set -u
PORT=${PORT:-9101}
INTERVAL=${INTERVAL:-180}
WWW=${WWW:-/tmp/www}
STALE_PR_DAYS=${STALE_PR_DAYS:-30}
DIRECT_ROUTE_LOGIN=${DIRECT_ROUTE_LOGIN:-}
HEADS=${HEADS:-/tmp/pr-heads.json}
SEEN=${SEEN:-/tmp/pr-seen}

. /ci-scripts/github.sh

esc() { sed 's/\\/\\\\/g; s/"/\\"/g'; }

# finished_of: the newest argo-ci/all of a commit, if it is final and the
# direct route's, with each Check whose newest Status is failure or error;
# else null. Reads ci_statuses' list on stdin. argo-ci/fast is a sum, like
# argo-ci/all, not a Check.
finished_of() {
  jq -c --arg d "$DIRECT_ROUTE_LOGIN" '
    [.[] | objects] | group_by(.context) | map(max_by(.id))
    | (map(select(.context == "argo-ci/all")) | .[0]) as $a
    | if $a != null and $a.creator.login == $d and ($a.state | IN("success", "failure", "error"))
      then {id: $a.id, state: $a.state, at: $a.created_at, description: $a.description,
        failed: [.[] | select((.state | IN("failure", "error")) and (.context | IN("argo-ci/all", "argo-ci/fast") | not))
          | {context, state, description, target_url}]}
      else null end'
}

# One read, printed in Prometheus' text format. Fails (non-zero) if the
# Watched Repos can't be found, so a half-read never replaces a good one. A
# repo that can't be read says so in argo_ci_pr_status_repo_ok and its PRs
# are left out; the others still report.
scrape() {
  now=$(date +%s)
  # No call past half an hour, and none to an installation with none left.
  GH_DEADLINE=$(($(date +%s) + 1800))
  rm -f "$GH_CALLS/seen"
  mkdir -p "$SEEN"
  [ -s "$SEEN/rows" ] || : >"$SEEN/rows"
  rows=/tmp/pr-rows.json
  oks=/tmp/pr-oks.txt
  : >"$rows"
  : >"$oks"
  # A repo with Checks that CI can't see is named on stderr and makes
  # watched_repos return 2: report it as unreadable, so its PRs missing
  # from the board cannot look healthy.
  repos=$(watched_repos 2>/tmp/pr-lost.txt) || [ $? = 2 ] || return 1
  cut=$((now - STALE_PR_DAYS * 86400))
  [ -s "$HEADS" ] || echo '{}' >"$HEADS"
  heads=$(cat "$HEADS")
  who=
  sed -n 's/^not watched: \(.*\) has Checks but CI can.t see it$/\1 0/p' /tmp/pr-lost.txt >>"$oks"
  for repo in $repos; do
    ! gh_skip "$repo" || { printf '%s 0\n' "$repo" >>"$oks"; continue; }
    TOKEN=$(token_for "$repo" '{"metadata":"read","pull_requests":"read","statuses":"read"}') \
      || { printf '%s 0\n' "$repo" >>"$oks"; continue; }
    # The PR list as last read, and under what ("READ MOVED ROW").
    list=$SEEN/$(printf '%s' "$repo" | tr / _)
    row=$(repo_row "$repo") || row=
    was_read=0 was_moved=0 was_row= moved=$now
    [ ! -s "$list.at" ] || read -r was_read was_moved was_row <"$list.at"
    if [ -s "$list" ] && ! pulls_due "$row" "$was_row" "$was_read" "$was_moved" 600; then
      pulls=$(cat "$list")
    else
      pulls=$(gh_api GET "/repos/$repo/pulls?state=open&per_page=100") \
        || { printf '%s 0\n' "$repo" >>"$oks"; continue; }
      if [ -n "$row" ]; then printf '%s' "$pulls" >"$list" && printf '%s %s %s\n' "$now" "$moved" "$row" >"$list.at"; fi
    fi
    ok=1
    # CI's own login, once a read (the stopgap token's user needs $TOKEN),
    # and the direct route's. No login of its own: who stays empty, and any
    # argo-ci/ context counts.
    if [ -z "$who" ]; then
      me=$(ci_login 2>/dev/null) || me=
      [ -z "$me" ] || who="$me${DIRECT_ROUTE_LOGIN:+ $DIRECT_ROUTE_LOGIN}"
    fi
    for row in $(printf '%s' "$pulls" | jq -c --arg r "$repo" --argjson cut "$cut" '.[] | {n: .number, sha: .head.sha, draft: .draft, updated: (.updated_at | fromdate),
        polled: (((.head.repo.full_name // "") | ascii_downcase) == ($r | ascii_downcase) and (.updated_at | fromdate) >= $cut)}'); do
      sha=$(printf '%s' "$row" | jq -r .sha)
      # Final when last read, not long ago, and its PR quiet since: as it was.
      old=$(jq -c --arg r "$repo" --argjson row "$row" --argjson now "$now" 'select(.repo == $r and .n == $row.n and .sha == $row.sha
          and .updated == $row.updated and .draft == $row.draft and (.state | IN("success", "failure", "error")) and (.checked or ($row.polled | not))
          and $now - .read < 900 and $now - .updated >= 600) | . + {polled: $row.polled}' "$SEEN/rows" | head -n 1) || old=
      if [ -n "$old" ]; then printf '%s\n' "$old" >>"$rows"; continue; fi
      st=$(gh_api GET "/repos/$repo/commits/$sha/status?per_page=100") || { ok=0; continue; }
      state=$(printf '%s' "$st" | jq -r 'if .total_count == 0 then "none" else .state end') \
        || { ok=0; continue; }
      # Checked: an argo-ci/ Status from CI (or the direct route) is there.
      # The combined status has no poster, so its list is read only when an
      # argo-ci/ context is there at all. A failed read of that list counts
      # as checked: this alert must not page on its own blind spot.
      checked=true finished=null
      if [ "$(printf '%s' "$row" | jq -r .polled)" = true ]; then
        if ! printf '%s' "$st" | jq -e '[.statuses[]? | select(.context | startswith("argo-ci/")) | select(.context != "argo-ci/canary")] | length > 0' >/dev/null; then
          checked=false
        elif [ -n "$who" ]; then
          mine=$(ci_statuses "$repo" "$sha" "$who") || mine='[1]'
          [ "$(printf '%s' "$mine" | jq length)" -gt 0 ] || checked=false
          [ -z "$DIRECT_ROUTE_LOGIN" ] || finished=$(printf '%s' "$mine" | finished_of) || finished=null
        fi
      fi
      printf '%s\n%s\n' "$row" "${finished:-null}" | jq -sc --arg r "$repo" --arg s "$state" --argjson c "$checked" --argjson now "$now" '
        .[0] + {repo: $r, state: $s, checked: $c, read: $now} + (if .[1] == null then {} else {finished: .[1]} end)' >>"$rows"
    done
    printf '%s %s\n' "$repo" "$ok" >>"$oks"
  done
  cp "$rows" "$SEEN/rows"
  # Since when each head has been seen (repo#pr -> {sha, at}): a new head
  # starts now; a PR that closed, or a repo that wasn't read, is dropped.
  heads=$(jq -c --argjson now "$now" --argjson prev "$heads" -s '
      map({key: "\(.repo)#\(.n)", value: {sha, at: (($prev["\(.repo)#\(.n)"] // {}) as $p | if $p.sha == .sha then $p.at else $now end)}})
      | from_entries' "$rows") || return 1
  printf '%s' "$heads" >"$HEADS"
  # Per-PR dispatch state, served as /dispatch.json beside the metrics, for
  # the healer and the job watchdog: every open PR head, whether CI has
  # posted on it, and for how long it has gone without (docs/self-heal.md).
  jq -c -s --argjson now "$now" --argjson heads "$heads" '{updated: $now, heads: map(
      ($heads["\(.repo)#\(.n)"].at) as $at
      | {repo, pr: .n, sha, draft, polled, state, checked, first_seen: $at,
         unchecked_seconds: (if .checked then 0 else $now - $at end)}
        + (if .finished then {finished} else {} end))}' "$rows" >"$WWW/dispatch.next" || return 1
  jq -rn --argjson now "$now" --argjson left "$(gh_calls_left)" --slurpfile rows "$rows" --rawfile oks "$oks" --argjson heads "$heads" '
    def esc: tostring | gsub("\\\\"; "\\\\") | gsub("\""; "\\\"");
    def m(n; h): "# HELP \(n) \(h)", "# TYPE \(n) gauge";
    ($oks | split("\n") | map(select(. != "") | split(" ") | {repo: .[0], ok: .[1]})) as $repos
    | m("argo_ci_pr_checks"; "1 for each open PR in a Watched Repo, by the combined commit status of its head (success, pending, failure, error, none)."),
    ( $rows[] | "argo_ci_pr_checks{repo=\"\(.repo | esc)\",pr=\"\(.n)\",state=\"\(.state)\",draft=\"\(.draft)\"} 1" ),
    m("argo_ci_pr_updated_seconds"; "How long ago each open PR was last updated."),
    ( $rows[] | "argo_ci_pr_updated_seconds{repo=\"\(.repo | esc)\",pr=\"\(.n)\"} \($now - .updated)" ),
    m("argo_ci_pr_head_unchecked_seconds"; "How long each open PR head the poller should check has gone without an argo-ci/ Status from CI, since ci-pr-status first saw it."),
    ( $rows[] | select(.checked == false) | "argo_ci_pr_head_unchecked_seconds{repo=\"\(.repo | esc)\",pr=\"\(.n)\"} \($now - $heads["\(.repo)#\(.n)"].at)" ),
    m("argo_ci_pr_status_repo_ok"; "1 if the repo was read this time, 0 if its token or PR list failed (its PRs are then missing)."),
    ( $repos[] | "argo_ci_pr_status_repo_ok{repo=\"\(.repo | esc)\"} \(.ok)" ),
    m("argo_ci_github_calls_left_ratio"; "The lowest share of its hourly GitHub calls an installation of the CI App had left, as this control loop last saw it."),
    ( $left | to_entries[] | "argo_ci_github_calls_left_ratio{loop=\"ci-pr-status\",installation=\"\(.key | esc)\"} \(.value)" ),
    m("argo_ci_pr_status_updated_timestamp_seconds"; "When ci-pr-status last read the Watched Repos."),
    "argo_ci_pr_status_updated_timestamp_seconds \($now)"'
}

mkdir -p "$WWW"
: >"$WWW/metrics.txt"
echo '{"updated":0,"heads":[]}' >"$WWW/dispatch.json"
busybox-extras httpd -p "$PORT" -h "$WWW" || exit 1
while :; do
  if out=$(scrape); then
    printf '%s\n' "$out" >"$WWW/metrics.next" && mv "$WWW/metrics.next" "$WWW/metrics.txt"
    mv "$WWW/dispatch.next" "$WWW/dispatch.json"
  else
    # The old metrics stay, so argo_ci_pr_status_updated_timestamp_seconds
    # goes stale and the stale alert fires if this keeps failing.
    echo "$(date -u +%FT%TZ) read failed; keeping the last metrics" >&2
  fi
  sleep "$INTERVAL"
done
