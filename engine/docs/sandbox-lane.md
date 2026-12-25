# The Sandbox Lane

The Lane for Checks that run the PR's code but need no Docker and boot no
cluster (ADR 0011). Each Sandbox Check runs as one pod in the Check's own
image, under the Install's sandbox RuntimeClass (gVisor, say), apart from the
node's kernel. The Services it needs, such as a database, run beside it in
the same pod and are reached on `127.0.0.1`. Nothing secret reaches the
Check or its Services. The source arrives as the VM Lane's does
(docs/vm-lane.md): a token per repo that can only read it, in a Secret the
run owns, which the pod's download container uses and revokes before the
Check starts, so a pod that waits a long time for room on the sandbox nodes
still gets its source. There is no CI App key, and neither the Check nor
its Services get a ServiceAccount token; only Argo's executor has one, to
report the step. Every container runs as
uid and gid 65534 (`nobody`), with no privilege escalation and no
capabilities.

The Sandbox Lane is optional. The base names no sandbox runtime. An Install
with one turns the lane on with the component `components/sandbox-lane`.
Without it, each Sandbox Check a commit needs gets a failed Status, "Sandbox
lane not available", so `argo-ci/all` fails rather than skipping it.

## A Sandbox Check

```sh
# argo-ci lane: sandbox
# argo-ci image: python:3.12-alpine@sha256:<digest>              # required, pinned
# argo-ci service: postgres postgres:17.2@sha256:<digest> 5432    # optional, any number
# argo-ci service-env: postgres POSTGRES_HOST_AUTH_METHOD=trust PGDATA=/tmp/pgdata
# argo-ci service-command: postgres docker-entrypoint.sh postgres
# argo-ci paths: src/** tests/**                                  # optional
# argo-ci fetch: owner/repo@<sha>:<dir>                           # optional
set -eu
. /ci-checks/tools.sh
ci_wait_service 5432
python3 -m pip install -q --user -r requirements.txt
python3 -m pytest
```

- The Check runs with `bash` if its image has it, else `sh`, in `/ci/src`
  (the Tested Commit, with no `.git`; `. /ci-checks/tools.sh git-repo` makes
  one if the image has git). `HOME` is `/ci/home`, `TMPDIR` is `/ci/tmp`,
  `CI` is `true`. It has 40 minutes, or its `# argo-ci timeout:` header (1 to 90).
- `service: <name> <image> <port>` adds a container named
  `service-<name>` on `<port>`. `service-command: <name> <word> ...` is
  its command, the image's entrypoint then its cmd, and is required:
  without a command Argo reads the image's config from the registry while
  it builds the pod, and the Check errors if the mirror can't serve it.
  `service-env: <name> KEY=value ...` gives it environment, with no spaces
  in a value. Services start in no set order, so the Check calls
  `ci_wait_service <port> [seconds]` (in `tools.sh`; default 120) before it
  uses one. A Service runs as uid 65534 too, with no capabilities: point a
  database's data at a folder it can write (`PGDATA=/tmp/pgdata`), and use
  a port of 1024 or above.
- The Check's and its Services' images are pinned by tag and digest. The
  Engine rewrites them with the Overlay's `image-mirror`, as kustomize
  rewrites its own.
- `ci_run` and `ci_postgres` need the VM Lane's Docker. A Sandbox Check
  that calls them fails the render test (rule `sandbox-checks`). Tools from
  `tools.sh` go into `/ci/bin`, and apk installs nothing as non-root, so the
  image must already have its packages.

