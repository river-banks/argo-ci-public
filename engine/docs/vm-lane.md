# The VM Lane

The Lane for Checks that run the PR's code or start containers. Each VM
Check runs in a throwaway VM with its own Docker, like a GitHub-hosted
runner: root there is root in the VM, not on the node. The pod holds nothing
secret: the source arrives as GitHub's one-time archive link, there is no
CI App key, and the Check gets no ServiceAccount token.

The VM Lane is optional. The base runs nothing privileged and needs no VM
runtime; an Install with one (a RuntimeClass whose pods are VMs) turns the lane
on with the component `components/vm-lane`.

## The component

An Overlay lists `components/vm-lane` under `components:` and sets its
values in ConfigMap `argo-ci-overlay`:

| Value | What it is | Default |
|---|---|---|
| `vm-runtime-class` | The RuntimeClass of the cluster's VM runtime. Each VM Check's pod (`run-vm` in `repo-ci-vm.yaml`) runs under it | none: the build stops without it |
| `vm-prepare` | Shell lines each VM Check's pod runs after the download (the source is in `/ci/src`) and before the Check, for example to delete files the Check must never see | none |

The nodes are the RuntimeClass's own: Kubernetes gives every pod that uses
it the RuntimeClass's `scheduling` (`nodeSelector`, `tolerations`). To put
VMs on other nodes, use a RuntimeClass whose scheduling picks them.

Turning the component on always brings, together:

- the RuntimeClass on `run-vm`, so its pod is a VM, and `dnsConfig` ndots 1
  beside it, as the Sandbox Lane's pods have (the guard rule checks it);
- `privileged: true` on that pod's `docker` sidecar (the base has none);
- the guard (`components/vm-lane/admission.yaml`): a ValidatingAdmissionPolicy
  that refuses a privileged container in the namespace unless its pod runs
  under `vm-runtime-class`, and any pod using the host's network, PIDs,
  IPC or files;
- `ci-limits` key `vm-lane` set to `on` (an Overlay's own `ci-limits` patch
  still wins).

The render test's `vm-lane-guard` rule fails any render where something
runs privileged without that RuntimeClass and that guard
(`tests/argo_ci_render/`, sample `vm-lane`). The namespace's Pod Security
must admit privileged pods; whatever makes the namespace labels it.

Two optional parts go with it on clusters that have them:
`components/kyverno`, an exception to Kyverno's
`disallow-privileged-containers` for pods under `vm-runtime-class` (it needs
`components/vm-lane`), and `components/cilium`, the namespace's network
policies (DNS, the API server and outbound HTTPS only).

```yaml
components:
  - <the Engine>/components/vm-lane
patches:
  - patch: |
      apiVersion: v1
      kind: ConfigMap
      metadata:
        name: argo-ci-overlay
      data:
        vm-runtime-class: microvm
```

## Turning it on

The VM Lane runs only while `ci-limits` key `vm-lane` is `on` (the Engine's
default is `off`, `components/vm-lane` sets `on`; a run can override it with
its `vm-lane` parameter). On without the component, VM Checks start but
their Docker isn't privileged and can't start, so they end in error.

## With the VM Lane off

While it is off (or the Install has none), no VM Check runs, and none
passes by being left out. Each VM Check the commit needs (its `paths`
match, or it is the default branch) gets its own Status
`argo-ci/<check>`, `failure`, "VM lane not available", posted by the
setup step with the run's link. A VM Check whose `paths` the commit doesn't
touch posts nothing, as when the lane is on. The Summary Status
`argo-ci/all` then fails, "Not passed: <those checks>", so a PR can't get
through a branch protection that requires it. The plain Checks run and
report as usual.

To clear them, turn the VM Lane on (or run the commit again with the run's
`vm-lane` parameter `on`): the next run marks those Checks pending and runs
them. This replaces the single `argo-ci/vm-lane` Status the Engine used to
post; one from an older run stays on its commit, but a new run's
`argo-ci/all` counts only that run's own Statuses.
`tests/argo_ci_vm_lane/run.sh` runs the setup step against a fake GitHub
API and reads these Statuses (`run.sh on`: the lane on changes nothing).

