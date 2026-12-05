# Argo CI Run Record

The Run Record service keeps one Entry per Check per pull request head
commit, and one Attempt per try of that Check (ADR 0018). The Engine sends it
small events; the check run and the Pane read it back. It names no repo,
organisation or cluster: an Install supplies those as Overlay values and one
Secret. Words follow the Argo CI glossary (`../GLOSSARY.md`).

The GitHub Status stays the Merge Gate. If this service is down, no Check
fails and no merge is blocked: the Engine's event sender never fails the step
that calls it.

Python 3.12, the standard library's HTTP server and psycopg 3. It owns the
schema and does all the writing; nothing else touches its tables.

## Event contract

`POST /v1/events` takes one JSON object.

| Field | Meaning |
|---|---|
| `key` | The idempotency key: `<run>/<check>/<attempt>/<type>`. The service refuses any other value |
| `type` | `queued`, `running`, `passed`, `failed`, `broke`, `skipped`, `not_offered` or `stopped` |
| `repo` | `owner/name` |
| `pr` | The pull request number, 1 to 2147483647 |
| `head` | The full lowercase commit hash of the pull request head |
| `check` | The Check's name |
| `run` | The Run (or VM Run) the event comes from, as the Engine names it |
| `attempt` | Which try of this Check on this head, 1 to 2147483647. The sender counts it; a rerun sends the next number |
| `at` | When it happened, required, with a zone and between the years 2000 and 2100: `2026-11-06T10:00:00Z`. `seen` has the same range but may be left out |
| `seen`, optional | When CI first saw the head (Seen). The earliest value sent for a head stands, and every Entry of the head copies it |
| `ring`, `lane`, `host`, optional | Where the Check belongs and runs. The value from the latest event that carries it (by `at`, then by `key`) stands, whatever order events arrive in; an absent field leaves it |
| `report_only`, optional | `true` for a Failed Check from a Ring that is not enforced |
| `reason_code` | Queued (optional): `poller_pending`, `no_run_slot`, `no_vm_slot` or `agent_unclaimed` (the glossary's Queued Reasons). Skipped (required): `no_changed_file`, `lane_off_report_only`, `no_check_of_type` or `covered_by_repo_check` (the Skip Reasons). Not Offered (required): `fork_pr`, `past_first_100` or `repo_not_watched`. Stopped (required): `newer_commit`, `pr_closed`, `hung`, `preempted`, `quarantined` or `pod_fault`. Any other type may not carry one |
| `reason_text`, optional | Free text kept beside the code; on a result, its message |
| `download_seconds`, `pull_seconds`, optional | How long the host spent getting the Check ready before it ran (spec #665): downloading the source, and pulling images. Seconds, 0 to 86400, measured by the pull Agent and sent on a result event (`passed`, `failed` or `broke`); other events ignore them. An absent field is stored as `null`, not 0, so a lane that does not measure it shows no number. The first result of an Attempt stands |
| `name`, `looks_for`, `plain`, `band`, optional | The Check's words for the Pane (spec #673): its name in two to four words, what it looks for in one sentence, its plain paragraph, and its Band (`every repo`, `repos like this one` or `this repo only`, the Pane's name for its Ring). Each comes from the latest event that carries it, like `ring`; an absent field, or an empty string, leaves it. The Engine reads them from the Check script's `# argo-ci name:`, `looks-for:` and `plain:` lines and works the Band out from the Check's key |
| `title`, `blurb`, `git_title`, optional | The pull request's plain title (the first line of its body), blurb (the first paragraph after it) and Git title. They land on the head, from the latest event that carries each; any Check's event may carry them. The poller sends them with Seen |

Text fields may not hold a NUL. Anything else is refused with `400` and `{"error": "..."}`, so a misspelt field
never silently drops. Answers: `201 {"status": "recorded"}`, `200 {"status":
"duplicate"}` for a key already applied (nothing changes), `400` for a bad
event, `503` when the database is down (the sender retries).

How events combine, in any order:

- An Attempt keeps the furthest state it reached (queued, then running, then
  one ending: a result, `skipped`, `not_offered` or `stopped`), its earliest
  queued and started times, and the first ending to arrive. A late `queued`
  never overwrites `passed` or `stopped`.
- The Entry copies its latest Attempt (highest `attempt`): State, run, times
  and reason. A rerun adds an Attempt and moves the Entry back to Queued; an
  older Attempt's late event never moves it.
- A Queued Entry shows its Queued Reason; a Skipped, Not Offered or Stopped
  Entry shows its own reason code. Passed, Failed and Broke show none.

## Read API

`GET /v1/entries?repo=<owner/name>&pr=<n>&head=<sha>` returns the head's Seen,
its `title`, `blurb` and `git_title`, and every Entry (ordered by Check name),
each with its `state`
(`Queued`, `Running`, `Passed`, `Failed`, `Broke`, `Skipped`, `Not Offered` or `Stopped`), `reason`, `ring`,
`lane`, `host`, `report_only`, its words `name`, `looks_for`, `plain` and
`band` (`null` when never sent, so the Pane shows the Check's key and a "no
description yet" tag), `seen`, `queued_at`, `started_at`, `finished_at`,
`time_to_start_seconds` (Queued to Running for the latest Attempt, `null`
until it has started), `run`, `log_link` and `attempts`. Each Attempt carries `download_seconds`, `pull_seconds` and `ready_seconds` (their sum), all `null` when the host did not say. The head's `title`
falls back to its `git_title` in full when no plain title was sent, so the
Pane never shows an empty heading; both are `null` when nothing was sent.
A head with no Entries returns an empty list. `GET /healthz` answers `200`
without the database.

The same answer carries two numbers for the head:

- `merge_gate` is `{"passed": bool, "counting": [{"check", "state"}]}`, the
  glossary's Merge Gate worked out from the Entries. Queued, Running, Broke,
  Not Offered and Failed count; Skipped, Passed, Stopped and a Failed Check
  with `report_only` do not. `passed` is true when nothing counts. A head with
  no Entries has `merge_gate: null`, not a pass. The Flaky list lives in the
  Engine, which sends a Flaky Check's failure with `report_only: true`; this
  service never sees the list.
- `time_to_feedback_seconds` is the time from Seen to the latest `finished_at`
  of the head's Entries, once none is Queued or Running. Until then, or
  without a Seen, it is `null`. The service keeps no Summary Status time, so
  the last result stands in for it. A rerun makes it `null` again until the
  rerun finishes.

### The repo read

`GET /v1/board?repo=<owner/name>[&days=<n>]` is the Repo Page's data: the
repo's open pull requests, newest activity first. Each has its `pr`, `head`
(the newest head), `title` (the Git title when there is no plain one),
`git_title`, `seen`, and `bands`, one cell per Band (`every repo`, `repos like
this one`, `this repo only`) holding the worst Check State in that Band, the
number of Checks (`count`) and `report_only` (true when the worst State is
Failed and every Failed Check in the Band is Report Only). A Band with no
Check says `none`. Worst runs Failed, Broke, Not Offered, Queued, Running,
a Report Only Failed, Stopped, Passed, Skipped. An Entry with no `band` takes
the Band of its `ring` (`org`, `type` or `shared`, `repo`); one with neither
is counted in `unplaced`, which is present only when something is in it.

The Run Record is not told when a pull request closes, so "open" means: active
in the last `days` days (14 unless asked, at most 3650) and not closed, where
a pull request is closed when every Entry of its newest head is Stopped with
reason `pr_closed`.

`POST /v1/repos` keeps the estate job's snapshot and `GET /v1/repos` is the
Repos and Rings table. The snapshot is `{"at": <time with a zone>, "repos":
[...]}`; each repo is `{"repo", "watched": true, "types": [...],
"type_source": "detected" or "ci-type" (or null), "rings": {"org": [...],
"type": [...], "repo": [...]}}` (the Check names that apply in each Ring) or
`{"repo", "watched": false, "reason": "archived", "no_checks", "throwaway" or
"not_visible"}`. One snapshot is kept: a newer `at` replaces it, an older one
is answered `{"status": "older"}` and changes nothing; a bad one is `400` and
changes nothing. The read gives `taken_at`, `bands`, `repos` (a Repo Row each:
`types`, `type_source` and `cells`, a Ring Cell per Band with `applies`, `ran`,
`report_only`, `checks` and `note`) and `unwatched` (`repo`, `reason`). `ran`
counts the Entries of the repo's last pull request in that Band in any State
but Queued and Skipped; `report_only` counts those that are Failed and Report
Only. The `note` of a repo with no Type says `no type, none apply` on its
`repos like this one` cell.

## The Pane

`GET /` and `GET /pane/<file>` serve the folder `pane/` beside the service's
package as it is (`index.html` for `/`), with `Cache-Control: no-cache`, and
`404` when the folder does not exist or the file is not in it. Nothing outside
the folder is ever read. `PANE_DIR` points the service at another folder. The
pages themselves (the pull request page, the repo board, the Repos and Rings
tab) live in that folder and call the read API over the same origin; the
Product adds no login, so an Install puts the service behind its own sign-in.
Spec #673 chose a page of our own over Grafana dashboards (free Grafana cannot
draw the nested rows, chips or the board, #557), which amends ADR 0017 and
0018; the read-only role below stays for Grafana and any other direct reader.

## Read-only role

`sql/0001_read_role.sql` makes the role `run_record_reader`: `SELECT` on
`heads`, `entries` and `attempts`, no write, no schema change, no access to the
raw `events`. It cannot log in. An Install that reads the tables directly (Grafana,
an ad-hoc query) makes a login user and runs `GRANT run_record_reader TO <that
user>`; the Pane's pages do not need it, they call the read API. The Run Record needs a database of
its own: the same file revokes `CREATE` on schema `public` from `PUBLIC`
(PostgreSQL 14 grants it to everyone, which would let the role make and write
its own tables), and that revoke only takes effect when the service's user owns
the schema, as the owner of a CloudNativePG app database does. If the service's own database
user may not create roles, the Install creates `run_record_reader` first
(`CREATE ROLE run_record_reader NOLOGIN`) and the file only grants.

## Retention

`cronjob.yaml` runs `python -m api.prune` daily at 03:17 in the service's own
image. It deletes Entries and Attempts whose newest time (queued, started or
finished) is older than the Overlay's `retention-days` (90 by default), then
heads left with no Entries and a Seen past the retention, and event keys
received before it. A rerun keeps its Entry and loses only an Attempt past the
retention. The prune refuses a `retention-days` that is not a whole number of
days, 1 or more, and deletes nothing.

## Install

An Install lists this folder under `resources` (as it lists the Engine) and
supplies:

| What | How | Default |
|---|---|---|
| Namespace | `namespace` in ConfigMap `run-record-overlay` (a patch) | `argo-ci` |
| Log link | `log-link-template` in `run-record-overlay`: a link with `{repo}`, `{pr}`, `{head}`, `{check}`, `{run}` and `{attempt}` swapped for the Entry's URL-quoted values | empty: no link |
| Image | kustomize `images:` for `docker.io/library/argo-ci-run-record`: `newName`, `newTag` and `digest` together, built from this folder's `Dockerfile` | a placeholder that never starts |
| Retention | `retention-days` in `run-record-overlay`: how many days the daily prune keeps Entries and Attempts | `90` |
| Pane folder | `PANE_DIR` in the container's environment: the folder served at `/` and `/pane/<file>` | `pane/` beside the service package; 404 when neither exists |
| Postgres | a Secret `run-record-postgres` in the namespace, key `uri`: a libpq connection URI such as `postgresql://user:password@host:5432/dbname`. Any Postgres 14 or newer will do (a CloudNativePG cluster's app Secret has a `uri` key already) | none: the Install makes it |

The service creates and migrates its own tables on start (`migrations/`, then
`sql/`, each file once, in name order, under an advisory lock), so a deploy
needs no manual SQL. Its Service is `run-record:8080`.

## Tests

The tests start the real service and drive it over HTTP against a real
Postgres. Nothing below the HTTP API is mocked.

```sh
tests/argo_ci_run_record/run.sh                      # every test
tests/argo_ci_run_record/run.sh test_events.RerunTests   # one class
```

`run.sh` uses the first Postgres it finds: `RUN_RECORD_TEST_DATABASE_URL` (an
empty database it may wipe), local Postgres binaries (a throwaway cluster),
or Docker. It installs `requirements.txt` if psycopg is missing. The render
test (`tests/argo_ci_render/run.sh run-record`) renders this folder and fails
if any file in it names a repo, organisation, cluster host or lab value.

## Files

| File | What it is |
|---|---|
| `service/` | The HTTP server (`app.py`), the event contract and how events change the record (`events.py`), the migration runner (`migrate.py`) |
| `api/` | The read side: `entries.py` is the per-head read (and Time to Start), `gate.py` the Merge Gate answer and Time to Feedback, `board.py` the per-repo read, `repos.py` the repos snapshot and the Repos and Rings read, `prune.py` the daily prune |
| `pane/` | The Pane's static files (served at `/`): `index.html`, `app.js` (the page), `model.js` (what it says), `view.js` (its HTML), `style.css` and `fonts/` (the Switchboard look) and `pane.css` |
| `migrations/` | The schema, one numbered `.sql` file per change |
| `sql/` | More SQL applied after `migrations/` (read views, roles) |
| `overlay-values.yaml`, `kustomization.yaml`, `deployment.yaml`, `service.yaml`, `cronjob.yaml` | The Kustomize base |
| `Dockerfile`, `requirements.txt` | The image |
