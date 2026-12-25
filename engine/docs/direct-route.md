# The direct route: the cluster's side

A pull host (see [pull-lane.md](pull-lane.md)) can also poll GitHub itself
and run a commit's Checks without the cluster: the direct route. The Engine
then becomes the fallback. This page is the cluster's half of that contract.
The pull host's half lives with the pull host (ci-pull-agent's `github`
source, and the pull host's own runner docs).

The route is off unless the Overlay sets `direct-route-login` to the login
the pull host posts its Statuses as. Off, nothing below happens and the
Engine reads only its own Statuses, as before. `direct-route-repos`
(owner/name words) names the repos the pull host claims, so only their new
heads wait for it; empty means every watched repo.

## Who owns a commit

The commit's Statuses on GitHub are the only record.

- **A claim** is an `argo-ci/all` Status whose description starts
  `<name>: claimed <time>` or `<name>: took over from <name> <time>`. The
  pull host claims with the first and refreshes it every 5 minutes while
  its jobs run. A refresh made while any of the commit's own runs is
  running there says how many: `<name>: claimed <time>, running <n>`
  (ci-pull-agent #146; an older agent never says it). It counts a run only
  from when it starts until its own timeout, so a hung job stops holding off
  a takeover then, and a job waiting on a stalled lane never counts
  (ci-pull-agent `internal/jobsource/github/queue.go`, `running()`). The
  cluster claims as `cluster: claimed <time>` when it
  starts a commit it waited for, and takes over as
  `cluster: took over from <name> <time>`. The name is everything before
  the first `: `.
- **The owner** is the claim with the lowest id among those since the last
  takeover, or among all claims if there is none (`route_owner` in
  `scripts.yaml`). The pull host reads it the same way.
- Both sides post their claim and then read the Statuses back, and both go
  on only if they own the commit. So when both claim in the same moment,
  exactly one runs it, whichever order the posts and reads land in.
- The cluster's plain `Queued` (on a repo the route doesn't claim, or a
  start that failed) is not a claim. The pull host skips any commit that
  already has an `argo-ci/` Status, so it keeps the pull host off.

## What github-poller does

For each head commit it would start:

