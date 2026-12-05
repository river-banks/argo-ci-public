#!/bin/sh
# ci-reconciler: runs the janitor's rules (janitor/janitor.sh) every
# INTERVAL seconds, from an always-on Deployment (reconciler.yaml), and
# serves how the last sweeps went on :PORT/metrics.txt for Prometheus.
# The 10-minute CronWorkflow (janitor.yaml) does the same work until this
# is proven; both are safe together because every action is a patch or a
# delete of one named object, and the janitor re-reads before it acts.
#
# Settings (environment):
#   JANITOR     the janitor script (default /janitor/janitor.sh); it reads
#               its own settings (NAMESPACES, STOP_AFTER, ...) from here
#   INTERVAL    seconds between the end of one sweep and the start of the next
#   NAMESPACES  the namespaces the janitor sweeps (also read once per sweep as a check)
#   PORT        metrics port; empty serves nothing (tests)
#   WWW         where metrics.txt is kept
#   ONCE        "true": one sweep, then exit (tests)
#   DEP_LIB     the reason classifier (default /reconciler/dep-reason.sh)
#   SWEEP_LIMIT seconds one sweep may take before it is killed (default 150,
#               under the alert's 3 minutes)
#   HEAL        the healer (default /reconciler/heal.sh, heal/heal.sh): one
#               pass after every sweep; empty runs none (tests)
#   HEAL_LIMIT  seconds one healer pass may take (default 90). The pass's
#               time counts toward the next INTERVAL, so a sweep plus a
#               full pass stays under ArgoCIReconcilerStale's 3 minutes
#
# Alertmanager's receiver for the Install's alerts is this pod's webhook,
# POST :PORT/cgi-bin/alert (alert-route in the Overlay): it only wakes the
# loop, so the next sweep and healer pass start within WAKE_POLL seconds
# instead of at the end of INTERVAL. The pass re-reads every fact itself; an
# alert is a hint, never an order.
set -u
JANITOR=${JANITOR:-/janitor/janitor.sh}
INTERVAL=${INTERVAL:-60}
PORT=${PORT-9100}
WWW=${WWW:-/tmp/www}
ONCE=${ONCE:-false}
SWEEP_LIMIT=${SWEEP_LIMIT:-150}
DEP_LIB=${DEP_LIB:-/reconciler/dep-reason.sh}
HEAL=${HEAL-/reconciler/heal.sh}
HEAL_LIMIT=${HEAL_LIMIT:-90}
WAKE_POLL=${WAKE_POLL:-5}
WAKE=$WWW/wake
# shellcheck source=watch/dep-reason.sh
. "$DEP_LIB"

# The image carries what the sweep needs; nothing is installed here.
for tool in curl jq; do
  command -v "$tool" >/dev/null || { echo "ci-reconciler: $tool is not in this image (an Overlay builds it, see engine/README.md; no package install at runtime)" >&2; exit 1; }
done

