#!/usr/bin/env bash
# The Pane's tests (run-record/pane/). Never touches a cluster.
#
#   tests/argo_ci_pane/run.sh        the page's words and drawing from fixtures (Node 22 or newer)
#   tests/argo_ci_pane/run.sh ui     the page in a phone-width browser: presses, then the accessibility check
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
case "${1:-}" in
  ui)
    shift
    # axe-core is installed once into a cache folder, pinned.
    axe=${AXE_DIR:-${XDG_CACHE_HOME:-$HOME/.cache}/argo-ci-pane-ui}
    [ -d "$axe/node_modules/axe-core" ] || { mkdir -p "$axe" && npm install --silent --no-audit --no-fund --prefix "$axe" axe-core@4.10.2; }
    AXE_DIR=$axe exec node "$here/ui.cjs" "$@"
    ;;
  "") exec node --test "$here/pane.test.mjs" ;;
  *) echo "usage: $0 [ui]" >&2; exit 2 ;;
esac
