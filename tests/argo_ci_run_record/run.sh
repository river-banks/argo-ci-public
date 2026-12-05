#!/usr/bin/env bash
# The Run Record service's API test: starts the real service (run-record/) in
# this process against a real Postgres and drives it over HTTP. Nothing is
# mocked below the HTTP API. Never touches a cluster.
#
# Postgres comes from the first of these that works:
#   RUN_RECORD_TEST_DATABASE_URL   an empty-able database you provide; the
#                                  test drops and recreates its public schema
#   postgres binaries on this host (initdb, pg_ctl): a throwaway cluster on a
#                                  unix socket, removed on exit
#   Docker                         the pinned postgres image, removed on exit
# Needs Python 3.12 or newer; psycopg is installed from
# run-record/requirements.txt, and PyYAML, when missing.
#
#   tests/argo_ci_run_record/run.sh                        every test
#   tests/argo_ci_run_record/run.sh test_events.EntriesTests  one class, or
#   tests/argo_ci_run_record/run.sh test_events.EntriesTests.test_...  one test
#
# RUN_RECORD_SOURCE=<a run-record/ folder> runs the tests against that code
# instead of this checkout's, for example the commit a deployed image was
# built from.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
POSTGRES=postgres:16.4@sha256:e62fbf9d3e2b49816a32c400ed2dba83e3b361e6833e624024309c35d334b412

work=$(mktemp -d)
as=()
cleanup() {
  [ -z "${pgdata:-}" ] || "${as[@]}" "$pgbin/pg_ctl" -D "$pgdata" -m immediate stop >/dev/null 2>&1 || true
  [ -z "${container:-}" ] || docker rm -f "$container" >/dev/null 2>&1 || true
  rm -rf "$work"
}
trap cleanup EXIT

if [ -z "${RUN_RECORD_TEST_DATABASE_URL:-}" ]; then
  pgbin=
  for d in /usr/lib/postgresql/*/bin; do [ -x "$d/initdb" ] && pgbin=$d; done
  ! command -v initdb >/dev/null || pgbin=$(dirname "$(command -v initdb)")
  if [ -n "$pgbin" ] && [ -x "$pgbin/initdb" ]; then
    # initdb refuses to run as root, so a root shell hands the cluster to the
    # postgres user.
    chmod 755 "$work"
    pgdata=$work/data
    if [ "$(id -u)" = 0 ]; then
      chown postgres "$work"
      as=(runuser -u postgres --)
    fi
    "${as[@]}" "$pgbin/initdb" -D "$pgdata" -A trust -U postgres -E UTF8 --locale=C.UTF-8 >/dev/null
    "${as[@]}" "$pgbin/pg_ctl" -D "$pgdata" -w -l "$work/postgres.log" \
      -o "-c listen_addresses= -c unix_socket_directories=$work -c fsync=off" start >/dev/null
    RUN_RECORD_TEST_DATABASE_URL="postgresql://postgres@/postgres?host=$work"
  elif command -v docker >/dev/null; then
    container=$(docker run -d --rm -e POSTGRES_PASSWORD=test -p 127.0.0.1::5432 "$POSTGRES" -c fsync=off)
    until docker exec "$container" pg_isready -q -U postgres; do sleep 1; done
    port=$(docker port "$container" 5432/tcp | head -n 1 | sed 's/.*://')
    RUN_RECORD_TEST_DATABASE_URL="postgresql://postgres:test@127.0.0.1:$port/postgres"
  else
    echo "no Postgres: set RUN_RECORD_TEST_DATABASE_URL, or install postgres binaries or Docker" >&2
    exit 2
  fi
fi
export RUN_RECORD_TEST_DATABASE_URL

python3 -c 'import psycopg' 2>/dev/null \
  || python3 -m pip install -q --disable-pip-version-check -r "$repo/run-record/requirements.txt"
# PyYAML, for test_sender.py, which reads the Engine's sender out of scripts.yaml.
python3 -c 'import yaml' 2>/dev/null || python3 -m pip install -q --disable-pip-version-check PyYAML==6.0.2
cd "$here" && python3 -B -m unittest -v "$@"
