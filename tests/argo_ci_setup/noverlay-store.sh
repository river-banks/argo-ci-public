#!/usr/bin/env bash
# A store command for the wizard's no-Overlay path (ARGO_CI_SETUP_STORE), used
# by cases.sh's no-overlay case. Same four commands as an Overlay's
# ci-github-app-store.sh, but the "store" is a folder, NOVERLAY_STORE_DIR, so
# the test needs no secret store for it.
#
#   ready      exits 0 when the folder can be made
#   put DIR    copies DIR/app-id, DIR/installation-id, DIR/private-key in, replacing what was there
#   check DIR  exits 0 when the folder holds exactly those three, as in DIR
#   get DIR    copies them back out; exits 1 if the folder is empty
set -euo pipefail

store=${NOVERLAY_STORE_DIR:?NOVERLAY_STORE_DIR is not set}
keys="app-id installation-id private-key"

case "${1:-}" in
  ready)
    mkdir -p "$store"
    ;;
  put)
    dir=${2:?usage: $0 put DIR}
    rm -rf "$store" && mkdir -p "$store" && chmod 700 "$store"
    for k in $keys; do (umask 077 && cp "$dir/$k" "$store/$k"); done
    ;;
  check)
    dir=${2:?usage: $0 check DIR}
    [ "$(ls "$store" | tr '\n' ' ')" = "$keys " ] || { echo "$store holds $(ls "$store" | tr '\n' ' ')" >&2; exit 1; }
    for k in $keys; do cmp -s "$store/$k" "$dir/$k" || { echo "$k isn't the wizard's" >&2; exit 1; }; done
    ;;
  get)
    dir=${2:?usage: $0 get DIR}
    [ -s "$store/private-key" ] || exit 1
    for k in $keys; do (umask 077 && cp "$store/$k" "$dir/$k"); done
    ;;
  *)
    echo "usage: $0 ready | put DIR | check DIR | get DIR" >&2
    exit 2
    ;;
esac