A commit's Sandbox Checks go to its VM Run (`repo-ci-vm.yaml`) with its VM
Checks, once the plain checks are done. There they run side by side, each
holding a place in the lane (`ci-limits` `sandbox`, across all runs, by the
run's priority, then age) from its download to its report. A Check that
waits for a place holds nothing, or only its repo's share of the lane.

## One repo's share

With nothing set, one repo's long Checks can hold every place, and every
other repo's Checks wait behind them (#50). An Overlay caps a repo in
`ci-limits`:

```yaml
sandbox: "3"
sandbox-shares: "octo-org/octo-repo"     # owner/name, space separated
sandbox.octo-org.octo-repo: "2"          # at most 2 of the 3 at once
```

- The cap covers all the repo's runs, and both ways into the lane: Checks
  that start there and fallbacks from the Pull Lane.
- `sandbox.default` caps all repos not listed, together. Empty (the
  Engine's value) sets no cap for them.
- An Urgent run takes no share. Its Checks go straight to the lane's queue,
  where their priority puts them first, so they can take the repo past its
  cap. This is settled when the VM Run is made: a run raised to Urgent after
  that (`ci-priority` or a rerun comment on a live run) keeps its share, so
  its Checks may still wait for one of the repo's Normal Checks to end.
- A Check over its repo's cap waits in the repo's own queue
  (`sandbox.<owner>.<name>`), not in the lane's, so it holds back no other
  repo.
- Every listed repo needs its key, and no share may be above `sandbox`: the
  render test's `pods-inside-quota` rule checks both.
- A VM Run keeps the share it was made with, so a change to
  `sandbox-shares` counts from the next run. Keep a removed repo's key until
  its running VM Runs have ended.
- The same goes for `sandbox.default`: to lift that cap, first set it to the
  value of `sandbox`, and empty it (or drop the patch) once the running VM
  Runs have ended. They still take that share, and Argo can't read a size
  from an empty value, so their Sandbox Checks would wait or fail.

## The component

An Overlay lists `components/sandbox-lane` under `components:` and sets its
values in ConfigMap `argo-ci-overlay`:

| Value | What it is | Default |
|---|---|---|
| `sandbox-runtime-class` | The RuntimeClass of the cluster's sandbox runtime. Each Sandbox Check's pod (`run-sandbox` in `repo-ci-vm.yaml`) runs under it | none: the build stops without it |
| `image-mirror` (Engine) | `from=to` prefixes, split by spaces, for Sandbox Check and Service images. Docker Hub's short names are made whole first (`postgres:17.2@...` is `docker.io/library/postgres:17.2@...`) | none: images as written |

The nodes, and the pod overhead the scheduler counts, are the
RuntimeClass's own (`scheduling`, `overhead`). A cluster that can't run
gVisor points the whole lane at a VM runtime without Docker. There is no
per-Check runtime.

Turning the component on always brings, together:

- the RuntimeClass on `run-sandbox`, in the same `podSpecPatch` that adds
  the Services;
- the PriorityClass `argo-ci-sandbox` (`priority.yaml`: -100, never
  preempting), also in that `podSpecPatch`. On a node that is both a
  sandbox and a VM node, many small Sandbox pods can keep using the CPU a
  VM Check's pod needs, which then waits Unschedulable while holding the VM
  Lane's slot (17-18 Oct 2026, hours). With a priority below every other
  pod's, the scheduler places a waiting VM pod before new Sandbox pods and
  evicts Sandbox pods to make room; ordinary pods are never evicted for
  it. So can any other pending pod above -100 that may preempt. An evicted
  Sandbox Check runs again, once (`sandbox-check`'s retry: 1, with a 30s
  backoff), also after a Pull Lane fallback in which no host started it,
  such as no-claim (#1218); after a host ran it, the Sandbox run is its
  retry. The priority is set when a pod is created, so pods already
  queued keep theirs, and the class's value can't be changed in place
  (delete and recreate it). The render test's
  `sandbox-lane` rule checks the class;
- the guard (`components/sandbox-lane/admission.yaml`): a
  ValidatingAdmissionPolicy that refuses a pod labelled
  `argo-ci/lane: sandbox` in the namespace unless it runs under
  `sandbox-runtime-class`;
- `ci-limits` key `sandbox-lane` set to `on` (an Overlay's own `ci-limits`
  patch still wins).

Sandbox pods carry the label `argo-ci/lane: sandbox`, which network policy
selects them by.

## Network

With `components/cilium`, Sandbox and VM pods get their own policy
(`components/cilium/sandbox-egress.yaml`): DNS through Cilium's DNS proxy,
the API server on TCP 443 and 6443 only (Argo's executor reports the step's
result there), and nothing in. The Overlay adds the hosts they may reach on
TCP 443 by name, in its own network policy for the same two labels
(for example an `egress-allowlist.yaml` in the Overlay). With no allowlist they
reach nothing outside the cluster. Give image registries and other hosts
anyone can upload to only to the lane that needs them.

DNS lookups of any name still leave through the cluster's resolver, so PR
code can send small amounts of data out inside lookups. That risk is
accepted: the pods hold no secrets beyond a token that can only report the
step's result.

## Sizing

From the first Install's gVisor trial: a Python Check's pod peaked at 292Mi,
one with a Postgres Service at 439Mi, the sandbox's own processes included.
The Check asks for 100m and 320Mi (limit 1 CPU, 1Gi), each Service for 100m
and 192Mi (limit 500m, 512Mi), and the download for 20m and 32Mi. Add Argo's
wait container (the namespace's LimitRange) and the RuntimeClass's overhead.
Keep `ci-limits` `sandbox` times that inside the namespace quota
(`limits.yaml`).

## Tests

- `tests/argo_ci_render/run.sh`: rules `sandbox-lane` (a locked-down pod,
  the RuntimeClass and its guard; bad case `sandbox-lane-without-guard`) and
  `sandbox-checks` (pinned images, no Docker helpers; bad cases
  `sandbox-check-unpinned-service`, `sandbox-check-docker`), `egress` (DNS,
  the API server's ports and named hosts only, nothing in, and a token that
  can only report results; bad cases `egress-open`, `egress-token`,
  `egress-wildcard`, `egress-api-any-port`, `egress-ingress`),
  `pods-inside-quota` (each repo's share is at most `sandbox`; bad cases
  `sandbox-share-missing`, `sandbox-share-too-big`), sample `sandbox-lane`.
- `tests/argo_ci_properties/test_routed_lock_props.py`: one repo's long
  Checks leave another repo the places past its share.
- `tests/argo_ci_vm_lane/run.sh sandbox-off` and `sandbox`: the setup step
  and Statuses with the lane off and on. With the lane on, each Service
  becomes a container on its port in `run-sandbox`'s pod, and a Service
  image with no digest is refused.
