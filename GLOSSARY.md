# Argo CI

Argo CI runs pull-request and default-branch checks for GitHub repos inside a
Kubernetes cluster, in place of GitHub Actions. This glossary is the language
for the engine and for each cluster's install of it (ADR 0010).

## Parts

**Engine**:
The reusable part of Argo CI that every Install shares and no Install edits.
It names no repo, organisation or cluster.
_Avoid_: Template, core, framework

**Install**:
One running copy of the Engine in one cluster, serving every organisation
where the CI App is installed.
_Avoid_: Deployment, instance, tenant

**Overlay**:
An Install's own settings, layered on the Engine and pinned to one Engine
release.
_Avoid_: Fork, values file, patch

**Config Repo**:
The git repo that holds an Install's Overlay and its Checks.
_Avoid_: Project repo, infra repo

**CI App**:
The GitHub App an Install acts as, installed on selected repos in each
organisation it serves.
_Avoid_: Bot, token, integration

**Product**:
Everything an Install runs that no Install edits: the Engine, the Run Record
service, the Pane, the Check file format and Rings, the CI App's permissions
manifest and the Agent (ADR 0017). The Overlay is not part of it.
_Avoid_: Platform, suite, core

**Run Record**:
The service and database that keep one row per Check per pull request:
passed, failed, skipped with its reason, or queued with why, where and for how
long. The Pane reads it; nothing else is kept as the record.
_Avoid_: History, audit log, metrics

**Entry**:
The Run Record's row for one Check on one pull request head commit. It holds
the Check's current Check State, its reason, its Ring, Lane and host, its
words (name, what it looks for, its plain paragraph and its Band), and when
CI first saw the commit, when the Check started and when it finished. A new
head commit gets new Entries.
_Avoid_: Record (that is the whole service), job row, result

**Attempt**:
The Run Record's row for one try of a Check, holding its Outcome and times. A
rerun adds an Attempt and changes the Entry's State; no Attempt is replaced.
_Avoid_: Retry, run

**Seen**:
The time CI first saw a pull request's head commit, which is when the Queued
clock starts. The push time is not recorded, so the Pane says "seen", never
"pushed".
_Avoid_: Pushed, created

**Pane**:
The pages a person opens to see Runs and Checks, drawn from the Run Record.
_Avoid_: Dashboard, portal, console

**Trust Domain**:
The people who can sign in to one Install's Pane. They see every Watched
Repo's Runs; repos that must stay private from each other need separate
Installs.
_Avoid_: Tenant, workspace

**Ring**:
A named level of Checks, from the narrowest to the widest, that a repo is put
in. The Product defines the Ring names; which repo is in which Ring is the
Install's data, kept in its Config Repo.
_Avoid_: Tier, profile, level

**Band**:
The Pane's word for a Check's Ring, said the way a reader of a pull request
asks it: "every repo" (an `_org` Check), "repos like this one" (a `_type-` or
`_shared` Check) or "this repo only" (an `<owner>.<repo>` Check). The Engine
works it out from the Check's key; nobody types it. Every row on the Pull
Request Page and every column on the Repo Page carries one.
_Avoid_: Ring (on a page), scope, level

**Plain Title**:
The one-line, plain-English name of a pull request: the first line of its
body after any attribution comment and requester line. The Pull Request Page
and the check run show it first; the Git title stays in small print. With no
body, the Git title stands in full.
_Avoid_: Summary, headline

**Blurb**:
The first paragraph of a pull request's body after its Plain Title, shown under
it on the Pull Request Page. Optional; nothing is shown without one.
_Avoid_: Description, abstract

**Answer Line**:
The first thing on the Pull Request Page: a round badge with a word, one
sentence from the Merge Gate ("Can merge", or "Not yet" and what is counting),
and chips counting the Checks that need the reader (Failed, Queued or Running,
Report Only). A press on a chip jumps to those rows.
_Avoid_: Status bar, verdict

**Pull Request Page**:
The Pane's page for one pull request head: the Plain Title and Blurb, the
Answer Line, then every Entry in words, grouped by what happened (Failed,
Waiting, Passed, Not needed), each row opening in three layers (what it looks
for; the plain paragraph and why this repo gets it; the tool, script and log)
and carrying its Band. Everything on it comes from the Run Record.
_Avoid_: Look A (outside design notes), dashboard, report

