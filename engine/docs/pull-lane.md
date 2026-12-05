# Pull Lane

A host that sits behind a firewall, or that has a real job to do besides CI
(a backup server, say), can run Jobs for the Install without the cluster ever
connecting to it. A Pull Agent on the host asks Argo for work and runs it.
Everything is outbound HTTPS from the host to Argo's API. This part of the
Engine is the cluster's side: the shape of a Job and the one token the Agent
holds. The Agent is a separate program (the generic pull agent).

An Overlay turns it on by listing `components/pull-lane`. It adds nothing
that runs: a Job is a Workflow with no pod, so it holds no run slot and no VM.

## A Job

Whatever submits a Job creates a Workflow from the template `pull-job`, with:

| What | Value |
|---|---|
| label `ci-pull-agent/lane` | the lane, which decides which hosts may claim it |
| annotation `ci-pull-agent/job` | JSON `{"image": ..., "command": [...], "env": {...}}` |
| `workflowTemplateRef.name` | `pull-job` |

`pull-job` has two suspend steps:

1. `claim`: the Agent lists Running Workflows with its lane label that wait
   at `claim`, and completes the first one with output parameter `agent` (its
   id). Argo serialises updates to the Workflow, so when two Agents race only
   one `set` succeeds; the other gets a 4xx and tries the next Job.
2. `report`: when the Job is done the Agent completes it with output
   parameter `result`, base64url JSON `{"exit_code": n, "error": "...",
   "log": "..."}`, the log being a bounded tail with secrets masked.

A Job nobody claims ends at the template's deadline (2 hours), and a finished
one is deleted an hour after it ends.

## The token

`pull-agent` is a ServiceAccount whose Role, in the Install's namespace only,
allows `get`, `list`, `update` and `patch` on Workflows: enough to find Jobs
and complete their steps. It can't create or delete a Workflow, read a
Secret, or see another namespace. RBAC can't limit which Workflow an update
touches, so an admission policy (`admission.yaml`, `pull-agent-only-completes-jobs`)
does: for this login only, an update must be to a `pull-job` Workflow with a
lane label, with spec, labels, annotations and owners unchanged and only the
`claim` and `report` nodes of the status changed. A repo-ci run is refused.
The Secret
`pull-agent.service-account-token` holds its token (Kubernetes fills it in,
never git). Reading it and putting it where the Agent reads it is a live step
for whoever runs the cluster; the Argo server must accept bearer tokens
(`client` auth mode) and be reachable from the host.

Rotate it by deleting the Secret: Kubernetes makes a new token, and the host's
copy must be replaced.

## Proving it live

Create a Job by hand and complete both steps with the same `set` calls the
Agent makes (`PUT /api/v1/workflows/<ns>/<name>/set`, body `namespace`,
`name`, `nodeFieldSelector: displayName=claim`, `phase: Succeeded`,
`outputParameters: {"agent": "proof"}`), using the token:

- the Workflow shows up in `GET /api/v1/workflows/<ns>` with the label
  selector `ci-pull-agent/lane=<lane>,workflows.argoproj.io/phase=Running`;
- a second `set` on `claim` is refused (or has no effect);
- `set` on `report` with `outputParameters: {"result": "<base64url>"}` ends
  the Workflow `Succeeded`;
- the token is refused for `create` and `delete` on workflows, for another
  namespace and for secrets, and for an update to a repo-ci Workflow.

The render test (`tests/argo_ci_render`, rule `pull-lane`) checks the shape
and the Role on every render, and fails a Role that grows.

An Overlay can also carry this as a Workflow that checks itself: a template
makes a Job, runs these calls with the token and the refusals above, and ends
`Succeeded` only if every check passed.

## Checks on a host

A sandbox Check can go to a host's Agent instead of the cluster. It opts in
with a header, and the Install must list the lane:

```
# argo-ci lane: sandbox
# argo-ci run-on: pull-host-1
```

- The header is allowed only on a sandbox Check. Its Services go to the host
  with it and run in one pod with the Check, reached on 127.0.0.1, as in the
  Sandbox Lane. The host holds no cluster Secret and no Docker, so a Check
  that needs either does not opt in. `# argo-ci history: full` makes the
  host fetch every commit, not only the tested one, for a Check that scans
  history. ci-limits `run-on-lanes` lists the lanes this Install routes
  (empty: every `run-on` header is ignored and the Check runs in the Sandbox
  Lane). Taking a lane out of the list stops routing at once.
