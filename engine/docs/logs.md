# Logs and why a run failed

Everything an agent needs to know why a commit is red is in its Statuses on
GitHub, so no one has to read the cluster for it:

- A Check that ran and failed: `argo-ci/<check>` says `Failed (exit N):
  <last error line>` (VM Checks; a plain Check's says `see the run`). The
  line is the first of: a timeout, Python unittest's first failing test and
  its exception, the last `FAIL`/`ERROR`/`fatal:` line, the last line with
  an error word, the last line.
- CI itself broke (the clone, a pod or the cluster failed before a result):
  `argo-ci/all` is `error` and says `CI broke at <step>: <Argo's message>`.
  `ci-rerun` runs such a commit again once by itself.
- A run stopped on purpose (newer commit, or `ci-janitor` clearing a hung
  run) says `Stopped before it finished ...`.

A comment on the PR with a line starting `/argo-ci rerun`, from the repo's
owner, a member, a collaborator or anyone else with write access to it (a
private org member included), runs its head again, once per comment.
Argo CI posts no PR comments of its own; Statuses are its only output.

Each Status links to its run in the Argo UI (the Overlay's `argo-ui`), or,
with an artifact store (below), each Check's Status to its full log there.
A passed run is kept for 2 hours and any other for a day, then deleted,
and its Status link with it. So are the logs of `clone`, the plain
Checks and any pod that failed; other pods are deleted when they succeed,
and a VM keeps no logs at all, so without an artifact store a VM Check's
full log is gone with it.

## Keeping full logs in an artifact store

An Install that names an artifact store keeps every step's full log there,
VM Checks included; one that names none works as before. Argo Workflows
does the keeping (its `archiveLogs`): each step's log becomes that step's
output artifact `main-logs`, uploaded before its pod goes, so it outlives
the pod and the VM.

To name a store, the Overlay:

1. adds Argo's ConfigMap `artifact-repositories` to the Install's
   namespace, holding the store under a key of its choosing (S3, GCS,
   Azure, MinIO and the rest, in the format of Argo's docs page
   "Configuring Your Artifact Repository"), and the Secret with the
   store's keys that it names. Leave its `keyFormat` out: the Status links
   assume Argo's default, `{{workflow.name}}/{{pod.name}}`;
2. turns on the component `components/log-archive`;
3. sets two values in ConfigMap `argo-ci-overlay` (the build stops without
   either): that key as `log-store`, and as `log-url` the address a browser
   reads the store's keys at (the bucket's web address, or a proxy in front
   of it), so a Check's log is at `<log-url>/<run>/<pod>/main.log`.

```yaml
resources:
  - artifact-repositories.yaml   # ConfigMap artifact-repositories, key ci-logs
components:
  - <the Engine>/components/log-archive
patches:
  - patch: |
      apiVersion: v1
      kind: ConfigMap
      metadata:
        name: argo-ci-overlay
      data:
        log-store: ci-logs
        log-url: https://ci-logs.example.org
```

Both run templates, `repo-ci` (the clone and the Plain Lane) and
`repo-ci-vm` (the VM Lane), then archive every step's log to that store
(`spec.archiveLogs`, `spec.artifactRepositoryRef`); the render test's
`log-archive` rule and sample `log-archive` check both.

Each Check's Status then links to its own log in the store,
`<log-url>/<run>/<pod>/main.log#argo-ci-run=<the run's uid>`: the Check's
pod writes its name (downward API) as an output, and its report builds the
link from it. That link keeps working after the run is deleted; the store's
own lifecycle rule decides how long. The browser never sends the
`#argo-ci-run=` part; `finish` counts a run's Statuses by it, as it counts
the others by the run's link. Who may open the link is the store's (or its
proxy's) business. A re-run (`ci-rerun`, `/argo-ci rerun`) starts the commit
again under the same run name, so its pods, and so its logs, get the same
names and store keys: the re-run's log overwrites the earlier run's. The Status keeps its last error line. `argo-ci/setup`,
`argo-ci/all` and a Check that never got a pod or didn't run ("Did not
run: see the run") still link to the run, and
in the Argo UI each step shows its log too, read back from the store once
its pod is gone. With `components/cilium` on, the store must be reachable
on port 443 outside the private ranges, or the Overlay adds a network
policy for it.

## One ruler for both routes

Whichever route answers a commit, the cluster (ci-report, `finish` and
`report`) or a pull host on the Direct Route (pull-host-1's Agent), it records the
same measurements under the same names and labels, so the weekly
Performance Review and the Performance dashboard read one series for both
(spec #1243). Prometheus names, as the Review's queries
(`performance/queries.json`) read them:

| Metric | Kind | Labels | One per |
|---|---|---|---|
| `argo_workflows_ci_time_to_feedback_from_push_seconds` | histogram, buckets 15, 30, 60, 120, 180, 300, 360, 600, 900, 1200, 1800, 2700, 3600, 7200 | `repo`, `install`, `vm`, `route`, `superseded` | commit whose push time is known, when `argo-ci/all` is set |
| `argo_workflows_ci_check_attempts_total` | counter | `repo`, `check`, `install`, `route`, `attempt` | Check attempt that ran and reported a result |

- `install`: the Install's name (the Overlay's `install-name`); the Agent
  uses the name of the Install it serves.
- `vm`: `true` when the commit needed a VM Run (VM Lane Checks), else
  `false`. A commit with only Sandbox Lane Checks is `false`.
- `route`: `cluster`, or `direct` for a commit a pull host answered itself.
- `superseded`: `true` when the commit's run was Stopped for a newer push
  (GLOSSARY.md, Superseded; the poller's `argo-ci/stop-reason: newer-commit`,
  not a run Stopped because its PR closed, nor a run whose steps all finished
  before the Stop landed). The Review and the board's push p50/p95 recording
  rules count these and leave them out of the timings. Only started runs are counted: a queued run the
  poller deletes for a newer push never reaches `finish`.
- `attempt`: `first` when no other run has a result for this Check on this
  commit (from either route); `asked` when someone asked for it (a run
  `ci-rerun` started: a `/argo-ci rerun` comment, or its one retry after CI
  broke); `unasked` otherwise: a Double Run (GLOSSARY.md). The cluster tells
  them apart by the commit's Statuses on GitHub, leaving out its own run's.
  A Status that only closed a Check that never answered is no result: one
  whose description starts `Did not finish. `, `CI broke`, `Stopped`,
  `Did not run` or `superseded by `, each maybe behind a soft ring's
  `Report only, not enforced: `.
  Every run `ci-rerun` starts counts as `asked`, including its own re-runs
  after a pre-emption or a cleared hung run. `unasked` is every other run
  that answers a Check again: the two routes answering one commit twice, and
  also the cluster alone re-running Checks a lost run already reported when
  it starts a Queued Again commit afresh (`route=cluster`).

The cluster alone also counts `argo_workflows_ci_flaky_runs_total` (`repo`,
`check`, `install`, `since`: the day, `YYYY-MM-DD`, the Check joined the flaky
list), one per attempt of a Check while it is on the flaky list, for the
trust Target's Flaky list size and age.

Counters are lower bounds. A counter's series appears at its first increment
with the value 1, and this Prometheus does not ingest created timestamps, so
`increase()` never sees that first increment. A series that counted once in
the week reads 0: the first `unasked` attempt per (repo, check, route), and a
Check that joined the Flaky list and ran once. The trust and doubles sections
treat these counts as at least the number shown, or read the Flaky list itself
for its size and age.