A commit's VM Checks run in a VM Run of their own (`repo-ci-vm.yaml`,
`<run>-vm`), so the Run's slot is held only for the clone and the plain
Checks. At most `ci-limits` key `vm` VM Checks hold a VM at once, at most
one per VM node (`run-vm`'s anti-affinity), since each is a whole VM; a VM
Run does its Checks one at a time and takes a VM for each, so between its
Checks the VM goes to the waiting run with the highest priority. Waiting
for it holds no run slot. Keep `vm` at most the number of VM nodes with room for
one (about 0.475 CPU and 1.2Gi of requests, and about 4.4Gi of real memory
when busy). A VM Check that can't start, or can't download its source,
runs once more. One that runs past its time fails with "timed out": 35
minutes, or its `# argo-ci timeout:` header (minutes, 1 to 90) for one that
needs more, such as one that pulls a large image the VM has no copy of.
The pod's deadline is 15 minutes more, for the VM to start; a VM slow to
start leaves the Check less time rather than the deadline killing it.

A VM Check that hangs must not hold the VM for long: `vm` is one slot by
default, so one hung holder makes every vm check of every repo wait (29 Nov
2026). ci-janitor's rule 1c (run every minute by ci-reconciler) stops a run
that holds `ci-limits/vm` while its VM step makes no progress for 20 minutes
(`vm-stall-after`): no step under the holder starts or ends and its running
pods write no log line. A pod still Pending (the VM booting, or stuck
booting) has no log and counts as silent; a log that can't be read counts as
progress. The run is stopped with the cause on its Status, marked
`argo-ci/vm-stalled`, and its VM step's pods are deleted, which ends the VM
and frees the slot; still holding 10 minutes later (`vm-stall-force`), it is
terminated and the pods are force-deleted. A Check that legitimately prints
nothing for 20 minutes should print a line now and then. Alerts:
`ArgoCIVMHolderStuck` when a vm run has waited 30 minutes while the holder
has made no progress for 20 (`argo_ci_vm_holder_quiet_seconds`, which
ci-watch reads the same way), and `ArgoCIVMQueueStale` after an hour of
waiting.

The VM's download can't be a codeload link, which lasts about five minutes:
a VM pod can take longer than that to start. It gets, for each repo, the
API's tarball URL and a token that can only read that repo, in a Secret
that `source` (ServiceAccount `ci-source`, which may only create Secrets)
makes for the pod and the run owns. The run and the pod's spec name the
Secret but never hold a token, since everyone who can sign in to the Argo
UI can read a run. The VM revokes every token before the Check runs, and
stops the attempt if a download fails or a token can't be revoked. A token
the VM never reaches (its pod never starts) lapses within the hour, and the
Secret goes with the run. If the Secret can't be made, or with the stopgap
token in place of the CI App, the VM gets codeload links. The Sandbox Lane
gets its source the same way (docs/sandbox-lane.md).

## Sharded Checks

A VM Check whose merge-gate time is set by one long suite can run as several
VMs side by side. Put `# argo-ci shards: N` (2 to 8) in its file. It takes
effect on a routed lane (ci-limits `vm-run-on`, so on pull-host-1); without one the
Check runs whole and the setup log says so. A VM Check that publishes images
(`# argo-ci publish:`) always runs whole too, on the cluster's VM. A Sandbox Check can have shards
too, routed (`run-on:`) or not: each shard runs on the host, or in the Sandbox
Lane, with the same `CI_SHARD` and `CI_SHARDS`. On a plain Check it is an
error.

- The setup step makes N Checks, `<name>-1ofN` to `<name>-NofN`. Each is an
  ordinary Check in the VM Run: its own VM, status, retries, time limit and
  stale-commit gate. The VM host's Job gets `CI_SHARD` (1 to N) and
  `CI_SHARDS` (N) in its environment.
- The Check's file decides what a shard runs. `ci_shard_pick WEIGHTS NAME...`
  (`checks-lib/tools.sh`) prints the NAMEs of this shard, splitting them by
  the seconds in the file WEIGHTS (`name seconds` per line, longest first onto
  the lightest shard, the median for a name not listed). Every name lands on
  exactly one shard. A suite can print what each case took, in that format,
  at its end, to copy from a passing run into the file.
- `argo-ci/<name>` is the Check's own status: pending from the start of the VM
  Run ("Waiting for its shards"), then posted by whichever shard reports last,
  once none is pending: "Passed (3 shards, slowest check 4m10s)", or "Not
  passed: 2of3, 3of3". If a shard never reports, the VM Run's finish closes
  `argo-ci/<name>` as an error with the shards. `argo-ci/all` counts the shard
  statuses and the joined one.
- A shard that falls back (nobody claims it) is offered again like any routed
  VM Check; the others do not wait for it to start.

## Inside the VM

The image is `docker:28.5.1-cli` (Alpine) with bash, GNU tools, curl, jq
and git; `. /ci-checks/tools.sh ...` adds pinned tools
(`checks-lib/tools.sh`). On a host whose golden VM image is Debian, it takes
packages (psql, pip) from apt-get instead of apk.
Most Actions jobs assume an Ubuntu runner. Rather
than rebuild that in Alpine, a VM Check runs the job's commands in the image
the job used (`python:3.12`, `node:22`, Playwright's), inside the VM's
Docker:

```sh
. /ci-checks/tools.sh uv git-repo        # tools that land in /ci/bin
ci_postgres postgres:16.4@sha256:... db user password   # an Actions "services: postgres"
CI_APT="gawk jq" ci_run node:22@sha256:... 'scripts/check'
```

`ci_run` mounts `/ci` at the same path (source in `/ci/src`, tools in
`/ci/bin`, first on PATH) and shares the pod's network, so `ci_postgres` is
on `127.0.0.1:5432` as on Actions. The commands run as uid 1001, like the
runner's user, since some tests skip or behave differently as root.
`CI_APT` installs runner packages the image lacks, over HTTPS (only port 443
is open). `git-repo` turns the downloaded source into a one-commit git repo
for Checks that ask git for the file list. For the same reason,
`ci_https_base DOCKERFILE ARG TAG` builds a Dockerfile's Debian base (the
default of its `ARG`) again with apt on HTTPS, as `TAG`, for
`docker build --build-arg ARG=TAG`; apt still checks every package's
signature.

A VM Check with a `publish` header (the Engine's README, "Checks") also
gets `CI_REGISTRY`, its own throwaway registry; `crane` (`tools.sh crane`)
pushes an image there.

A VM can't use the clone's volume, so VM Checks get the source as a
`.tar.gz` (no `.git`). A Check that needs git history must be plain.