- The Sandbox Lane's `pull-lane-router` template (`router.yaml`) does the
  routing, as ServiceAccount `ci-router`, whose Role (`router-rbac.yaml`)
  makes and deletes Workflows and whose guard (`router-admission.yaml`) lets
  it make only a plain pull-job Job. It holds no place in the Sandbox Lane
  while it waits. Once an Agent claims the Job, the router adds the label
  `ci-pull-agent/claimed=true` (the only change its guard allows on a Job),
  and the Agents poll with `!ci-pull-agent/claimed` in their selector, so the
  Argo server reads and sends only the Jobs still waiting rather than every
  running one with its job annotation. A missed label only makes the poll
  bigger: an Agent skips a Job past its claim anyway.
- **Source.** The Job's command downloads the commit with one-time codeload
  links, the same as a sandbox pod when it has no Secret. Each link lasts
  about five minutes and carries no reusable credential, and the router
  revokes the token that made it. So the router waits at most 3 minutes for
  a claim, and the Job's command downloads first of all. The Job holds the
  Check's file as it is on main and `tools.sh`; paths `/ci` and
  `/ci-checks` in them are moved under the Agent's `/scratch`. No token is in
  the annotation, which everyone who can open the Argo UI can read.
- **Who can see the link.** The Job is a Workflow, and the Argo UI's viewer
  role reads every Workflow's metadata, so anyone signed in can read the link
  for as long as it lives (about 5 minutes) and download that commit. The
  container on the host holds nothing else, so no other channel exists yet.
  So opt in only a Check of a repo whose source every viewer may read: not a
  repo that holds secret material, even encrypted. Delivering the source
  without the link (a read credential of the host's own) is the way to lift
  this; until then the Overlay keeps such a repo's Checks in the cluster.
- **Host fetch.** For a repo listed in ci-limits `pull-host-fetch-repos`
  (space separated) the router mints no link. The Job's annotation carries
  `"source": {"repo": ..., "ref": <the tested commit>}` and the Agent clones it
  into `/scratch/src` on the host, before the container starts, with a
  read-only deploy key made on the host (the Agent's `source_fetch`). The key is
  never in the container, which runs the repo's own code, and no link exists to
  read. The Job's command moves `/scratch/src` to `/scratch/ci/src`. A failed
  clone is an Agent error, so the Check falls back to the Sandbox Lane. A repo
  not in the list keeps the one-time link, and a "fetch" repo of a Check
  always does.
- **Sealed token.** For a repo matching ci-limits `pull-host-fetch-sealed-repos`
  (`"*"` is every repo) when `pull-host-fetch-sealed-pubkey` is set, the router
  makes a one-hour, contents-read token for that one repo, encrypts it (RSA-OAEP,
  SHA-256) to the host's public key and puts only the base64 ciphertext in the
  Job's `source.token_sealed`. The Argo UI shows the ciphertext, which only the
  host's private key opens; the Agent opens it, gives it to git through its
  environment and fetches over https, so a new repo needs no key or setup. The
  router revokes the token when its step ends (the Agent fetches after it
  claims, so the claim is not the moment to revoke). The host keeps its private key (`sealed_key_file`) and
  never holds the CI App's key.
- **Result.** The Agent's report (exit code and a log tail) becomes the
  Check's Status, through the same `check-result.sh` and `report` as a
  sandbox Check, with the text "pull host claim 8s, check 9m40s".
- **Fallback.** No claim in 3 minutes, an Agent error, exit 125 (Podman could
  not run the image), exit 97 (the host could not download), or no result in
  the Check's time plus 10 minutes: the Job is deleted and the Check runs in
  the Sandbox Lane. A host problem never fails a pull request's Check, with
  one exception: a Trusted Check on the history route (README, "Trusted
  Checks") needs the host's git history, which the Sandbox
  Lane's download lacks, so on a Fallback `ci_trusted` refuses and the Check
  fails closed rather than run the PR's copy of its test. Such a Check, and
  any other that can't give a true answer in the Sandbox Lane, says so with
  `# argo-ci fallback: none` (#1124). It never falls back: like a vm check
  it is offered to the host again after a pause that doubles (30 s, 60 s),
  up to ci-limits `vm-reoffer-cap` offers, and if no offer is taken it
  reports "Did not run" (no exit code), which `/argo-ci rerun` and the one
  CI retry pick up. So a host that is down for a while turns that Check
  "Did not run" a few minutes later, not red 40 minutes later for a reason
  the PR did not cause. A host that is busy rather than down keeps it
  (#1271): when the last offer goes unclaimed, the router lists the lane's
  claimed Jobs (names only). If an Agent holds any, the host is alive and
  full, so the Check is offered again, 30 s apart, past the cap, until
  `vm-busy-wait-seconds` (argo-ci-overlay, default 3600) from its first
  offer. When that runs out the Status says "Did not run: pull-host-1 stayed busy
  for the whole wait"; when the lane holds no claimed Job it says "Did not
  run: no Agent on pull-host-1 is working (gone?)". A claimed Job stays only while
  its router waits for the result, so a dead Agent looks busy for at most
  its last Check's time plus 10 minutes. Vm checks get the same wait. Only a fallback another offer may not hit is offered
  again (no claim, the image, the API server). One it would only repeat
  (no-result, a run that hung past its timeout; bad-timeout, bad-services,
  no-tools) reports "Did not run" at once rather than hold the route slot
  for up to `vm-reoffer-cap` times its timeout. Any
  other exit code is the Check's own, and so is a VM job's 125: a result with
  `boot_seconds` means the VM booted and the guest's script exited 125 (a VM
  that never boots comes back as an Agent error).
- **Metrics.** `ci_outcomes_total` with lane `pull-host-1`; a Check that fell back
  counts `broke` there, then its Sandbox Lane outcome.

### Fallback reasons

A Fallback (GLOSSARY.md, ADR 0022) is an offer the host didn't run, so the
Check ran in the Sandbox Lane or the cluster's VM instead. It is not an
Outcome: the attempt's Outcome comes from where it finally ran. Each one is
counted once, by one of four fixed reasons, in `ci_fallbacks_total` (served
as `argo_workflows_ci_fallbacks_total`, labels repo, check, lane, reason,
install; `tests/argo_ci_render/metrics/speed-s1.txt`). The router's own codes,
above, map to them:

| Reason | Router codes | What happened |
|---|---|---|
| `no-claim` | `no-claim` | No Agent on the lane claimed the Job in 3 minutes |
| `download` | `download` (exit 97) | The host could not download the source |
| `image-start` | `podman` (exit 125 with no VM booted); a VM image that would not boot | The host could not start the Check's image or VM |
| `router` | every other code (`no-tools`, `bad-timeout`, `no-link`, `no-seal-token`, `seal-failed`, `bad-services`, `refused`, `no-result`, `bad-result`, `no-exit-code`, `agent-error`, `router-died`) | The router or the Agent stopped the offer for another reason |

`ci_pull_routes_total` keeps the exact router code, plus `router-failed` (the
route pod failed) and `stopped` (a newer push stopped its Run; not a fault of
the lane, so the board's lane row leaves it out); the reason is for the
board (Performance, "Fallbacks by reason") and the Performance Review. A new
router code maps to `router` unless this table says otherwise.

Live proof: the Overlay's `pull-lane-proof` Workflows make a Job by hand; the
first Check marked `run-on` shows it end to end (its Status says "pull host claim").

## VM checks on a host

An Install can send every vm check to a host first. Set ci-limits `vm-run-on`
to the lane of a host Agent that runs the `qemu` runtime, and
`vm-run-on-image` to the golden VM image file it boots. repo-ci then marks
each vm check with that lane and image, and repo-ci-vm sends it through the
same router as a routed sandbox check (`routed-vm-check`). The host runs its
vm checks side by side, as many as it has room for. A check the host did not
run (no claim in 3 minutes, the image would not boot, the download failed)
takes the cluster's VM as before (ci-limits `vm`), so a host problem never
fails a PR's Check. Empty `vm-run-on`: vm checks use the cluster's VM only.
