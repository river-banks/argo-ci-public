# The reason a dependency can't be reached, from one fixed list, and the
# metric that says so (health signals, spec #476). Sourced by ci-watch.sh and
# reconciler.sh; every component that calls a dependency classifies the
# answer here, so the list is defined once.
#
#   dep_reason RC CODE BODY   RC is curl's exit status, CODE the HTTP status
#                             curl printed (000 for none), BODY the start of
#                             the answer. Prints one of:
#     ok                  the call worked (curl 0, HTTP 2xx or 3xx)
#     timeout             curl gave up waiting
#     dns                 the name did not resolve
#     tls                 the connection or its certificate failed
#     unauthorized_401    the credential is missing, expired or revoked
#     forbidden_403       the credential is known and may not do this (RBAC)
#     not_found_404       the object, route or namespace isn't there
#     admission_denied    an admission webhook or policy refused the write
#     server_5xx          the server answered with an error
#     other               anything else (refused connection, bad answer, ...)
#   dep_metric COMPONENT DEPENDENCY REASON
#                             prints argo_ci_dependency_up for the pair: 1
#                             with reason ok, else 0 with the reason. One
#                             series per pair, so a new reason replaces the
#                             old one rather than adding a second.
#
# A short-lived component (the poller and the janitor, ticket #483) can't
# serve a metric, so it records what each dependency answered during its run,
# and ci-watch publishes it for the finished run:
#   dep_note DEPENDENCY REASON   appends one result to $DEP_NOTES. A failure
#                             sticks: a dependency that failed once in the
#                             run reads as failed whatever the later calls
#                             did, with the first failure's reason.
#   dep_curl DEPENDENCY CURL_ARGS...
#                             curl -sS that prints the answer and returns 0
#                             on a 2xx or 3xx, else logs why and returns 22
#                             (as -f does), noting the result for DEPENDENCY.
#                             With DEP_OBJECT=1 (a call about one object, which
#                             may be gone or changed: a 404, a 409), an answer
#                             that proves the server is there and lets us in
#                             is noted ok; the call still returns 22.
#   dep_dump                  prints the notes as one JSON object,
#                             {"github-api": "ok", ...}: the run's `deps`
#                             output. Printed {} when nothing was noted.
DEP_NOTES=${DEP_NOTES:-/tmp/dep-notes}
dep_reason() {
  _rc=$1
  _code=${2:-000}
  _body=${3:-}
  case $_rc in
    0 | 22) ;;
    6) echo dns; return ;;
    28) echo timeout; return ;;
    35 | 51 | 53 | 54 | 58 | 59 | 60 | 64 | 66 | 77 | 80 | 82 | 83 | 90 | 91 | 98) echo tls; return ;;
    *) echo other; return ;;
  esac
  case $_code in
    2?? | 3??) echo ok; return ;;
  esac
  # The API server says an admission refusal in the message of a 400, 403
  # or 422 ("admission webhook \"...\" denied the request", a
  # ValidatingAdmissionPolicy "... denied request"), so it is read before
  # the status.
  case $_code in
    4??)
      case $_body in
        *"admission webhook"* | *"denied the request"* | *"denied request"* | *ValidatingAdmissionPolicy*) echo admission_denied; return ;;
      esac ;;
  esac
  case $_code in
    401) echo unauthorized_401 ;;
    403) echo forbidden_403 ;;
    404) echo not_found_404 ;;
    5??) echo server_5xx ;;
    *) echo other ;;
  esac
}

dep_metric() {
  echo "# HELP argo_ci_dependency_up Whether a component's last call to a dependency worked: 1 (reason ok), or 0 with why."
  echo "# TYPE argo_ci_dependency_up gauge"
  if [ "$3" = ok ]; then _up=1; else _up=0; fi
  echo "argo_ci_dependency_up{component=\"$1\",dependency=\"$2\",reason=\"$3\"} $_up"
}

dep_note() {
  printf '%s %s\n' "$1" "$2" >>"$DEP_NOTES" 2>/dev/null || true
}

dep_curl() {
  _dd=$1
  shift
  _dt=$(mktemp) || return 1
  _drc=0
  _dc=$(curl -sS "$@" -o "$_dt" -w '%{http_code}') || _drc=$?
  _dr=$(dep_reason "$_drc" "${_dc:-000}" "$(head -c 2000 "$_dt")")
  _dn=$_dr
  if [ "${DEP_OBJECT:-0}" = 1 ]; then
    case "$_dr:$_dc" in not_found_404:* | other:4??) _dn=ok ;; esac
  fi
  dep_note "$_dd" "$_dn"
  if [ "$_dr" = ok ]; then
    cat "$_dt"
    rm -f "$_dt"
    return 0
  fi
  echo "$_dd: $_dr (curl exit $_drc, HTTP ${_dc:-000}): $(head -c 300 "$_dt")" >&2
  rm -f "$_dt"
  return 22
}

dep_dump() {
  if [ -s "$DEP_NOTES" ]; then
    awk '{ if (!($1 in r) || (r[$1] == "ok" && $2 != "ok")) { if (!($1 in r)) order[++n] = $1; r[$1] = $2 } }
      END { printf "{"; for (i = 1; i <= n; i++) printf "%s\"%s\": \"%s\"", (i > 1 ? ", " : ""), order[i], r[order[i]]; printf "}\n" }' "$DEP_NOTES"
  else
    echo '{}'
  fi
}
