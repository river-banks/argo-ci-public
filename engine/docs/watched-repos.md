# Watched Repos

A Watched Repo is a repo the CI App can see and the Config Repo has Checks
for. Watched Repos are found, not listed: nothing in the Engine names a
repo.

Every minute `github-poller` (and every 3 minutes `ci-rerun`) calls
`watched_repos` (`github.sh` in `scripts.yaml`), which:

1. lists every repo the CI App's installations can see
   (`/app/installations`, then `/installation/repositories` for each), or,
   with the stopgap token, every repo its user can reach (`/user/repos`);
2. leaves out archived repos, where nothing can post a Status;
3. keeps each repo with at least one Check in `ci-checks`, a key
   `<owner>.<repo>.<check>.sh`. A repo's name may hold dots, but an
   owner's and a Check's can't (`repo-ci` skips a Check whose name has
   one), so `owner.foo.bar.lint.sh` is `owner/foo.bar`'s Check `lint`,
   never `owner/foo`'s.

The poller then asks GitHub for the head commit of each open PR and of the
default branch of every Watched Repo, and starts a run for each commit that
has none. Only branches inside the repo are checked; PRs from forks are
not.

No repo drops out of the watched set quietly:

- A repo that has Checks but that CI can't see (access lost, a typo in a
  key, a token that doesn't list it) gets no run and no Status. The poll's
  log names it, `not watched: <owner>/<repo> has Checks but CI can't see
  it`. The repos CI can see are still polled, then the poll's `unwatched`
  step fails it, so `ArgoCICronFailing` fires. `ci-rerun` does the same
  once its loop is done. This is the guard for running on the stopgap
  token: if its `/user/repos` misses a Watched Repo, the cron goes red.
- If GitHub can't list the repos (a bad App key, a revoked token), or lists
  none at all (every installation lost its token), the poll fails at once.
- An installation it can't get a token for, or whose list can't be read,
  keeps the repos it last listed for up to 90 minutes (github-poller keeps
  them in `ci-poller-cache`), and the others go on. With none known, or
  after that, it is skipped with a line in the log, and its repos with
  Checks then fail the poll as above. One with no calls left (below) never
  does.
- An archived repo with Checks is logged (`not watched: ... is archived`)
  and doesn't fail the poll: archiving is a choice. Remove its Checks.

Names match whatever their case, as GitHub's do.

## An installation with no calls left

GitHub gives each installation of the CI App one number of calls an hour,
which `github-poller`, `ci-rerun`, `ci-pr-status` and `ci-verbs` share. When
an answer says 0 are left (`x-ratelimit-remaining`), nothing works in that
installation until the reset it names, up to an hour on. Then:

- **It is not waited for**, unless the reset is under 10 seconds off. The
  call fails at once, and so does every later one to it in that pass,
  unasked. The log says it once: `skip <owner>'s repos: its GitHub
  installation has no calls left until <time>`.
- **Other installations go on as normal**, and their repos are looked at
  first. An App has one installation per account, so it is known by its
  owner.
- **Its repos are not lost.** They are not logged as `not watched`, the poll
  does not fail, and what `ci-poller-cache` holds of them stays, so the poll
  after the reset reads only what changed. New commits, comments and labels
  there wait for that poll; none is dropped.
- **Runs already going finish**, but their Statuses are posts to the same
  installation: a post that fails waits out at most two minutes, as before.

`ArgoCIGitHubCallsLow` fires for an installation under 10%.
`argo_ci_github_calls_left_ratio{loop, installation}` has the lowest share
each loop saw in its latest pass. To get calls back, wait for the reset; to
use fewer, slow `poller-schedule`, `rerun-schedule` or `verbs-schedule`, or
install the App on fewer repos.

A loop reads only what can have changed. The repo list gives each repo's
default branch, last push and number of open issues and PRs, 100 repos a
call. `github-poller` reads a repo's PR list when one of those moved, on every
poll for 5 minutes after, and whenever it is 5 minutes old. So a push or a
new PR is noticed on the next poll, and so is a `ci-priority` label that
follows one within 5 minutes; a label or a comment on a PR that is otherwise
quiet, within 5 minutes and a poll. It reads the default branch's head and
history after a push to the repo, for the same 5 minutes, and not again until
the next. A poll that finds something new in one repo reads nothing more of
the others, but for the commits a pull host finished
([direct-route.md](direct-route.md)): each is read again every 5 minutes. A comment moves nothing in the repo list
(not even the repo's `updated_at`), so `ci-rerun` reads the PR list of every
repo with something open on each sweep. It then reads the comments of a repo
from the last 2 hours at once; a PR that may ask and whose last run is older
reads its own.

A repo the CI App can see with no Checks gets no run and no Status. Install
the App on selected repos, not a whole organisation, so a leaked key
reaches only the repos you mean to check.

## Rings

A Watched Repo's Checks come in three rings, found by key name in
`ci-checks`:

| Ring | Key | Runs in |
| --- | --- | --- |
| org | `_org.<check>.sh` | every Watched Repo; nothing can remove it |
| type | `_type-<type>.<check>.sh` | every repo of that type |
| repo | `<owner>.<repo>.<check>.sh` | that repo |

- **Watching.** With at least one `_org` key, every repo CI can see (not
  archived) is watched, whether or not it has Checks of its own. With none,
  a repo is watched as above.
- **Type.** Detected from the repo's tracked files at the commit under test:
  `go` (go.mod), `python` (pyproject.toml, setup.py, requirements*.txt),
  `node` (package.json), `docker` (a Dockerfile), `kubernetes` (a
  kustomization.yaml or Chart.yaml, or YAML under `k8s/`, `kubernetes/`,
  `manifests/`, `deploy/`, `deployments/` at the root). A repo can have
  several. It is a guess from files: set the repo custom property `ci-type`
  to a type name to replace it (the CI App needs custom properties read
  access; without it the guess stands).
- **Replace or add.** A repo key with the name of a type Check replaces it
  for that repo; with a new name it adds one. Baseline names are reserved:
  a repo or type key named like an `_org` Check is ignored, and the run's
  log says so. When two types define the same name, the first type by name
  wins.
- **Where they live.** All three are keys of the Config Repo's `ci-checks`,
  so every ring runs the default branch's definition, never the PR's.
- **Report-only first.** `ci-limits` `ring-mode` is `report` by default:
  `_org` and `_type-` Checks run and post their `argo-ci/<name>` status, but
  a failure is posted as a success whose text begins "Report only, not
  enforced", so `argo-ci/all` does not wait on it. A repo's own Checks are
  always enforced. Set `ring-mode: enforce` in an Overlay to make the rings
  count.

`scripts/ci-estate-measure.py` reports, per repo, the detected type, the
Checks it has and the baseline files it lacks.

## Another repo or organisation

1. Install the CI App on the repo (or give the stopgap token access).
   Another organisation needs its own installation of the same App; each
   step finds the installation that covers its repo, so nothing else
   changes. The App must allow installs on other accounts
   ([CI App](github-app.md)).
2. Add the repo's Checks to the Overlay, `checks/<owner>.<repo>/<name>.sh`,
   and list each under the Overlay's `ci-checks` generator as
   `<owner>.<repo>.<name>.sh=checks/<owner>.<repo>/<name>.sh`.

That is all: once Argo CD syncs the Overlay, the next poll watches the
repo. Removing a repo's Checks stops it being watched.

Nothing in `repo-ci.yaml`, `repo-ci-vm.yaml`, `github-poller.yaml`,
`poller/find.sh` or `rerun.yaml` names a repo. `tests/argo_ci_poller/run.sh` checks this
against a fake GitHub.
