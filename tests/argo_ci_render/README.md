# Argo CI render test

`run.sh` renders the Engine, each Overlay and each sample with kustomize and
runs every rule in `rules/` on each; `bad/` holds one case per rule that must
fail on that rule alone.

Add `ARGO_CI_RENDER_HERE=1` to install the pinned tools in the shell instead of
using Docker.

platform's copy of this README also covers `diff-tagged.sh` and `tagged/`, which
render platform's Overlay against a Product tag. They prove platform's side of
the move, so they live there and not here.
