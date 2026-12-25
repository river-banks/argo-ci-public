# Self-heal

Argo CI finds and fixes its own faults. No person is paged: every alert the
Engine raises goes to an agent action, and a fault the healer cannot fix is
handed to the agents that own CI, not to a person's phone.

```
 Prometheus alerts ──► Alertmanager ──► ci-reconciler webhook (:9100/cgi-bin/alert)
                                              │ wakes the loop early
                                              ▼
 every minute:  janitor sweep ──► healer pass (heal/heal.sh)
                                   │  re-reads the facts: Prometheus,
                                   │  the Kubernetes API, GitHub
                                   ▼
                     playbooks: dispatch · poller · pod · node
                                   │
               ┌───────────────────┼────────────────────────┐
               ▼                   ▼                        ▼
     fixed (fault gone)   tried again with backoff   gave up after 3 tries
                          (each try said on the PR)  ─► ci-heal-state
                                                       ArgoCIHealGaveUp
```

With a direct route it also tells a pull request that its run finished, last
in each pass ([Finished runs](#finished-runs)).

## The parts

| Part | Where | What it does |
|---|---|---|
| Healer | `heal/heal.sh`, run by `ci-reconciler` (`reconciler/reconciler.sh`) after every janitor sweep, and early when an alert calls its webhook | One pass of the four playbooks below, then the finished runs. An alert only makes the next pass come sooner, so a lost or late alert can delay a fix but never stop one |
| Webhook | `ci-reconciler`'s busybox httpd, `POST :9100/cgi-bin/alert`, Service `ci-reconciler` | The receiver an Overlay's alert route points Alertmanager at (`alert-integration: webhook`). It touches a wake file; nothing in the request is trusted or run |
| Dispatch state | `watch/ci-pr-status.sh`, every 3 minutes | Serves `:9101/dispatch.json` (every open PR head: `repo`, `pr`, `sha`, `state`, `checked`, `first_seen`, `unchecked_seconds`, and `finished` when the direct route finished it) on Service `ci-pr-status`, which the healer reads, and the metric `argo_ci_pr_head_unchecked_seconds` the alerts use. The healer never acts on that metric: a remote-written series could name any repo and PR |
| Heal state | ConfigMap `ci-heal-state`: `state.json` (every fault, its tries and whether it was given up on) `escalated.tsv` (one line per fault given up on) and `finished.json` (the finished runs told, and each one's missing logs) | What the healer saw and did. Shipped empty |
| Per-PR signal | ConfigMap `ci-dispatch`: `dispatch.json`, every head with no Status past `DISPATCH_AFTER`, how long, the healer's tries and whether it gave up | For agents and a job watchdog to treat "CI never reported" as stuck (900 s or more). A reader ages each head by the ConfigMap's age, and takes a view older than 900 s as stale (the healer cannot see GitHub), never as stuck. Shipped empty |
| Alerts | `observability/rules/heal.yaml` | `ArgoCIHealGaveUp` (a fault given up on), `ArgoCIHealerStale` (no good pass for 10 minutes) and `ArgoCIFailedCheckLogMissing` (a failed Check whose log the pull request never got). All go, like every alert, to the webhook |

## Playbooks

Each fault has a fingerprint kept in `ci-heal-state`. A try waits `BACKOFF`
minutes after the last (5, 10, 20, 40), at most `HEAL_MAX` (4) tries; after
`HEAL_GIVE_UP` (3) the fault is given up on and handed on.

| Fingerprint | Found by | Each try |
|---|---|---|
| `dispatch:REPO#PR@SHA7` | an open PR head with no `argo-ci/` Status for `DISPATCH_AFTER` (300) seconds | deletes the head's finished run by uid (the poller starts it again), drops the repo from `ci-poller-cache` (the next poll reads it in full), starts a poll if none ran lately, and comments on the PR with the attempt number. Only a head that is due costs a GitHub read, at most `DISPATCH_MAX` (10) a pass, and GitHub must still show the PR open at that head |
| `poller` | no `github-poller` run started in `POLLER_QUIET` (600) seconds, or its last `POLLER_FAILS` (3) runs all failed | starts one poll (never two at once) |
| `pod:NAME` | a Deployment's pod in the CI namespace not Ready for `POD_UNREADY` (300) seconds | deletes it by uid, at most `POD_CAP` (3) an hour each; on a NotReady node with no grace, so it is not left Terminating. Never itself |
| `node:NAME` | a node NotReady | moves CI's pods off it (the pod playbook). Resetting the node's VM is an Overlay part on the host (it can't be done from inside the cluster); the healer gives up after `NODE_GIVE_UP` (4200) seconds |

Stuck runs are the janitor's, every sweep (`janitor/janitor.sh`): each
Check's own `timeout` ends its step (Argo's deadline), a run started more
than `stop-after` minutes ago is stopped (rule 1), a VM slot held by a run
whose VM step stopped making progress is freed (rule 1c), and a re-run
clears the run a pre-empted VM run left behind before it starts again
(`rerun.yaml`). The poller then starts the head again.

## Finished runs

A commit Status wakes no agent; a comment on the pull request does. For the
cluster's own runs `ci-report` posts that comment. A run the direct route
finishes ([direct-route.md](direct-route.md)) gets none from there, and the
pull host's App can't comment on a pull request, so the healer does it. With
no `DIRECT_ROUTE_LOGIN` none of this runs.

- **What starts it**: `finished` in `dispatch.json`: the head's newest
  `argo-ci/all` is final and the direct route's.
- **When**: once for each such Status, on the pull request, while it is open
  and still at that head (read again just before posting) and the Status is
  under `FINISHED_AGE` (3600) seconds old. The comment's first line,
  `<!-- argo-ci-finished:SHA:STATE:STATUS_ID -->`, is the record: a pass
  that finds its own there posts nothing. A re-run that ends again has a new
  Status, so it is told again.
- **What it says**: passed is one line. Failed or broke is one line naming the
  Checks, then for each failed Check its Status's description, an evidence
  line and its log.
  A pull request that GitHub says conflicts with its base is told to merge
  the base in first.
- **The evidence line** is not a verdict. `error`: CI broke, so probably not
  this change; but one that `timed out` may be the change's doing, so it is
  compared with the default branch too. A pass on the same commit: flaky.
  Otherwise the newest of the default branch's last 5 commits on which the
  Check really ran decides. Failed there too: probably not this change.
  Passed there: that alone doesn't tell a break from a flaky Check. A skipped
  or reused result is not a run, and a quarantined or report-only failure is
  read as the failure it was, though its Status is a success.
- **The log** comes from the comment the Status links to: a comment by
  `DIRECT_ROUTE_LOGIN` on an ordinary issue of the same repo, whose first line
  names the commit, with each Check's part between `<!-- check NAME -->` and
  `<!-- /check NAME -->`. No other link is followed. The log is what the pull
  request's own code printed, so it is kept in a code fence it can't close,
  and no line of it can start with `/argo-ci`. Logs that don't fit in one
  comment are cut from their start. A log that GitHub fails to serve is waited
  for until the Status is `FINISHED_LOG_WAIT` (600) seconds old. With no log
  the comment says so.
- **A missing log** is counted for 24 hours, while the head is open, in
  `argo_ci_failed_check_log_missing{repo}` (alert
  `ArgoCIFailedCheckLogMissing`). Only a Check that failed on the direct
  route counts: one that CI broke on (`error`) may never have run, and the
  cluster's own logs are behind its Statuses' links.
- **Limits**: it runs after the other playbooks have written their state and
  metrics, so it can't hold them up: at most `FINISHED_MAX` (5) heads a pass,
  none started later than `FINISHED_UNTIL` (45) seconds into it, all cut off
  at `FINISHED_LIMIT` (75) seconds, which counts as a failed pass. A head that
  was tried goes behind those that were not, so a slow one can't starve them.

## GitHub permissions

The healer asks for a token of its own for one repo at a time, with
`pull_requests: write`, `contents: read`, `statuses: read` and
`metadata: read` (`HEAL_TOKEN_PERMS`). GitHub takes a comment on a pull
request only with `pull_requests: write`; `issues: write` gets a 403 there.
**That permission could also approve a pull request.** The healer never calls
the reviews API, and its token is given to no other step.

A failed Check's log is on an ordinary issue, which it reads with a second,
read-only token (`HEAL_LOG_TOKEN_PERMS`, `issues: read`). A CI App without
the Issues permission (GitHub refuses that token with a 422) still comments; if GitHub then won't serve the log, the
comment says no log arrived and `ArgoCIFailedCheckLogMissing` fires.

## Invariant

No open PR head the poller should check goes 15 minutes without an
`argo-ci/` Status and without the healer acting on it: the first try comes at
5 minutes, the next by 15 (`tests/argo_ci_heal`, `InvariantTests`; the
watchdog's `ArgoCIStatusesNotLanding` is the outside check of the same thing).

## Settings

All on the `ci-reconciler` Deployment's environment (`reconciler.yaml`):
`HEAL` (empty switches the healer off), `HEAL_LIMIT` (default 90 s; its time comes out of the next `INTERVAL`), `DRY_RUN` (true: logs
what it would do, changes nothing), `PROMETHEUS_URL`, `DISPATCH_URL`
(ci-pr-status's `dispatch.json`; one older than `DISPATCH_STALE`, 900 s, is a
failed read), `DIRECT_ROUTE_LOGIN` (the Overlay's `direct-route-login`; empty: no
finished runs are told), and the thresholds
above. RBAC: Role `ci-healer` (`rbac.yaml`): create Workflows, read the
poller CronWorkflow, read and patch the three ConfigMaps by name.

## Tests

`tests/argo_ci_heal/test_heal.py` runs the real `heal.sh` against fake
Kubernetes, Prometheus and GitHub APIs, one test per fault put in place on
purpose, and `FinishedTests` for the finished runs; `tests/argo_ci_heal/test_pr_status.py` runs `ci-pr-status`'s read
for `dispatch.json`. Both run under busybox ash and dash
(`HEAL_TEST_SHELL="busybox sh"` picks the shell). An Overlay can run
them as a Check of its own.