| The commit has | The cluster |
|---|---|
| No Status from either | Waits `direct-route-grace-seconds` (120 by default) from its own first sighting, kept in ConfigMap `ci-first-seen`. Never from the commit's date, which a rebase keeps old. Then posts `cluster: claimed <time>` (in place of `Queued`), reads the Statuses back, and starts the run only if its claim has the lowest id. |
| Only the cluster's own `Queued` or `cluster: claimed` | Starts it, as before (a start that failed). |
| A pull host claim, `argo-ci/all` final | Nothing: the pull host finished it. |
| A pull host claim refreshed in the last 15 minutes, and either first made under 30 minutes ago or with a Check result, or a refresh that says `running <n>`, in the last 15 minutes | Nothing. |
| A lost race: the cluster's claim and an older pull host claim | Nothing: the pull host owns it, and the stale takeover still applies. |
| A pull host claim not refreshed for 15 minutes | Posts `cluster: took over from <name> <time>` and runs every Check the pull host has not already passed on the commit. See "What a takeover keeps". |
| A pull host claim refreshed, but nothing else on the commit for 90 minutes (its newest posts are all the pull host's `<name>: claimed` refreshes without `running <n>`, the oldest of them 90 minutes old) | The same takeover (`route_gate`'s `stalled`, pull-host-1-runner #173). The next row already covers every such commit; `stalled` is checked first only so the takeover says why. |
| A pull host claim first made 30 minutes ago (since the commit's last final `argo-ci/all` or takeover) and, for 15 minutes, no Check result (a final state; a pending post does not count) on the commit and no refresh that says `running <n>`, however recent the last refresh | The same takeover. A refresh without `running <n>` only says the pull host is alive, not that the commit's jobs run: on 4 Dec 2026 pull-host-1 refreshed claims on Checks queued on a stalled lane for hours, and nothing took them over. The cluster's own results on Checks handed to it count, so a long run of only those Checks is not taken over whole. One with it counts too: on 24 Dec 2026 a 32 minute Check was stopped and started again (#48). |
| A Check whose newest Status says `<name>: needs the cluster` (claim not stale or stalled) | Runs only those Checks, and posts nothing on `argo-ci/all`. See "Checks only the cluster runs". |
| The cluster's own takeover | Treats it as its own run (the lost-run reconcile may queue it again, and `ci-rerun` may re-run it: "After a takeover the cluster retries"). |

Before it claims or starts a pull request's head, it reads the pull
request again. If the pull request has moved on to a newer head since the
poll read the list, it skips the old head (whose clone could only fail),
stops the pull request's older runs, and marks the new head in
`ci-first-seen` as having waited out the grace, so the next poll claims it
at once unless the pull host has. That new head gets no grace of its own. A
read that fails changes nothing.

The lost-run reconcile (an `argo-ci/all` pending with no run for 10
minutes) never fires on a commit the pull host owns.

Whenever the cluster leaves a commit to the pull host, or waits for it, it
still stops the older runs of the same PR or branch: a newer head exists
whoever runs it.

If `ci-first-seen` can't be read, no commit passes the grace that poll. That
only delays the fallback; guessing could run a commit twice.

When an installation of the CI App has used up its hourly GitHub calls, the
cluster is no fallback for its repos until GitHub's reset, up to an hour on:
it claims nothing there and takes nothing over, and the poll after the reset
goes on from what it knew. The pull host posts as its own App, with its own
calls, so it is not held. Repos of other installations are claimed as usual
([watched-repos.md](watched-repos.md#an-installation-with-no-calls-left)).

## What a takeover keeps

A takeover comes when the pull host is slow or gone, which is when running
everything twice costs most (#48). So the run it starts keeps what the pull
host already passed. repo-ci's clone step asks `route_kept`
(`scripts.yaml`) and doesn't run a Check whose newest Status is the pull
host's own success on this commit. It posts the result again as the
cluster's own, `Kept from the pull host: <its words>`, with the run's link,
so `argo-ci/all` sums the kept and the run Checks alike and "What ci-report
does" below covers it. A kept Check needs no lane, so it stands while its
lane is off.

These run all the same:

- A Check that failed, was stopped, is pending or has no result.
- One the pull host posted a success for that is no pass: a `report-only:`
  failure, or `nothing changed under ...`.
- One with a reuse key from the pull host (`argo-ci-key/<name>`, for a Check
  with `reuse: tree`) that isn't the one the cluster's script, image and
  paths give for the commit's own files, or is newer than the result. For a
  Check the pull host posts no key for there is nothing to compare, and its
  pass is kept.
- One that passed before the pull host's newest rerun claim
  (`<name>: claimed <time>, rerun <id>`).
- One that publishes images or releases: the pull host does neither.
- One the cluster itself passed for the pull host ("Checks only the cluster
  runs"): only the pull host's own passes are kept.

Only the takeover's own run keeps anything. A `/argo-ci rerun`, a re-run
`ci-rerun` makes by itself and a run queued again because it was lost run
every Check. If the Statuses can't be read, every Check runs too.

## After a takeover the cluster retries

The takeover fences the pull host off the commit, so the pull host does not
retry it. When the commit's `argo-ci/all` is then the cluster's own `error`,
`ci-rerun` re-runs it by itself as on any cluster repo (#46): once per
commit when CI broke or cleared a hung run, once per stop when the run made
way for an Urgent run, all within `run-starts-per-hour` unless the PR has
`ci-priority`. The `Re-run ...` Status it posts is not a claim, so the
takeover stays the newest one and the commit stays the cluster's; the new
run carries `argo-ci/takeover: "1"` too. A sweep that died between that
Status and making the run is resumed by the next one. A `/argo-ci rerun` comment on the
commit goes first.

A run the pull host did itself is the pull host's to retry, and on a
pull-only repo (below) the cluster never re-runs a commit by itself.

## Checks only the cluster runs

Some Checks can't run on the pull host (a Check that needs the cluster's
Secrets, say). The pull host marks each one its change touches
`<name>: needs the cluster` and runs the rest itself. The cluster then runs
only those, so no Check runs twice (#1249):

- `route_gate` says `subset`, and `route_subset` (both in `scripts.yaml`)
  names each Check whose newest Status is the pull host's pending hand-over.
  github-poller starts the commit's run with repo-ci's `only` set to them
  and the label `argo-ci/subset: "1"`. It posts no `Queued` or claim, and
  the run makes no Run Record Queued events or check run: the commit is
  still the pull host's.
- repo-ci picks only those Checks. One the cluster has no file for fails
  as `Not run: the cluster has no Check <name>`, and is failed in the Run
  Record, so the sum can't pass without it. One it skips (`paths`, `pr-skip-when`, a report-only Check
  whose lane is off) passes as `Skipped: <why>`, so each hand-over gets an
  answer. A run that breaks before it marks them closes each one with no
  Status from this run as `Did not finish`; a run that succeeded closes
  nothing more. `mark_pending` leaves `argo-ci/all` and `argo-ci/fast` alone,
  and ci-report leaves `argo-ci/all` alone too: repo-ci's finish passes
  `only`, and the vm run's passes `handoff` `direct-route`. repo-ci's
  `handoff` is its vm run, as for any run, so a vm Check it marked pending
  is closed by repo-ci's finish when the vm run was never made.
- Once the cluster has posted on a Check it is no longer offered. While the
  run exists its name keeps a second one from starting.
- The pull host, which still owns the commit, posts `argo-ci/all` once its
  own Checks and the cluster's have results (ci-pull-agent#95), and keeps
  renewing its claim while it waits.
- A subset run lost before its finish (deleted, or never past a controller
  restart) leaves its Checks on the cluster's pending, which nothing else
  ends, and the pull host keeps renewing its claim. With no run of the
  commit left and no unfinished vm run, a Check whose newest Status is the
  cluster's pending for 10 minutes is handed over again (`route_lost`): the
  poller starts those Checks as a new subset run.
- A finished subset run's head is still read. If the pull host hands
  Checks over again (a `/argo-ci rerun` it answered), or its claim goes
  stale, the poller deletes the run so the next poll starts the right one:
  those Checks again, or the whole commit as a takeover. Only once the run
  is 10 minutes old, as for a refused run: one Argo refused before any step
  (or whose exit handler broke) never answers, and would otherwise be made
  again every poll. The head is never cached final while the run is kept,
  so such a rerun is always seen; that costs one Statuses read a poll, the
  same as any head the pull host owns. On a pull-only repo the run is
  deleted only for a fresh hand-over, never because the claim went stale
  or stalled (see "Pull-only repos").

`stale` wins over `subset`: a pull host that stopped renewing will never
sum the commit up.

## Pull-only repos

`direct-route-pull-only-repos` (owner/name words, empty by default) names
the repos whose required `argo-ci/all` is pinned to the pull host: a
ruleset that takes `argo-ci/all` only from the pull host's GitHub App. On
those a cluster result never counts, so a cluster claim or takeover only
keeps the pull host off a head whose PR then gets nothing it can merge
with. Each should also be in `direct-route-repos`. For them,
`github-poller` changes the table above in two rows:

| The commit has | The cluster |
|---|---|
| No Status from either | Never claims it, however long it waits: no grace, no `cluster: claimed`. It logs `<run> is left for the pull host to claim` and leaves the head for the pull host to claim whenever it has a slot. |
| A pull host claim that is stale (no refresh for 15 minutes, or held 30 minutes with no Check result and no `running <n>` for 15) or stalled (only refreshed, without `running <n>`, for 90 minutes) | No takeover. It logs `not taking over <run> from <name> (<why>)`. |

Every other row, and every repo not on the list, is unchanged. A Check the pull host marks `<name>: needs the cluster` still runs on the cluster alone ("Checks only the cluster runs"): that run takes nothing over and posts no `argo-ci/all`, so the pull host still sums the commit up. Once finished, that run is deleted only when the pull host hands Checks over again. On a stale or stalled claim it is kept, since no takeover run would replace it, so its logs and the page its Check Statuses link to stay. The poller logs `<run>: <name>'s claim is <stale|stalled>; its run of only some Checks is kept: <repo> is pull-only`. A head the
cluster already claimed before its repo joined the list stays the
cluster's (the pull host skips any commit with an `argo-ci/` Status): a new
push gets a head the pull host claims.

`ci-rerun` never takes over a `/argo-ci rerun` comment the pull host left
unanswered on a pull-only repo either: it logs why, posts nothing on the
commit, and answers the comment once on the PR (marked
`<!-- argo-ci-rerun:<id> -->`) saying the re-run waits for the pull host.

Why (#1331, 4 Dec 2026): a repo whose ruleset took `argo-ci/all` only from
the pull host's App. In the pull host's backup window its VM agent claimed
at most one VM slot, and the pull host only claims a head with a VM Check
when a VM slot is free, so the grace ran out and the cluster claimed the
repo's heads, and took one over as stalled. The cluster's VM Lane then ran
them single file behind Urgent runs, and the result could not count anyway.
An Overlay's own README says which repos it names and why.

To verify it live: push a fresh head to a pull-only repo's PR while the
pull host has no free slot for longer than the grace. The cluster posts
nothing on it (github-poller's log says it is left for the pull host), and
its `argo-ci/all` is claimed and finished by the pull host's login.

## What ci-report does

After a takeover the pull host stops posting on the commit (its fencing),
but a post already in flight can land after the cluster's. So before the
final `argo-ci/all`, `ci-report` re-posts this run's own result for any
Check whose newest Status is the pull host's and newer than the takeover
(`route_putback` in `scripts.yaml`).

A pull host that froze mid-post can land it even after that final. So
`github-poller` keeps reading a taken-over head for 2 hours after the
takeover (it stays out of the final cache, and its finished run carries
`argo-ci/takeover: "1"` so it is read while kept), and re-posts the
cluster's own newest Status of any context, `argo-ci/all` included and
last, whose newest Status is the pull host's and newer than the takeover
(docs/argo-ci-invariants, finding F3).

## Who tells the pull request

Whoever posts the commit's final `argo-ci/all` decides it. `ci-report`
comments `argo-ci-finished` on the pull request when the cluster's own run
ends, a takeover's and its re-runs included. A run of only the Checks handed
to the cluster comments nothing: the pull host still sums that commit up. A
commit the pull host finishes gets the same kind of comment from the healer,
as the CI App, since the pull host's own App can't comment on a pull request:
with the failed Checks, their logs and whether the default branch passes them
([self-heal.md](self-heal.md#finished-runs)). For the log, the pull host puts
a failed Check's redacted log in a comment on an ordinary issue of the same
repo and links it as the Check's Status `target_url`; the CI App needs Issues:
read to see it on a private repo.

## Not built yet

- Report-only Checks (rings not yet enforced) that the pull host's
  Watched Repos file leaves out: on a commit the pull host owns, nobody runs
  them. The cluster runs a subset only when the pull host hands Checks over. They gate
  nothing, so the merge gate is unchanged, but their reports are missing.

## Turning it on

1. The pull host's route is set up and claiming (its own docs).
2. Set `direct-route-login` in the Overlay's `argo-ci-overlay` to its login,
   for example `some-app[bot]`.
3. Watch a new PR: its `argo-ci/all` starts with the pull host's name, and
   the cluster posts nothing on it.

Turning it off is the reverse: clear the value and the cluster runs every
commit again on its next poll.