API=${API:-https://kubernetes.default.svc}
SA=${SA:-/var/run/secrets/kubernetes.io/serviceaccount}

# Can the sweep read and write what it clears? janitor.sh hides some list and
# patch failures (it exits 0), so a revoked token or a missing Role would
# otherwise look like a good sweep. Reads one run in each namespace, and
# keeps why it could not in dep_now (dep-reason.sh), the Kubernetes API
# dependency signal. Empty until the first check.
dep_now=
can_read() {
  for ns in ${NAMESPACES:-}; do
    _rt=$(mktemp) || return 1
    _code=$(curl -sS --max-time 20 --cacert "$SA/ca.crt" -H "Authorization: Bearer $(cat "$SA/token")" \
      -o "$_rt" -w '%{http_code}' "$API/apis/argoproj.io/v1alpha1/namespaces/$ns/workflows?limit=1")
    dep_now=$(dep_reason "$?" "$_code" "$(head -c 2000 "$_rt")")
    rm -f "$_rt"
    [ "$dep_now" = ok ] || { echo "ci-reconciler: can't read runs in $ns: $dep_now (HTTP $_code)" >&2; return 1; }
  done
  dep_now=ok
}

ok=0
failed=0
last_ok=""
last_duration=0

# metrics.txt, replaced whole so a scrape never sees half of it. The
# timestamp of the last good sweep is left out until there is one, so
# "absent" and "old" both mean a healer that is not healing.
write_metrics() {
  {
    echo "# HELP argo_ci_reconciler_last_successful_sweep_timestamp_seconds When the last sweep finished without error."
    echo "# TYPE argo_ci_reconciler_last_successful_sweep_timestamp_seconds gauge"
    [ -z "$last_ok" ] || echo "argo_ci_reconciler_last_successful_sweep_timestamp_seconds $last_ok"
    echo "# HELP argo_ci_reconciler_sweeps_total Sweeps since this pod started, by result."
    echo "# TYPE argo_ci_reconciler_sweeps_total counter"
    echo "argo_ci_reconciler_sweeps_total{result=\"ok\"} $ok"
    echo "argo_ci_reconciler_sweeps_total{result=\"failed\"} $failed"
    echo "# HELP argo_ci_reconciler_last_sweep_duration_seconds How long the last sweep took."
    echo "# TYPE argo_ci_reconciler_last_sweep_duration_seconds gauge"
    echo "argo_ci_reconciler_last_sweep_duration_seconds $last_duration"
    [ -z "$dep_now" ] || dep_metric reconciler kubernetes-api "$dep_now"
    echo "# HELP argo_ci_reconciler_alert_wakes_total Alertmanager calls that woke the loop early."
    echo "# TYPE argo_ci_reconciler_alert_wakes_total counter"
    echo "argo_ci_reconciler_alert_wakes_total $wakes"
    # The healer's own numbers (heal/heal.sh), from its last pass.
    [ ! -s "$WWW/heal.prom" ] || cat "$WWW/heal.prom"
  } >"$WWW/metrics.next" && mv "$WWW/metrics.next" "$WWW/metrics.txt"
}

wakes=0
mkdir -p "$WWW/cgi-bin"
# The alert webhook: busybox httpd runs it for POST /cgi-bin/alert. It reads
# at most 64 KiB of the body (Alertmanager's JSON; nothing in it is used or
# kept) and leaves the wake file for the loop below.
cat >"$WWW/cgi-bin/alert" <<CGI
#!/bin/sh
head -c 65536 >/dev/null
: >"$WAKE"
printf 'Status: 200 OK\r\nContent-Type: text/plain\r\n\r\nwoken\n'
CGI
chmod 755 "$WWW/cgi-bin/alert"
write_metrics
if [ -n "$PORT" ]; then
  # Alpine's httpd is in busybox-extras.
  busybox-extras httpd -p "$PORT" -h "$WWW" || exit 1
fi

# rest [SPENT]: wait INTERVAL seconds less SPENT (the healer pass's time),
# or less if an alert came in.
rest() {
  _waited=${1:-0}
  while [ "$_waited" -lt "$INTERVAL" ]; do
    if [ -e "$WAKE" ]; then
      rm -f "$WAKE"
      wakes=$((wakes + 1))
      echo "$(date -u +%FT%TZ) ci-reconciler: woken by an alert" >&2
      return 0
    fi
    sleep "$WAKE_POLL"
    _waited=$((_waited + WAKE_POLL))
  done
}

while :; do
  start=$(date +%s)
  out=$(timeout -k 5 "$SWEEP_LIMIT" sh "$JANITOR" 2>&1)
  rc=$?
  [ -z "$out" ] || printf '%s\n' "$out"
  # A sweep that skipped a rule (it could not list something) or failed an
  # action is not a good one, though janitor.sh exits 0: the alert exists
  # to catch exactly that.
  # can_read runs on every sweep, so the signal is fresh even when the
  # sweep itself failed.
  can_read; read_rc=$?
  if [ "$rc" -eq 0 ] && [ "$read_rc" -eq 0 ] && ! printf '%s\n' "$out" | grep -Eq 'skipping|^failed: '; then
    ok=$((ok + 1))
    last_ok=$(date +%s)
  else
    failed=$((failed + 1))
    echo "$(date -u +%FT%TZ) ci-reconciler: sweep failed, skipped a rule, or ran past ${SWEEP_LIMIT}s" >&2
  fi
  last_duration=$(($(date +%s) - start))
  # The healer, after the janitor has cleared what it could: its failures
  # are its own metric (argo_ci_heal_last_pass_ok), not a failed sweep.
  # The sweep's result is published first, and the pass's time comes out of
  # the rest: a slow pass must not make ArgoCIReconcilerStale say the sweep
  # loop is stuck (Claude review of #1109).
  write_metrics
  heal_start=$(date +%s)
  if [ -n "$HEAL" ]; then
    timeout -k 5 "$HEAL_LIMIT" sh "$HEAL" || echo "$(date -u +%FT%TZ) ci-reconciler: healer pass failed or ran past ${HEAL_LIMIT}s" >&2
    write_metrics
  fi
  [ "$ONCE" = true ] && exit 0
  rest "$(($(date +%s) - heal_start))"
done
