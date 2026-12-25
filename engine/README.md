# Argo CI Engine

Pull-request and default-branch Checks for GitHub repos, run by Argo
Workflows in your own cluster instead of GitHub Actions. This folder is the
Engine: a Kustomize base that every Install shares and no Install edits. It
names no repo, organisation or cluster; an Install's Overlay sets those
(below). Words follow the Argo CI glossary (`../GLOSSARY.md`).

Results show on the commit as Statuses named `argo-ci/<check>`, plus the
Summary Status `argo-ci/all`. A failed VM Check's Status carries its last
error line, and a run where CI itself broke says where and why
(`CI broke at <step>: ...`), so an agent without an Argo login can read why
from GitHub ([logs](docs/logs.md)). A broken run is retried once by itself,
and a PR comment `/argo-ci rerun` runs the head again.

**Needs:** Kubernetes with Argo Workflows 3.7 (tested with 3.7.10) already
installed; the Engine doesn't install it. ci-watch's metrics and alerts
need the Prometheus operator. The base still holds the objects of the
optional parts (the VM Lane, the network policies, the policy exception);
#140 moves them into components an Overlay turns on.

## How it works

1. `github-poller` (CronWorkflow, every minute by default: the Overlay's
   `poller-schedule`) asks GitHub for the head
   commit of every open PR and of the default branch in each Watched Repo
   ([watched repos](docs/watched-repos.md)). A commit that has no
   `argo-ci/` Status and no run yet gets a Workflow from the `repo-ci`
   template, named after the commit so it can only start once. It starts in
   a Priority Tier (ADR 0014; the numbers are the Overlay's): Urgent for a PR
   labelled `ci-priority` in any Watched Repo or one that changes a
   `fast-paths` path, CI Main for the default branch's newest commit in CI's
   own repos (those named in `fast-paths`), Normal for everything else. A VM
   Run gets its Run's priority. Within a Tier the oldest goes first, and
   `ci-janitor` stops a Normal Run holding the slot or VM an Urgent one waits
   for; `ci-rerun` starts that commit again.
   While it waits for a slot, the commit shows `argo-ci/all` pending
   "Queued" (unless something already posted `argo-ci/all` there).
2. `repo-ci` clones that commit, picks the Checks it needs (each Check's
   `paths`, like an Actions path filter, on PRs; the default branch runs
   them all) and marks them `pending`, all in its first pod (the `clone`
   step), then runs the plain Checks, each fetching the Tested Commit into
   its own pod (the run has no volume), and posts each
   result back to the commit as soon as it is done. Then it hands the VM
   Checks to a run of their own, `repo-ci-vm` (`<run>-vm`), and ends, so a
   run slot is held for minutes. The VM Run runs its Checks one after
   another, taking a VM for each (waiting for it holds nothing else, and
   between Checks the VM goes to the waiting run with the highest
   priority), and posts their results the same way. A PR's Checks run on the Tested
   Commit, GitHub's merge of it into its base (`refs/pull/<n>/merge`), as
   Actions' `pull_request` runs did; a PR that conflicts gets a failed
   `argo-ci/setup` and runs nothing. Like Actions, a PR isn't run again
   when its base moves on: push to it (or merge the base in) to re-run.
3. If CI itself breaks (for example the clone fails, or a Check can't
   start), the run's exit handler marks every Check of its still `pending`
   as `error`, so a PR never waits on a Status that will never come, with the failed
   step and Argo's message (`CI broke at <step>: ...`). `ci-rerun` retries
   such a commit once.
4. The last exit handler then sets `argo-ci/all`: the VM Run's if the
   commit has VM Checks, counting both runs' Statuses, else `repo-ci`'s.
   It is `success` only if every `argo-ci/` Status on the commit passed (or nothing needed to run). While
   the VM Lane is off, the VM Checks left out are named in one
   `argo-ci/vm-lane` error Status, so `argo-ci/all` can't pass without them
   ([VM Lane](docs/vm-lane.md)). Require `argo-ci/all` in branch protection,
   not the single Checks: a Check that `paths` skipped posts nothing, so
   requiring it would block the PR forever.
5. A new commit on a PR or the default branch stops its older unfinished
   runs and VM Runs, as Actions' `cancel-in-progress` did (the poller's
   `find` step); the newest commit runs every Check, so it covers the
   older ones. Their Statuses end `error` ("Stopped (newer
   commit) or CI failed"). A run still waiting for a slot is deleted
   instead, after its `argo-ci/all` is set to `error` ("Superseded by a
   newer commit"): Argo only acts on Stop once a run holds a slot.

No inbound route (unless an Overlay turns on the [Intake](docs/intake.md)): everything is outbound HTTPS (GitHub, image registries,
package mirrors). The CI App's key reaches only the steps that talk to
GitHub ([CI App](docs/github-app.md)).

## Overlay contract

An Install is an Overlay that lists this folder under `resources` and sets
only the values below. Anything not on this list is an Engine change.

| Value | How the Overlay sets it | Default |
|---|---|---|
| Namespace | `namespace` in ConfigMap `argo-ci-overlay` (a patch). Not kustomize's `namespace:` field: that would also move the janitor's Role out of Argo Workflows' namespace (kustomize stops with an ID conflict). Until #142, `ci-rerun` still names `argo-ci` for the runs it starts, so in any other namespace a re-run fails to start | `argo-ci` |
| Baked Reconciler image | kustomize `images:` for `docker.io/library/argo-ci-reconciler`: `newName`, `newTag` and `digest` together (the image is the Overlay's own build, so there is no public digest to keep), from a Dockerfile with `sh`, `curl`, `jq` and busybox `httpd`. An Overlay may hold `Deployment/ci-reconciler` at 0 replicas until the image exists | the placeholder image, which never starts |
| Baked tools image | kustomize `images:` for `docker.io/library/argo-ci-base`: `newName`, `newTag` and `digest` together, from a Dockerfile with `bash`, `curl`, `jq`, `git`, `openssl` and busybox `httpd`. The Engine's steps that only need those tools run in it, so none runs `apk add` per run (ticket #543) | the placeholder image, which never starts |
| Image registry prefix | kustomize `images:`, `newName` only, for `docker.io/library/alpine`, `docker.io/library/docker`, `docker.io/library/buildpack-deps` and `docker.io/library/registry`. Never `newTag`: it drops the digest | the public registries; the digests never change |
| Argo UI link | `argo-ui` in `argo-ci-overlay`. Each Status links to `<argo-ui>/workflows/<namespace>/<run>` | `http://localhost:2746` (`argo server` on a port-forward) |
| Argo Workflows' namespace and controller | `workflows-namespace` and `workflows-controller` in `argo-ci-overlay`. `ci-janitor` clears dead runs there too, and restarts that Deployment when its lock is wedged | `argo`, `workflow-controller` (Argo Workflows' own install manifests) |
| Grafana link | `grafana` in `argo-ci-overlay`: Grafana's base link, with no trailing slash. Each alert's `dashboard_url` is `<grafana>/d/<one of the Engine's dashboard uids>`, such as `argo-ci-now` | `http://localhost:3000` (Grafana on a port-forward) |
| Install name, runbook, config path | `install-name`, `runbook` and `config-path` in `argo-ci-overlay`: words in Status texts ("Waiting to run in ...") and alert texts. `runbook` is a link: each alert's `runbook_url` is `<runbook>#<alert name in lower case>`, so the runbook needs a `### <alert name>` heading per alert | `argo-ci`, `https://runbook.invalid/argo-ci` (a placeholder: set it), the Overlay |
| Alert integration | `alert-integration` in `argo-ci-overlay`: a regex on Alertmanager's `integration` label for the receiver types that carry the Install's alerts. `ArgoCIAlertDeliveryFailing` fires when their sends fail; route it to a second receiver too, since the failing one may not deliver it | `.+`: every integration |
| CI's own paths | `fast-paths` in `argo-ci-overlay`: `owner/name:path-prefix` words, split by spaces, for work on CI itself. A PR that changes one is Urgent; a PR labelled `ci-priority` is Urgent on any Watched Repo | none: only the label |
| Component intervals | `reconciler-interval-seconds`, `watch-interval-seconds`, `poller-interval-seconds`, `janitor-interval-seconds` and `pull-agent-interval-seconds` in `argo-ci-overlay`: how often ci-reconciler finishes a sweep, ci-watch reads the cluster, github-poller runs, ci-janitor sweeps and a pull agent polls Argo (match their `INTERVAL`, CronWorkflow schedule or the agent's poll interval; the poller's is twice `poller-schedule`'s period, since a poll that runs over its slot skips the next: `120` with the default every-minute schedule, see Component schedules). `ArgoCIComponentStale` fires when a component's last success (`argo_ci:last_success_timestamp_seconds`) is older than three of them | `60`, `60`, `120`, `600`, `60` (seconds) |
| Component schedules | `poller-schedule`, `rerun-schedule` and `verbs-schedule` in `argo-ci-overlay`: the cron lines of github-poller, ci-rerun and ci-verbs (`verbs-schedule` only matters with `components/verbs`). Each interval must match its schedule: `poller-interval-seconds` is twice `poller-schedule`'s period (a poll that runs over its slot skips the next), so `"*/2 * * * *"` needs `240`. If it is too short, `ArgoCIComponentStale` fires on a healthy poller; if it is too long, the alert is late. ci-rerun and ci-verbs have no interval in `ArgoCIComponentStale`, so their schedules change nothing there. ci-verbs reads the comments of twice `verbs-schedule`'s period, at least 2 hours and at most 12 hours, so a schedule up to every 6 hours drops no verb; it reads the period from `"*/N * * * *"`, `"M * * * *"` (hourly) and `"M */N * * *"`, and gives any other line (a daily one too) the 12-hour cap. `verbs-schedule` is supported only up to every 6 hours: a verb's Workflow, which records that it was started, is deleted 24 hours after it ends, so a slower schedule could run a verb again. A slower `poller-schedule` adds its period to every push's Time to Notice. github-poller moves the repo it polls first by one each poll, worked out from `poller-schedule`'s period: use `"* * * * *"` or `"*/N * * * *"`, as any other line is read as every minute. An Overlay that sets none of the three renders as before | `"* * * * *"`, `"*/3 * * * *"`, `"*/3 * * * *"` |
| Priority Tier numbers | `tier-urgent`, `tier-ci-main` and `tier-normal` in `argo-ci-overlay`: the Argo priorities of the three Priority Tiers (ADR 0014). Urgent > CI Main > Normal > 0; the render test checks the order | `10`, `9`, `1` |
| Headroom alert | `headroom-threshold` and `headroom-duration` in `argo-ci-overlay`: the alert fires when a node that runs CI pods has less CPU (allocatable minus requests) than the threshold free for the duration | `300` (millicores), `30m` |
| Pull-agent host alerts | `host-alerts-enabled`, `host-pressure-limit`, `host-pressure-duration`, `host-silent-seconds`, `host-backlog-duration`, `host-pbs-overrun-seconds`, `host-scratch-limit` and `host-scratch-duration` in `argo-ci-overlay` (ADR 0015): `observability/rules/hosts.yaml` reads the metrics a host's Shipper and Agent push, for any host, and the Overlay sets the limits. They are untuned placeholders until a Baseline is measured; `"0"` keeps the alerts quiet, except the scratch-disk one | `"1"`, `0.25`, `15m`, `900` (seconds), `30m`, `14400` (seconds), `0.8`, `10m` |
| Host lanes' memory peak | `pull-host-lanes` in `argo-ci-overlay`: a regex naming the lanes in a host Agent's `ci_job_memory_peak_bytes` that are that host's; `observability/rules/resources.yaml` records them as `argo_ci_check_memory_peak_bytes` beside the cluster's. Set it when the Agents name their lanes otherwise | `.+-(sandbox\|vm)` |
| Node churn alerts | `node-pod-starts-limit`, `node-steal-limit` and `node-churn-duration` in `argo-ci-overlay` (#1069): `observability/rules/nodes.yaml` fires when a node's kubelet starts more pods an hour than the limit, or its CPU steal stays over its limit, for the duration | `300`, `0.15`, `15m` |
| Control pods' PriorityClass | `control-priority-class` in `argo-ci-overlay`: the PriorityClass of CI's own control pods, which today is the janitor's | empty: the cluster's default class |
| Where Checks' images are published (VM Lane only) | `publish-registry` (a registry host) and `publish-secret` (a Docker config Secret in the namespace, key `.dockerconfigjson`, that may push there) in `argo-ci-overlay`, for VM Checks with a `publish` header (below); the Overlay makes the Secret | none: such a Check fails "no publish-registry set"; `ci-publish-push` |
| Run, VM and Sandbox Check limits, Lane switches | a patch to ConfigMap `ci-limits`: `repo-ci`, `vm`, `vm-lane`, `sandbox`, `sandbox-lane`, `run-on-lanes`, `pull-host-fetch-repos` (`limits.yaml`) | `2`, `1`, `off`, `2`, `off`, none |
| One repo's share of the Sandbox Lane | a patch to ConfigMap `ci-limits`: `sandbox-shares` (owner/name words) lists the repos with a share of their own, and `sandbox.<owner>.<name>` is how many of the `sandbox` places each one's Checks may hold at once; `sandbox.default` is the same for all other repos together. Each at most `sandbox` (`limits.yaml`, "Shares"; [docs/sandbox-lane.md](docs/sandbox-lane.md), "One repo's share") | none: a repo may hold the whole of `sandbox` |
| Namespace quota | a patch to ResourceQuota `argo-ci` (`limits.yaml`). Keep the limits above inside it | `limits.yaml` |
| Checks | a `configMapGenerator` entry for `ci-checks` with `behavior: merge`, one key per Check, `<owner>.<repo>.<name>.sh` (below) | none; the Engine adds only its check library, `tools.sh` and `ledger.py` |
| Sandbox RuntimeClass (Sandbox Lane only) | the component `components/sandbox-lane` and `sandbox-runtime-class` in `argo-ci-overlay` ([Sandbox Lane](docs/sandbox-lane.md)) | Sandbox Lane off |
| Mirror for Sandbox Check and Service images | `image-mirror` in `argo-ci-overlay`: `from=to` prefixes | none |
| VM registry mirror | `vm-registry-mirror` in `argo-ci-overlay` (#403, ADR 0016): the registry the VM's Docker pulls through (`--registry-mirror`), so an Install can point it at a node-local cache fed by its own registry | `https://mirror.gcr.io` |
| Prometheus for pre-emption | `prometheus-url` in `argo-ci-overlay` (#402): `ci-janitor` reads the vm checks' typical time from it, so an Urgent run stops a Normal VM holder only if the holder has more than 5 minutes left; a holder of a repo with no history is stopped too; none is stopped while the history can't be read. | empty: any Normal holder can be stopped |
| Run Record events | `record-send` and `record-url` in `argo-ci-overlay` (ADR 0018): `"1"` makes the steps that call `record_event` (`scripts.yaml`, `record.sh`) send the Run Record service (`../run-record/`) an event for each thing that happens to a Check, at `record-url` (its base link, no trailing slash). A failed send is retried, counted (`ci_record_send_failures_total`) and never fails the step. What sends which event is in [Run Record events](#run-record-events) | `"0"` (no call is made), empty |
| Argo CI check run link | `record-page-link` in `argo-ci-overlay`: the link of a pull request's CI page, with `{repo}` and `{pr}` swapped in, that the `Argo CI` check run (`record.sh` `post_check_run`) points at. It needs the CI App's Checks: write permission; without it the check run is not posted and the log says why | empty (the check run has no link) |
| Direct route | `direct-route-login` in `argo-ci-overlay`: the login a pull host that polls GitHub itself posts as ([docs/direct-route.md](docs/direct-route.md)). Set, `github-poller` waits `direct-route-grace-seconds` from its first sighting (ConfigMap `ci-first-seen`) for the pull host to claim a new head (and skips a head its PR has moved past since the poll read it; the PR's new head then gets no grace), leaves a commit it owns alone, and posts `cluster: took over from <name> <time>` and runs every Check the pull host has not already passed when its claim is stale (no refresh for 15 minutes, or held 30 minutes with no Check result and no `running <n>` for 15), or runs only the Checks that say `needs the cluster`; `ci-report` re-posts its own result over any the pull host posted after a takeover; and `ci-reconciler`'s healer comments on a pull request when its direct-route run finishes ([Finished runs](docs/self-heal.md#finished-runs)). `direct-route-repos` (owner/name words) limits the wait to the repos the route claims; `direct-route-pull-only-repos` (owner/name words) names repos whose required `argo-ci/all` only the pull host can post: the cluster never claims or takes over their heads ([Pull-only repos](docs/direct-route.md#pull-only-repos)) | empty (the route is off; only CI's own Statuses count); `direct-route-repos` empty (every watched repo); `direct-route-grace-seconds` 120; `direct-route-pull-only-repos` empty (none) |
| Goal Targets' due dates, Judged Repo pushes, Flaky list cap and age | `target-trust-due`, `target-speed-due`, `target-portable-due`, `target-second-install-due` (YYYY-MM-DD), `judged-repo-pushes`, `flaky-list-cap` and `flaky-age-limit-days` in `argo-ci-overlay` (spec #1243): the weekly Performance Review's sections read them ([performance/review.sh](performance/review.sh), "Sections") | no dates, `20`, `3`, `7` |
| VM re-offer cap, stale PR age | `vm-reoffer-cap` and `stale-pr-days` in `argo-ci-overlay` (spec #817): how many times one attempt of a vm check is offered to a Pull Lane host before it is reported (past it only while the host is busy, up to `vm-busy-wait-seconds` from the first offer, default 3600, #1271), and how many days without an update before `github-poller` skips (never closes) a pull request, until a push, comment or label updates it. The Performance dashboard's Settings panel shows both | `3`, `30` |
| VM RuntimeClass and node (VM Lane only) | the component `components/vm-lane` (#140; today they are fixed in `repo-ci-vm.yaml`) | VM Lane off |
| Network policies, policy exception | the components `components/cilium` and `components/kyverno` (#140; today in the base) | |
| Hosts Sandbox and VM pods may reach (with `components/cilium`) | a CiliumNetworkPolicy in the Overlay: `toFQDNs` on TCP 443 for pods labelled `argo-ci/lane: sandbox` or `argo-ci/vm: "true"` ([Sandbox Lane](docs/sandbox-lane.md#network)) | none: nothing outside the cluster |
| Artifact store for full logs (optional) | the component `components/log-archive` (#144) | none |
| The hourly Canary Run (optional) | the component `components/canary` and its three `canary-*` values in `argo-ci-overlay` ([Canary](../GLOSSARY.md)) | none: no Canary |
| Where remote pull-agent hosts push metrics and logs (optional) | the component `components/intake` and its seven `intake-*` values in `argo-ci-overlay` ([Intake](docs/intake.md)) | none: no Intake |
| The `ci-github-app` Secret | any resource the Overlay adds that makes Secret `ci-github-app` ([CI App](docs/github-app.md)) | none |

The values in `argo-ci-overlay` reach the Engine's files as kustomize vars:
each `$(NAME)` there is replaced last, after the Overlay's own patches, and
the ConfigMap itself is never applied (`config.kubernetes.io/local-config`).
Kustomize marks `vars` as deprecated, so after any kustomize version bump
run the render test and diff each Install's render, object by object,
against the last version before trusting it.
A patch to an Engine object names its namespace as the Engine does,
`namespace: $(CI_NAMESPACE)`, or kustomize won't find it; so does the
`ci-checks` generator entry. A minimal Overlay:

```yaml
apiVersion: kustomize.config.k8s.io/v1beta1
kind: Kustomization
resources:
  - <the Engine, pinned to a tag>
  - ci-github-app.yaml          # however the Install makes that Secret
patches:
  - patch: |
      apiVersion: v1
      kind: ConfigMap
      metadata:
        name: argo-ci-overlay
      data:
        argo-ui: https://argo.example.org
configMapGenerator:
  - name: ci-checks
    namespace: $(CI_NAMESPACE)
    behavior: merge
    files:
      - octo-org.octo-repo.lint.sh=checks/octo-org.octo-repo/lint.sh
```

The render test (`tests/argo_ci_render/run.sh` in the Config Repo that holds
the Engine today) renders this base alone and each sample Overlay, and
checks that each value lands where it should. It needs only Docker. Run one
rule with `tests/argo_ci_render/run.sh <rule>`: `alerts` runs the promtool
tests in `observability/rules/*.test.yaml`, `dashboards` and `metrics` check
the dashboards and the metric names alerts and dashboards read. An Install
can run it on PRs as a VM Check, since it runs the PR's code and Docker.

## Run Record events

With `record-send` on, each place that decides something about a Check tells
the Run Record service (`../run-record/`, event contract in its README) from
the same code that posts the Status or makes the decision, so the two cannot
disagree. The GitHub Status stays the Merge Gate. With it off the Engine
behaves as it did, and a send that fails is retried, counted
(`ci_record_send_failures_total`, label `step`) and never fails a step. Only a
pull request has an Entry; a commit on the default branch sends nothing.

| Where | Sends |
|---|---|
| `github-poller` find step, when it starts a PR head's run | Queued (`poller_pending`) for each Check it can name before the clone (the `_org` ring and the repo's own), with Seen and the Attempt it gives the run; Skipped (`covered_by_repo_check`) instead for a Ring Check the repo's own Check covers (`pr_covered`) |
| `github-poller`, each poll | Not Offered for a fork PR (`fork_pr`), a PR past the first 100 (`past_first_100`) and an open PR of a repo CI can see but has no Check for (`repo_not_watched`), under Check `all`. After one lost event the rest of the poll sends none |
| `github-poller`, when it deletes a waiting run (`clear_waiting`) | Stopped for the old head's Queued and Running Entries: `newer_commit`, `pr_closed` or `hung` |
| `repo-ci` clone step | Skipped (`covered_by_repo_check`, `no_changed_file`, `lane_off_report_only`, and `no_check_of_type` under Check `_type-<type>`); Failed ("lane not available") for a Check that must not be skipped; Passed for a reused result, or one a takeover keeps from the pull host ([direct route](docs/direct-route.md#what-a-takeover-keeps)) |
| `repo-ci` clone step (as it marks the Checks pending, #969), and the `github` template's `pending` and `vm-pending` (a vm run made by an older repo-ci) | Queued with its Queued Reason, Ring, Lane and host |
| `github` template, `report` | Running (from the pod's start, when its template passes `started`), then Passed, Failed (with `report_only` for a Ring that is not enforced, or a Check on the Flaky list), Broke, or Stopped (`newer_commit`) from the stale-commit gate |
| `github` template, `finish` | Stopped for each Check still pending when a run was stopped on purpose (`newer_commit`, `hung`, `preempted`, `quarantined`, `pod_fault`), else Broke |
| `ci-janitor`, before it deletes a run | Stopped for that run's open Entries, with the cause read from the run |

The `Argo CI` check run is not an event: after the poller queues a head, after `clear_waiting` closes its Entries, and when a `ci-report` step ends, `post_check_run` (`record.sh`) reads the head's Entries from the Run Record and posts or updates one check run on the commit (title: what ran, queued and skipped; a row per Check in words). It needs the CI App's Checks: write permission, never fails a step, and never gates a merge: the Summary Status does. Each whole-App token's permissions are kept beside it (`github.sh` `gh_perms_file`), so an App without Checks: write is not asked at all: GitHub's 403 would otherwise mark GitHub down for status reporting and the poller (`ArgoCIDependencyDown`, `forbidden_403`) though their Statuses post. Give the App the permission and its next token turns the check run on.

The Attempt number is the poller's: seconds since 2026-01-01 when it decided
to start the run, given to the run as its `attempt` parameter. A run made
without one (a rerun, a run by hand) uses its own creation time on the same
scale, so a rerun is always a later Attempt. The vm run gets its parent's.
Each offer of a Check to a Pull Lane host is its own Attempt (`try`), and a
Sandbox Lane run after a fallback is the next one.

## Testing a step that sources github.sh

A step script starts with `. /ci-scripts/github.sh`. To run one in a test
without GitHub, build the fake library with `tests/github_sh_fake.py`, write
it to a file and point the script's `. /ci-scripts/github.sh` at it. The
fake stands in for the network-facing functions (`installation_token`,
`ci_login`, `watched_repos`, `gh_api`, `ci_statuses`, `set_status`,
`run_priority`) and takes `run_tier_spec` and `raise_runs` from the real
`github.sh`, so they can't drift. Statuses a step posts are read back with
`read_posts`. `tests/test_ci_terminal_rerun.py` and
`tests/test_ci_poller_orphans.py` use it; the module's docstring lists what
each stand-in does and which environment variables drive it. A test of one
`github.sh` function sources the real file instead and calls it.

## Files

| File | What it is |
|---|---|
| `kustomization.yaml` | The base: its files, the vars, and ConfigMaps `ci-watch`, `ci-reconciler` (the loop) and `ci-checks` (`tools.sh`, `ledger.py`) |
| `overlay-values.yaml` | ConfigMap `argo-ci-overlay`: the Overlay's values and their defaults (never applied) |
| `kustomizeconfig.yaml` | Where `images:` and the vars reach inside Argo's own kinds |
| `rbac.yaml` | ServiceAccounts `ci-runner`, `ci-vm-start` (only reads its run's priority, deletes a finished VM Run an earlier run of the commit left, and creates the commit's VM Run), `ci-poller`, `ci-janitor` and `ci-rerun`, and the least RBAC each needs |
| `scripts.yaml` | ConfigMap `ci-scripts`: `github.sh`, the CI App helpers the steps source, `phases.sh`, which a VM Check's steps use to time their phases, and `record.sh`, the Run Record event sender (`record_event`; tests in `tests/test_ci_record_sender.py`) |
| `checks-lib/tools.sh` | Shipped in `ci-checks` as `tools.sh`: pinned tool installs, `ci_run` / `ci_postgres` / `ci_https_base` / `ci_kind_create` for VM Checks ([VM Lane](docs/vm-lane.md)), `ci_wait_service` for Sandbox Checks ([Sandbox Lane](docs/sandbox-lane.md)) |
| `checks-lib/ledger.py` | Shipped in `ci-checks` as `ledger.py`: the bug ledger. Proves each row of a repo's `tests/bugs.tsv` (its test fails on an assertion before the fix and passes after), and with `--check` is the `_org` bug-ledger Check (a fix commit on a PR asks for a row). The Pull Lane router sends it to a pull-host-1 job only for a Check that names `/ci-checks/ledger.py` |
| `repo-ci.yaml` | WorkflowTemplate `repo-ci`: clone and pick, pending, each plain Check and its report, then the VM Run's start |
| `ci-report.yaml` | WorkflowTemplate `ci-report`: the `github` step both runs call by `templateRef`, which posts every Status and sums `argo-ci/all` |
| `repo-ci-vm.yaml` | WorkflowTemplate `repo-ci-vm`: a commit's VM Checks, one at a time, each taking a VM (`ci-limits` `vm`), and its Sandbox Checks, side by side (`ci-limits` `sandbox`); a VM Check with a `publish` header also gets a throwaway registry, and a publish step pushes its images to `publish-registry` |
| `github-poller.yaml`, `poller/find.sh` | CronWorkflow `github-poller` (its find step is the script `poller/find.sh`, mounted from the hashed ConfigMap `ci-poller-script`: inline, the template was too big for the pod's environment) |
| `rerun.yaml` | CronWorkflow `ci-rerun`: every 3 minutes by default (the Overlay's `rerun-schedule`), runs a commit again once when CI itself broke on it or cleared it as hung, once each time it made way for an Urgent run, or when a PR comment says `/argo-ci rerun` |
| `janitor.yaml`, `janitor/janitor.sh` | CronWorkflow `ci-janitor` (the rules are the script `janitor/janitor.sh`, mounted from ConfigMap `ci-janitor-script`; tests in `tests/argo_ci_poller/test_janitor.py`): every 10 minutes, stops or deletes runs that died or hung, and the pods and volumes they left, in this namespace and Argo Workflows'; restarts the workflow controller when its lock is wedged (runs wait while none hold a slot, or while the controller's own metrics show it holding more `ci-limits` slots than the runs record, a ghost lock; if the metrics can't be read it judges from the runs alone); clears a `github-poller` run the workflow controller lost (rule 2d: it says Running while every pod ended `stall-after` (3) minutes ago, or it is 3 minutes past its `activeDeadlineSeconds`, so `concurrencyPolicy: Forbid` holds every later poll): marks it `argo-ci/stalled-since`, which alone makes the controller look at it again, and deletes it if still so `stall-delete-after` (2) minutes later; stops a Normal run to make room for a waiting Urgent one, and marks a stopped run still queued for github-poller to end and delete; sorts pods by cause (a pod that fails to start stops its run and quarantines the Check and image, a volume affinity conflict is fixed, "cluster full" is reported not deleted) and deletes dead pods |
| `quarantine.yaml` | ConfigMap `ci-quarantine`: the Checks and images that failed to start, written by the janitor and reconciler, each entry dropped after 30 minutes or a new release |
| `first-seen.yaml` | ConfigMap `ci-first-seen`: with the direct route on, when `github-poller` first saw each new head, so it waits 5 minutes from then for the pull host to claim it ([direct route](docs/direct-route.md)). Shipped empty; with the route off nothing reads or writes it |
| `flaky.yaml` | ConfigMap `ci-flaky`: the flaky list (#546). A Check that fails then passes on the same commit 3 times in 7 days goes on it: it still runs and posts, but a failure posts as a success that says `Flaky (quarantined), failed ...`, so `argo-ci/all` does not wait on it. It leaves after 5 clean commits or at 14 days, and cannot come back for 7 days after a deadline exit. Kept by `github-poller` (`flaky_update` in `scripts.yaml`, from the statuses of commits that no longer have a run, so up to 2 hours after a re-run that passed), read by the report step; every status the Check posts ends with where it stands on the list |
| `watch.yaml`, `watch/ci-watch.sh` | Deployment `ci-watch`: every minute, reads the Backlog (runs waiting and running, idle slots, the CronWorkflows, out-of-memory kills, what the poller, janitor, router and status reporting say they can reach, and the share of its hourly GitHub calls each control loop saw left per installation) and serves it to Prometheus (PodMonitor) |
| `reconciler.yaml`, `reconciler/reconciler.sh` | Deployment `ci-reconciler`: runs the janitor's rules (`janitor/janitor.sh`) every minute under the `ci-janitor` ServiceAccount, and serves when its last sweep succeeded to Prometheus (alert `ArgoCIReconcilerStale` after 3 minutes). It needs an image with `sh`, `curl`, `jq`, busybox `httpd` and `openssl` (github.sh's CI App sign-in, for the healer), running as user 65534, baked in so nothing installs at runtime: an Overlay builds one and sets `images:` for `docker.io/library/argo-ci-reconciler`. The CronWorkflow stays until it is proven |
| `heal/heal.sh` | The healer, run by `ci-reconciler` after every sweep and woken by Alertmanager on its webhook (Service `ci-reconciler`, `:9100/cgi-bin/alert`): re-dispatches PR heads with no CI status, restarts failed polls and unready control pods, moves CI pods off NotReady nodes, and gives up into ConfigMap `ci-heal-state` after 3 tries; ConfigMap `ci-dispatch` holds each head with no Status. Nobody is paged ([self-heal](docs/self-heal.md)) |
| `observability/` | Alerts and Grafana dashboards: PrometheusRules `argo-ci` (Backlog, Wait and stuck runs) and `argo-ci-{controller,outcomes,delivery,phases}`, each `rules/<group>.yaml` with promtool tests in `rules/<group>.test.yaml`; PodMonitor `argo-ci-workflow-controller`, which scrapes the Argo Workflows controller (its `metrics` port, over TLS as Argo serves it by default) for the Outcome metrics; ConfigMaps `argo-ci-dashboard-{overview,now,performance,failures,investigate,resolution}` from `dashboards/*.json`, which Grafana's sidecar loads into the "Argo CI" folder |
| `admission.yaml` | ValidatingAdmissionPolicy: a privileged pod in the namespace must be in a VM; no host network, PIDs, IPC or files |
| `netpol.yaml` | Network policies (`components/cilium` after #140): other CI pods reach DNS, the API server and outbound HTTPS only; Prometheus may scrape ci-watch; a publishing VM Check's pods may reach its own registry. Sandbox and VM pods are left out of the base policy |
| `components/cilium/sandbox-egress.yaml` | Sandbox and VM pods' own policy: DNS, the API server's ports and nothing in; the Overlay's allowlist adds hosts ([Sandbox Lane](docs/sandbox-lane.md#network)) |
| `kyverno-exception.yaml` | Policy exception for the VM Lane's privileged pods (`components/kyverno` after #140) |
| `priority-urgent.yaml` | PriorityClass `argo-ci-urgent` (500): check pods of Urgent runs outrank ordinary check pods and may evict them (an evicted Check runs again) |
| `limits.yaml` | ResourceQuota and LimitRange for the namespace, and `ci-limits`: how many runs and VM Checks at once, and whether VM Checks run (`vm-lane`) |
| `components/` | Optional parts an Overlay turns on: `components/vm-lane`, `components/sandbox-lane`, `components/cilium`, `components/kyverno`, `components/pull-lane` (Jobs a Pull Agent claims, and the router that sends a sandbox Check marked `run-on` to one, [Pull Lane](docs/pull-lane.md)), `components/intake` (push-only endpoint for remote pull-agent hosts, [Intake](docs/intake.md)), `components/canary` (the hourly Canary Run that posts `argo-ci/canary`, values `canary-repo`, `canary-branch` and `canary-schedule`, [GLOSSARY.md](../GLOSSARY.md)), `components/log-archive` (empty until #140 and #144, but `components/cilium` lets Prometheus scrape the controller) |
| `docs/` | [VM Lane](docs/vm-lane.md), [Sandbox Lane](docs/sandbox-lane.md), [Pull Lane](docs/pull-lane.md), [Watched Repos](docs/watched-repos.md), [CI App](docs/github-app.md), [logs](docs/logs.md), [Intake](docs/intake.md), [direct route](docs/direct-route.md), [self-heal](docs/self-heal.md) |

## Checks

Each Check is a script in the Overlay's `checks/<owner>.<repo>/<name>.sh`,
shipped in ConfigMap `ci-checks` as `<owner>.<repo>.<name>.sh`, and posts
the Status `argo-ci/<name>`. Its header says how it runs:

```sh
# argo-ci lane: vm                       # plain, sandbox or vm
# argo-ci image: <image>                 # plain and sandbox: the image to run in
# argo-ci paths: argocd/** tests/x/**    # optional: run only if these changed
# argo-ci fetch: owner/repo@<sha>:<dir>  # optional, sandbox and vm: a second repo at /ci/<dir>
# argo-ci timeout: 60                    # optional, vm or sandbox: minutes the Check may run, 1 to 90 (vm 35, sandbox 40)
# argo-ci history: full                 # optional, sandbox with run-on: the host fetches every commit, not only the tested one (the Agent's source_fetch full_history)
# argo-ci fallback: none                # optional, sandbox with run-on: never run in the Sandbox Lane; a host that doesn't take it gets it offered again, up to vm-reoffer-cap offers (more while the host is busy, up to vm-busy-wait-seconds), then "Did not run" (docs/pull-lane.md, Checks on a host)
# argo-ci shards: 3                      # optional, sandbox, or vm on a routed lane (ci-limits vm-run-on) that publishes nothing: runs the Check 3 times side by side (2 to 8), each with CI_SHARD (1..3) and CI_SHARDS, joined into argo-ci/<name> (docs/vm-lane.md, Sharded Checks)
# argo-ci run-on: pull-host-1                  # optional, sandbox without Services: a Pull Lane host's Agent runs it (docs/pull-lane.md)
# argo-ci reuse: tree                   # optional, no fetch line: skip the Check when an earlier commit of the PR (on a branch head: of the PR whose merge made it) passed it with the same files under its paths, script and image ("Reused from <sha>")
# argo-ci service: <name> <image> <port> # optional, sandbox only: a Service beside it
# argo-ci service-env: <name> KEY=value  # optional: that Service's environment
# argo-ci service-command: <name> <word> ...  # required per Service: entrypoint then cmd
# argo-ci skip-status: <context> <text>  # optional: posted as success when paths skip the check
# argo-ci pr-skip-when: gitleaks         # optional, Ring Check (_org or _type-): Skipped on a pull request of a repo that has its own Check of that name (Skip Reason covered_by_repo_check); branch pushes still run it
# argo-ci nightly: yes                   # optional, _org Check: the Nightly Scan (nightly-scan.yaml) runs it on every Watched Repo's default branch each night
# argo-ci publish: <project>/<name> ...  # optional, vm only: images to publish
# argo-ci release: <branch> <secret> <owner/repo>  # optional, vm only, no publish: after it passes on <branch>, its release mode runs with an App token for <owner/repo>
# argo-ci release-image: <image>         # with release: the release step's image, pinned
# argo-ci name: Secret scan              # the Check's name in words, two to four, the reader's name and never the tool first
# argo-ci looks-for: Keys and tokens committed by mistake.   # one sentence: what it looks for
# argo-ci plain: Reads every changed file for anything that looks like a credential.  # a paragraph; further plain: lines are joined with spaces
```

The last three are the Check's words for the Pane (the Run Record carries
them with the Check's first event; spec #673). A Check without them shows its
key and a "no description yet" tag on the pull request page, never a blank.
Its Band (every repo, repos like this one, this repo only) is worked out from
the Check's key and is never typed.

`skip-status` is for a status that something outside Argo CI posts once the
Check has run, such as a deploy's after an image build. When `paths` skip
the Check (even while its Lane is off), the setup step posts it as success,
so a PR that requires it doesn't wait forever. It can't name an `argo-ci/`
status.

`publish` is for a VM Check that builds images. The Check gets
`CI_REGISTRY`, a registry with no login that lives only for that Check,
pushes each image there, and writes one `<project>/<name> <digest>` line per
image to `/tmp/digests`. If the Check passes, the publish step, which runs
no PR code, copies each named image by that digest to
`<publish-registry>/<project>/<name>` as `pr-<n>-<sha>` (a PR's own head) or
`<branch>-<sha>`, with the push credential in `publish-secret`, which the VM
never sees. A failed push fails the Check. Only that Check's VM and publish
pods may reach its registry (`components/cilium`, `netpol-ci-registry`).
The Overlay's `publish-registry` must be reachable on port 443 at a public
address, since that is all `components/cilium` lets CI pods reach.

`release` is for a VM Check that publishes something with a GitHub App's
token (a GitHub Release, say). It runs as a publishing Check does, on the
cluster's VM with its throwaway registry, and may hand files to the release
as `<project>/<name> <digest>` lines in `/tmp/digests`. Once it passes on a
run of `<branch>` (never a pull request), the release step, as ServiceAccount
`ci-release`, downloads the tested commit for itself, mints an installation
token for `<owner/repo>` alone (contents write) from the App key in Secret
`<secret>` (`app-id`, `private-key`; name it `ci-release-<something>`, which
only `ci-release` pods may name, `rbac.yaml`), and runs the Check's file again
in `release-image` with `CI_RELEASE=1`, `GITHUB_TOKEN`, `TARGET`,
`CI_REGISTRY` and `CI_DIGESTS`, in the source. Exit 0 passes, exit 75 ("not
yet") is tried again after 2, 4 and 8 minutes and then left for the next
commit (the Check passes), any other exit fails the Check. The token is
revoked at the end and never printed; the VM never sees the key. While
`<secret>` does not exist at all (its App is made after the merge that wires
the step) the release is skipped and the Check passes on its own result; a
Secret with only one of its two keys fails it. The release
mode must be safe to repeat: it runs on every commit of `<branch>`.
Only one run releases to `<owner/repo>` at a time: on `<branch>` the whole
publishing Check takes the mutex `ci-release-<owner>.<repo>` with the VM, so
a second commit waits (holding no VM) and its stale gate then skips it if it
is no longer the branch's head.

- **Plain Lane**: the Check's own image, in the clone (read-only, full
  history). For tools that only read the files: gitleaks, checkov,
  shellcheck.
- **Sandbox Lane**: anything that runs the PR's code without Docker, in a
  sandbox apart from the node's kernel, with its Services beside it
  ([Sandbox Lane](docs/sandbox-lane.md)).
- **VM Lane**: Checks that boot a cluster or need Docker, in a throwaway VM
  with its own Docker ([VM Lane](docs/vm-lane.md)).

A pull request can't change what runs: the Checks come from the Config
Repo's default branch through `ci-checks`, never from the pull request.

### Trusted Checks

A Check's script comes from `ci-checks`, but the scanner or tests it runs
from the checkout are the PR's, so a PR could make its own Check pass by
replacing them with `exit 0`. A Trusted Check runs those from the default
branch instead and reads the PR's checkout only as data:

```sh
# argo-ci fetch: <owner>/<repo>@main:trusted   # the default branch's tree at /ci/trusted
. /ci-checks/tools.sh
ci_trusted tests scripts/check-x.py   # these paths of the checkout become main's
tests/x/run.sh                        # runs main's test against the PR's code
```

`ci_trusted` copies each named path of main's tree over the checkout (or
removes the PR's copy when the default branch has none), refusing a path that
runs through a symlink in the checkout. Main's tree comes from:

- `/ci/trusted`, a `fetch` entry (space separated on the one fetch line;
  every lane downloads each). On the VM Lane and the cluster's Sandbox Lane
  the download's token travels in a Secret.
- Otherwise the checkout's history, for a `run-on` Check with
  `# argo-ci history: full`: `CI_BASE_SHA`, else the tested commit, only
  when it is an ancestor of the default branch as the runner's clone has it
  (`refs/remotes/origin/<default>`). The Pull Agent makes no clone: its
  `source_fetch` fetches the one commit, and on a `history: full` job also
  the remote's default branch into `origin/<default>` with `origin/HEAD` on it
  (ci-pull-agent). An Agent without that leaves no such
  ref, and every push to main fails here. Never judge it by its shape (one parent,
  a merge's message): pull-host-1's direct route tests a PR's head itself, and a PR
  into another branch, or a head with such a PR, gets no `CI_BASE_SHA`.
  Anything else fails. A `run-on` Check must
  not fetch its own repo: the Pull Lane router mints a one-time download link
  for each fetch entry, which the Argo UI shows. Its image needs `git`.
- Neither (the cluster's Sandbox Lane for a `run-on` Check, which has no
  history, or a shallow checkout): the check fails; it never runs the PR's copy.

What follows:

- A test or scanner changed by a PR first runs once it is on the default
  branch: the PR's own copy is replaced. A PR that changes behaviour and its
  test together fails the old test; land the test so it accepts both first.
- Exact-match data that a code change must update with it (a render
  test's expected output, a generated file and its generator) stays the
  PR's: the Check saves it before `ci_trusted` and puts it back after
  (`argo-ci-render.sh`). The test code and its rules are main's, and so is
  anything that loosens a rule (an allow-list, a vendored schema). A list a
  code change must extend with it (the render test's metric names) stays the
  PR's, and the Check prints its diff against main's.
- A fetch entry reads the default branch's tip when the run starts, not the
  PR's base (`CI_BASE_SHA`, which the history route reads). Once main moves
  past a PR's base, a fetch-based Check runs newer tests against the PR's
  older merge, and an `/argo-ci rerun` of an old head may read a different
  test than its first run. A fetch-based Check that fails on an old PR for a
  test it does not touch is read as "merge main".
- A fetch line rules out `reuse: tree` (`rules/reuse-headers.py`).
- The code under test is still the PR's, run by the trusted test, as before.
  It runs in the test's own process when the test imports it (a
  `SourceFileLoader` of `scripts/pull-host-1-watched-file`, the keycloak-agent
  wizards), so it can end that process with status 0 (`os._exit(0)` at import)
  before any assertion runs. A green Trusted Check proves its test and rules
  are main's, not that the PR's code could not stop them; review such a
  change to imported code as you would a change to the test.
- Each Overlay's README says which of its Checks are Trusted today; a Check
  not on that list that runs a test from the checkout still runs the PR's
  copy, so a PR can make it pass by editing that test.
- Python puts the current folder first on its path for `python3 -m` and
  `-c`, so a Trusted Check runs `python3 -P -m ...` (Python 3.11+), and
  installs from `/`: a `unittest.py` the PR adds at the top can't stand in.
- shellcheck reads the first `.shellcheckrc` above each script it checks, so a
  Trusted Check runs `shellcheck --norc`: a PR's rc file in any folder can't
  switch checks off.

## Long waits

`ArgoCILockWaitLong` fires when a CI run has waited more than 30 minutes
for the `route` lock, the `repo-ci` lock or the pod quota (a pod the
ResourceQuota refused). ci-watch publishes `argo_ci_lock_wait_seconds{lock,
run, holder}`: the longest wait per lock, the run that waited it, and the run
holding the most of that lock (for the quota, the run with the most live
pods). A repo waiting behind its own `route.<share>` or `sandbox.<share>`
(`route-shares` and `sandbox-shares` in `ci-limits`, `limits.yaml`) is
published but does not fire it. The alert's
summary names both; its labels carry only `lock`, so a holder that changes
between scrapes does not restart or repeat it.

## Argo's helper containers

Argo adds an `init` and a `wait` container to every pod. Their CPU and
memory requests are set here, not by the controller's executor default
(often 100m CPU each, in a controller ConfigMap many installs don't manage
from Git): `repo-ci` and `repo-ci-vm` set both to 20m CPU and 64Mi in a
Workflow-level `podSpecPatch`, and `pull-lane-router`'s `route` template
sets them to 10m (a template's patch goes on after the Workflow's, so it
wins). A resource template's pod has no `wait`, so `create-vm-run` deletes
the bare one that patch would add. Their limits stay the namespace
LimitRange's, so they can still burst. The render rule `pods-inside-quota`
checks all of this.

## Images

Every step's image is pinned by tag and digest, from its public registry
(`docker.io/library/alpine`, `docker.io/library/docker`,
`docker.io/library/buildpack-deps` for the Sandbox Lane's download), so a retagged
upstream image can't change what runs. An Overlay with a registry mirror
maps those names to it with `images:` (`newName` only); the digests stay
the same. To bump a version, change the tag and the digest together.

Images that a VM Check's tests start inside their own Docker are pinned by
the tests themselves, and come through the Docker daemon's
`--registry-mirror` (the Overlay's `vm-registry-mirror`, `mirror.gcr.io` by
default), since a pull-through proxy project can't always act as a Docker
registry mirror.