**Repo Page**:
The Pane's page for one Watched Repo: one row per open pull request, one
column per Band, a dot and a word per cell (the worst Check State in that
Band), and a press that opens the Pull Request Page. The Repos and Rings table
is a tab beside it.
_Avoid_: Look C (outside design notes), board (in the Product's words)

## Checks

**Watched Repo**:
A repo the CI App can see and the Config Repo has Checks for.
_Avoid_: Registered repo, enabled repo

**Check**:
One named test run against a Watched Repo's commit, read from the Config
Repo's default branch, never from the pull request being tested.
_Avoid_: Job, step, workflow

**Quarantine**:
The Engine's list of Checks, each with the image it ran, that failed to
start (a pod that cannot start is not retried). A Check on the list fails at
once for 30 minutes, then is tried again, as it is on a new Engine release.
_Avoid_: Blocklist, ban

**Flaky list**:
The Engine's list of Checks that fail and then pass on the same commit,
again and again. A Check on it still runs and posts its result, but its
failure does not fail the commit, and it leaves after clean commits or at a
deadline. Different from Quarantine, which is for Checks that cannot start.
_Avoid_: Flake ban, mute list

**Lane**:
How a Check is run: the Plain Lane, the Sandbox Lane or the VM Lane.
_Avoid_: Runner, executor, queue

**Plain Lane**:
The Lane for Checks that only read the files and never run the pull
request's code.
_Avoid_: Fast lane, container lane

**Sandbox Lane**:
The optional Lane for Checks that run the pull request's code, each kept
apart from the node's own kernel.
_Avoid_: gVisor lane, light lane

**VM Lane**:
The optional Lane for Checks that need a whole machine of their own, each in
a throwaway VM.
_Avoid_: Kata lane, privileged lane

**Service**:
A throwaway server a Check needs beside it, such as a database or a secrets
store, that lives and dies with that one Check.
_Avoid_: Sidecar, dependency, fixture

**Run**:
One commit's turn through the Plain Lane: clone, pick the Checks, run the
plain ones. It holds a run slot only for that.
_Avoid_: Build, job, pipeline

**VM Run**:
The second run a commit gets when it has VM Lane Checks: it runs those
Checks one after another, taking a VM for each, and sets the Summary Status
for both runs.
_Avoid_: Child workflow, sub-run, VM job

**Tested Commit**:
The commit a Check actually runs on: a pull request merged into its base, or
the default branch's commit.
_Avoid_: Head, PR commit

**Status**:
A Check's result as GitHub shows it on the commit.
_Avoid_: Check run, badge

**Summary Status**:
The one Status that passes only when every Check needed for the commit
passed.
_Avoid_: Required check, all-green

## Watching

**Backlog**:
The Runs and VM Runs that exist but are still waiting for a slot or a VM.
_Avoid_: Queue, pending list

**Canary**:
A small Run of Argo CI's own, made every hour against the Overlay's canary
repo and branch, that tries the path a real Run takes (a pod, a volume, the
GitHub App, a clone, a Check, a Status) so a broken CI shows even when no
pull request is open. It posts one Status, `argo-ci/canary`, on the branch's
head, never `argo-ci/all`, and holds no Run slot or VM Slot. `argo-ci/canary`
is a reserved name: no Check may use it.
_Avoid_: Smoke test, heartbeat

**VM Slot**:
The right to run one VM Lane Check at a time. An Install has as many as
its Overlay allows, and never more than it has VM nodes with room for a VM.
_Avoid_: VM lock, VM semaphore

**Ghost Lock**:
A slot the workflow controller counts as held while no Run holds it (the
controller's own metrics show more held than the Runs record). Runs wait on
it for good; the janitor restarts the controller to clear it.
_Avoid_: Stuck semaphore

**Superseded**:
The Status text of a commit that was merged between two polls, so it never
had a Run: it points at the newest commit's Run and ends the Status, as
Stopped does for an attempt. The Performance Review also counts as
Superseded a commit whose Run was Stopped for a newer push (not one Stopped
because its PR closed): it is counted, and left out of Time to Feedback. Only
Runs that started are counted; a queued Run the poller deletes for a newer
push never reaches `finish`.
_Avoid_: Skipped

**Queued Again**:
The Status text of a commit whose Run was lost (deleted, or lost in a
controller restart) while its Status was still pending. It counts as Queued:
the commit starts afresh without another post.
_Avoid_: Retried

**Priority Tier**:
Where a Run or VM Run stands in the Backlog: Urgent, CI Main or Normal.
Within a Tier the one made first goes first.
_Avoid_: Fast lane, priority number, bump

**Urgent**:
The top Priority Tier: work on CI itself, and any pull request carrying
the priority label, in whichever Watched Repo. An Urgent Run that is
waiting may stop a Normal one to take its place.
_Avoid_: Fast lane, express

**CI Main**:
The Priority Tier for the default branch of CI's own repos: ahead of
Normal, behind Urgent, and never stopped to make room.
_Avoid_: Main priority

**Normal**:
The Priority Tier for every other Run and VM Run.
_Avoid_: Default priority, low priority

**Headroom**:
How much CPU and memory a node can still promise to new pods: what is left
after every pod's requests, not after what pods really use.
_Avoid_: Spare capacity, free CPU

**Wait**:
How long the oldest member of the Backlog in one Lane has been waiting.
_Avoid_: Queue time, latency, lag

**Outcome**:
How one attempt of a Check ended: passed, failed, broke (CI itself broke,
not the Check), or stopped (ended on purpose before it finished). Unlike a Status, every attempt keeps its own, so a rerun adds
one rather than replacing it.
_Avoid_: Result metric, build status

**Stopped**:
The Outcome of an attempt ended on purpose before it finished, because a
newer commit replaced it or a hung Run was cleared. Neither the Check nor CI
is at fault.
_Avoid_: Cancelled, aborted, broke

**Flip**:
A Check's latest default-branch Outcome changing between passed and not
passed. A Check that flips often is flaky.
_Avoid_: Flap, toggle

**Red Streak**:
The time since a Check's latest default-branch Outcome stopped being passed,
for as long as it stays that way.
_Avoid_: Outage, red time, broken period

**Time to Recover**:
How long a Red Streak lasted, from the first Outcome that was not passed to
the next one that passed.
_Avoid_: MTTR, fix time, downtime

## Check states

**Check State**:
The one state a Check shows on a pull request, taken from its latest attempt:
Queued, Running, Passed, Failed, Broke, Stopped, Skipped or Not Offered. Only
Skipped carries a Skip Reason and only Queued carries a Queued Reason. The
Outcome of each attempt is kept apart, so a rerun changes the State and adds an
Outcome.
_Avoid_: Status (that is GitHub's word for what it shows), result, verdict

**Queued**:
The Check exists but has not started. It always says why (its Queued Reason),
where (the Lane, or the host) and for how long.
_Avoid_: Pending, waiting, stuck

**Queued Reason**:
Why a Queued Check has not started, one of: poller not yet picked it up, no
free run slot, no free VM Slot, or its host's Agent has not claimed it.
_Avoid_: Wait cause, blocker

**Skipped**:
The Check was left out on purpose and nothing is wrong. Every Skipped Check
names one Skip Reason, kept in the Run Record, so "why didn't it run" never
needs a pod log.
_Avoid_: Ignored, not run, passed

**Skip Reason**:
Why a Check was Skipped, one of: no changed file under its paths; the Check's
Lane is off and the Check is report-only; the repo has no Check of that Type;
on a pull request, a Ring Check marked `pr-skip-when: <name>` in a repo that
has its own Check of that name (the org Secret scan where the repo has its own
gitleaks), since the Nightly Scan still reads the whole history.
(A path filter is never applied on the default branch, which runs every
Check.) Failing on a Lane that is off is not a skip: a repo's own Check, or
any Check under enforced Rings, is Failed with "lane not available", so the
Merge Gate cannot pass without it. "Same tree already tested" is not a Skip
Reason: nothing decides it today.
_Avoid_: Filtered, excluded

**Not Offered**:
CI never made a Check for this pull request, so there is nothing to run:
a fork PR, a PR past the poller's first 100 open PRs, or a repo that is not
watched. It names its reason and, unlike Skipped, means something was
expected.
_Avoid_: Missing, ignored

**Report Only**:
A flag on a Failed Check from a Ring that is not enforced. The State is
still Failed, the real result; GitHub shows success and the Merge Gate does
not wait on it.
_Avoid_: Soft fail, warning, advisory

**Merge Gate**:
The Summary Status. It counts every Check that is Queued, Running, Failed
(not Report Only, not on the Flaky list), Broke or Not Offered; it ignores
Skipped, Passed, Report Only and Stopped by a newer commit. Passed means
nothing is left counting.
_Avoid_: Required check, all-green

## Performance

**Time to Notice**:
How long from a commit being pushed until the Install first records it, by
whichever path saw it first (the cluster's poller or an Agent reading GitHub
directly). The push time is GitHub's push event, or the commit's own time when
GitHub reports none. A first record of a push more than a day old is not
counted, here or in Time to Feedback from the push: it is an old head seen for
the first time (a newly watched repo, a head with no earlier record), not a
slow notice (#894).
_Avoid_: Poll gap, poll delay, pickup time

**Time to Start**:
How long one Run or Check waited between being made and starting. Wait is the
oldest member of the Backlog; Time to Start belongs to a single attempt.
It is measured from the commit's first Run being made, so the first Run's slot
wait, clone and hand-off count, to the pod starting on the plain, Sandbox and
vm Lanes, and to the Agent's claim on a pull Lane such as pull-host-1; the Lane label
tells the cluster's numbers from pull-host-1's.
_Avoid_: Queue time, latency

**Time to Feedback**:
How long from a commit being pushed until its Summary Status is set: Time to
Notice, then Time to Start plus run time for every Run and VM Run the commit
needs.
_Avoid_: Build time, cycle time

**Target**:
A number an Install agrees its CI should meet, such as a Time to Feedback
percentile, set from weeks of its own measurements and reviewed each quarter.
_Avoid_: SLA, goal, threshold

**Judged Repo**:
A Watched Repo with at least as many counted pushes in the last 7 days as its
Install's Overlay asks (20 by default), held to the speed Targets on its own.
_Avoid_: Busy repo, big repo

**Quiet Repos**:
The Watched Repos with fewer counted pushes than a Judged Repo needs, held to
the speed Targets together, as one group, so a repo with a few pushes a week
does not turn red and green on noise.
_Avoid_: Small repos, other repos

**Double Run**:
A Check running more than once for the same commit when nobody asked for it.
A `/argo-ci rerun` and the one retry after CI itself broke are asked for, so
are not Double Runs; a commit the cluster takes over from the Direct Route and
runs again is.
_Avoid_: Re-run, duplicate

**Strategy**:
A known kind of Tweak, paired with the measurement that shows it worked, such
as asking for more CPU, splitting a Check or caching an image.
_Avoid_: Fix, optimisation, hack

**Tweak**:
A change made to the Install or the Engine because a Performance Review found
something, and checked by the next one.
_Avoid_: Fix, patch, optimisation

**Speed Baseline**:
The frozen Time to Feedback numbers (and the measures that explain them) of an
Install before a set of Tweaks, kept in Git with the raw data and the script
that made them, so they can be re-run and survive Prometheus losing its data.
Each Tweak is judged against it (ADR 0023). Not the host-load **Baseline**
below, which is a remote host's load before any Run lands on it.
_Avoid_: Before numbers, benchmark, snapshot

**After Reading**:
The same measures, by the same method as the Speed Baseline, read 3 days (first
look) and 7 days after the last Tweak of the set went live, and compared with
it.
_Avoid_: Result, after numbers, follow-up

**Performance Review**:
The weekly look-back that compares the Install's measurements with last week
and with its Targets, names where the time went, and proposes Tweaks from the
Strategies. It proposes; people change things.
_Avoid_: Report, audit, bot


**Idle Poll**:
A github-poller poll that finds nothing new: every repo's reads came back
unchanged, no run changed since the last Full Pass, nothing is carried over,
and the last Full Pass is under 10 minutes old. It ends after the prefetch and
reads, posts and writes nothing more (`ci_poller_polls_total{path="idle"}`).
_Avoid_: Empty poll, skipped poll, quiet poll

**Full Pass**:
A github-poller poll that looks at every repo: the loop, Not Offered,
cleanup and the cache write-back. Any change makes one, and so does a
pull-host final due a read again; it reads every pull-host final again.
_Avoid_: Busy poll, slow poll

## Pull-agent hosts

**Agent**:
The small program on a remote host that claims Runs from a Lane's Backlog,
runs them on that host and reports their Outcome. The host reaches out to the
Install; the Install never connects in.
_Avoid_: Runner, worker, daemon

**Intake**:
The dedicated, authenticated endpoint in an Install where remote hosts push
their metrics and logs. Its token can push and cannot read.
_Avoid_: Gateway, collector, remote-write endpoint

**Shipper**:
The program on a remote host that pushes that host's metrics and logs to the
Intake. Nothing scrapes the host.
_Avoid_: Exporter, forwarder, scraper

**Pressure**:
How much work on a host is waiting for CPU, memory or IO, as the kernel
reports it, for the whole host and for the Agent's own share of it. It says
how starved a host is, which a busy percentage does not.
_Avoid_: Load, saturation, utilisation

**Baseline**:
What a remote host's load looks like over a week of read-only measurement
before any Run lands on it. Alert thresholds are set from it.
_Avoid_: Benchmark, normal, average

**Routed Check**:
A sandbox Check whose header says `# argo-ci run-on: <lane>`, where the Install
lists that lane: a host's Agent runs it instead of the cluster. The Install
sends it as a Job and brings the Outcome back. If no Agent takes it, or the
host can't run it, it runs in the Sandbox Lane as if the header were not there.
Opt-in per Check, because a host holds no cluster Secret.
_Avoid_: Offloaded Check, remote Check

**Direct Route**:
A pull host polling GitHub itself and running a commit's Checks without the
cluster, which then becomes the fallback. Off unless the Overlay names the
pull host's login (`direct-route-login`). Who runs a commit is settled by
**Claims** on `argo-ci/all`: `<name>: claimed <time>`, or a **Takeover**,
`<name>: took over from <name> <time>`. The lowest-id Claim since the last
Takeover owns the commit; the cluster waits 2 minutes (by default) from first
Seeing a new head before it claims, and takes over a Claim not refreshed for
15 minutes, or held 30 minutes with no Check result for 15, or only refreshed
with no other post for 90 minutes. A refresh that says `running <n>` counts as
progress for the last two, and a Takeover keeps the Checks the pull host
already passed
([direct-route.md](engine/docs/direct-route.md)).
_Avoid_: Bypass, shortcut, webhook route

**Fallback**:
A Routed Check that no Agent took, or whose host couldn't run it, so it ran in
the Sandbox Lane (or, for a vm Check, the cluster's VM) instead. A Fallback is not an Outcome: the attempt's Outcome
comes from where it finally ran, and Fallbacks are counted on their own, by
reason (ADR 0022).
_Avoid_: Broke, retry, failover

**PBS Guard**:
The Agent's rule that pauses claiming new Runs while the host's backup task
is running or Pressure is over the Overlay's limit, and resumes when both
clear. Each pause and resume is recorded as an event.
_Avoid_: Throttle, circuit breaker, lock

## Repos and rings

**Repo Row**:
One line of the Repos and Rings table for one Watched Repo: its Type and
where the Type came from, then one Ring Cell for each Ring. Every Watched
Repo has a row, and none is hidden for having nothing to show.
_Avoid_: Estate line, repo card

**Ring Cell**:
The table's cell for one Repo and one Ring, saying three counts: Checks that
apply (after a repo's Check replaces or adds to a type's), Checks that ran on
its last pull request (any State but Queued and Skipped), and how many of
those were Report Only. A Ring with no Checks says "none", which is neutral,
not a fault.
_Avoid_: Coverage, score

**Type**:
A repo's kind (go, python, node, docker, kubernetes), guessed from its
tracked files on the default branch, or set by the repo's `ci-type` property,
which replaces the guess. The row says "detected" or "ci-type". A repo can
hold several detected Types, and none is allowed: its type Ring Cell then
says "no type, none apply".
_Avoid_: Language, stack, kind

**Unwatched Repo**:
A repo that the Install's organisations hold but that is not a Watched Repo:
the CI App cannot see it, it is archived, or it is a throwaway. The table
lists them apart, below the Watched Repos and collapsed, grey, with the
reason and no Ring Cells. They never fail anything or count in the totals.
_Avoid_: Disabled repo, ignored repo
