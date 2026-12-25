# The CI App and the ci-github-app Secret

The CI App is the GitHub App an Install acts as: Contents read, Pull
requests write (the finish comment that wakes a waiting agent; without it CI
still sets statuses and logs why it couldn't comment), Commit statuses read and write, Checks write (the `Argo CI` check run, which
shows what the Run Record knows about a head; without it CI posts nothing
there and logs why, and the Summary Status still gates the merge), and, with
a direct route, Issues read (a failed Check's log is on an ordinary issue;
without it the comment on the pull request may have no log,
[self-heal.md](self-heal.md#github-permissions)), installed on selected repos
in each organisation the Install serves. Its tokens last one hour and reach
only the repos it is installed on.

The Engine reads its credentials from one Secret, `ci-github-app`, in the
Install's namespace, mounted at `/github-app` in the steps that talk to
GitHub only (never in a Check). The Overlay decides how that Secret is made;
the Engine doesn't. It holds either

- `app-id`, `installation-id` and `private-key` (the App's PEM key), or
- a single `token`: a stopgap user token that can read the repos and write
  their commit statuses, for trying Argo CI before the App exists. Statuses
  then show as that user.

When the App's values are there they win over a `token`. `scripts.yaml`
(`github.sh`) makes the tokens: for each repo it finds the installation
that covers it, so one App installed on several organisations serves them
all, and it never prints the key, the App token or an installation token.

A Check's `fetch` line downloads a second repo with a read-only token for
that repo, so the App must be installed on that repo's organisation too.

## How an Install fills it

The Secret is the Engine's only credential, and the Engine names no secret
store. An Install picks one of these:

- **A plain Secret, made in the cluster.** Nothing for it goes in the
  Overlay or in git. Make it once in the Install's namespace (the Overlay's
  `namespace` value), with the files read from disk so the key never
  reaches the command line:

  ```sh
  kubectl -n <namespace> create secret generic ci-github-app \
    --from-file=app-id=<file> --from-file=installation-id=<file> \
    --from-file=private-key=<the App's .pem>
  ```

  The render test's sample `tests/argo_ci_render/samples/plain-secret` is
  such an Install.
- **Anything that makes a Secret named `ci-github-app`.** The Overlay adds
  it as a resource: whatever object the cluster's secret-store operator
  turns into a Secret, a sealed secret, and so on. Its keys must be the
  ones above.

Never put the Secret itself, with its values, in the Overlay: the key would
then be in git.

## Make the App and store its key: the wizard

`setup/github-app.sh` walks a person through the steps only they can do,
and checks each one, saying pass or fail, before the next starts:

```sh
<the Engine>/setup/github-app.sh <the Overlay's folder>
```

1. Reads the Overlay (`kubectl kustomize`) to find the namespace and where
   `ci-github-app` comes from: nothing named `ci-github-app` means a plain
   Secret, made here with `kubectl`; another object named `ci-github-app`
   means a secret store, filled by the Overlay's own
   `ci-github-app-store.sh` (it takes `ready`, `put DIR`, `check DIR` and
   `get DIR`; DIR holds the files `app-id`, `installation-id` and
   `private-key`). An Overlay that renders the Secret itself is refused.
2. Asks for the App's name, its owner and the repos it must reach. Repos in
   more than one account need a public App: a private App installs only on
   its owner. A public App still reaches only the repos each installation
   picks.
3. Makes the App from a manifest (the permissions above, no webhook). Two
   ways, and neither needs the person's browser to reach the machine the
   wizard runs on:
   - **Local** (the default on a desktop): the wizard's own listener, on
     `127.0.0.1` and only during this stage, serves the page that posts it
     to GitHub, so a browser on the same machine can open it, including a
     Windows one started from WSL or a snap with its own `/tmp`. After
     "Create GitHub App", GitHub sends the browser back to that listener,
     and the wizard carries on. If the browser can't reach it, the person
     pastes the address it ended on, hidden.
   - **Handoff** (an agent's browser; on by itself over SSH, or with
     `ARGO_CI_SETUP_HANDOFF=DIR`; `ARGO_CI_SETUP_HANDOFF=off` forces the
     listener): no listener. The wizard writes into `DIR` (made private,
     `0700`; over SSH it is `~/.local/state/argo-ci/handoff`)
     `manifest.json`, `post-url` (GitHub's new-App page for the owner, with
     this run's `state`), `state` and `submit.js`, prints where they are,
     and waits up to an hour (`ARGO_CI_SETUP_HANDOFF_WAIT` seconds) for
     `DIR/callback`. See "Handoff: the agent's side" below.

   The one-time code from GitHub's redirect becomes the App and its key,
   which go straight into a private temporary folder; the code never
   reaches a command line (curl reads the URL from stdin), the screen or a
   log. An address must carry this run's `state`, or the stage fails. On a
   re-run, once the App exists, it
   reads back the key the Install holds and keeps it if it still works.
   Only when it doesn't does the person make a new key on the App's page
   and give the wizard the downloaded `.pem`.
4. Opens the install page for each account; the person picks "Only select
   repositories". It fails if any account has the App on all its repos, if
   any repo asked for is missing, or if an installation reaches a repo that
   wasn't asked for (`GET /installation/repositories`).
5. Stores `app-id`, `installation-id` and `private-key` and reads back that
   they match (by hash).
6. Gets a one-repo token per account, as `github.sh` does, and reads the
   repo with it. It checks again that the App subscribes to no events and
   that its webhook goes nowhere but the homepage (`APP_HOOK_URL` in the
   state file), since the browser that made it could change that on the
   App's page after stage 3. When this run used a new key, or made the App (whoever's browser made it
   could have generated a second key there), it then names that key's
   SHA256 fingerprint (the one to keep) and the old key's (the one to
   delete) and asks the person to delete every other key on the App's
   page. App keys never expire, and an App can have at most 25. GitHub has
   no API to list or delete an App's keys, so **the wizard cannot check
   that they were deleted**: it takes the person's word, and lists the
   step under "still to do" if they say no. For a newly made App the review
   is kept owed in the state file (`KEY_REVIEW`) until the person says yes,
   so a run that stops first, or a no, brings it back on the next run. Last, it offers to delete the
   downloaded `.pem`. If any stage fails before this, the download stays
   where it is, and the wizard prints its path for the next run.

The key is never printed, logged, put on a command line or saved in the
wizard's state file (`~/.local/state/argo-ci/github-app.env`, public values
only), and the temporary folder goes when the wizard ends.
`tests/argo_ci_setup/run.sh` runs it end to end against a fake GitHub; the
real GitHub steps are checked by hand on the second Install (#147).

### Handoff: the agent's side

Nobody opens a WSL window, a tunnel or a page on the wizard's machine. An
agent with a browser (a Chrome extension, a built-in browser or computer
use) signed in to GitHub as the App's owner, or an admin of the owning
organisation:

1. Reads `DIR/submit.js` on the wizard's machine, and runs it in a
   `github.com` tab. It posts `manifest.json` to `post-url`, as the local
   page would. (Or the agent posts that form itself: one field, `manifest`.)
2. Checks the name and clicks "Create GitHub App".
3. GitHub sends the tab to
   `http://127.0.0.1:9/argo-ci-app-created?code=...&state=...`. Nothing
   listens there (Chrome refuses the port outright), so the code never
   reaches any server. The page doesn't load, but the address bar still holds the address.
4. On the wizard's machine, writes that address (or just its query, or the
   bare code) to the callback file in one step:

   ```sh
   printf '%s\n' "$ADDRESS" >"$DIR/callback.tmp" && mv "$DIR/callback.tmp" "$DIR/callback"
   ```

The wizard reads the file, deletes it, checks the `state` and carries on.
Whatever comes in, the wizard then checks that the App GitHub made from the
code has the name and owner it asked for, and fails before the install step
if not. The `state` proves only that the writer saw this run's files, and a
bare code has none. It also checks that the App subscribes to no events and
that its webhook, if any, points only at the homepage it asked for, so a
changed manifest can't send repo events elsewhere. The code works once,
within an hour: do not print it, log it or put it on a command line other
agents can see. The later stages open only `github.com` pages (the install
page and the App's key page), which any browser reaches. Their prompts read
the terminal, so the agent answers them in the wizard's terminal
(for example a `tmux` pane on that machine).

Why a callback file and not a public redirect page (a
login-protected lab URL, behind the Install's own proxy, serving `/argo-ci-app-created`):
the file needs no new route, no listener reachable from the network and no
login flow, and the code never leaves the browser and the wizard's
machine. A public page would put the code in a proxy's access logs and
need a route that exists only during a set-up. It would also have to run
the wizard in the cluster, or forward the code back to it. The file is
simpler and keeps the code's path shorter.

`installation-id` is informational: `github.sh` finds the installation for
each repo itself, so one App installed on several organisations needs only
one Secret.
