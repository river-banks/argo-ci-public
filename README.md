# Argo CI Engine

Argo CI is a CI system that runs on Argo Workflows. It watches GitHub
repos, runs each repo's Checks on your cluster and posts the results as
commit Statuses. Words are defined in [GLOSSARY.md](GLOSSARY.md).

This repo is the Product. An Install (a cluster running it) lives in its
owner's own Config Repo and pulls the Product in as a Kustomize remote base.
There are no GitHub Actions workflows here: checks, builds and releases
never run on Actions. The tests below run on a machine you control.

## What an Install needs

1. **Overlay values.** An Overlay is a Kustomize folder in your Config Repo
   that uses this repo as a base and patches the values below. Namespace,
   Argo UI and Grafana links, Install name, runbook link and the rest have
   working defaults, but `runbook` and the links should be set.
2. **The `ci-github-app` Secret.** The CI App's credentials, in the Install's
   namespace. Any resource your Overlay adds may make it. The wizard
   `engine/setup/github-app.sh` creates the App and the Secret; see
   [engine/docs/github-app.md](engine/docs/github-app.md).
3. **A Postgres connection.** The Run Record needs a Secret
   `run-record-postgres` with key `uri`, a libpq URI to any Postgres 14 or
   newer. See [run-record/README.md](run-record/README.md).

## The Overlay contract

- Engine: [engine/overlay-values.yaml](engine/overlay-values.yaml), explained
  in the "Overlay contract" section of [engine/README.md](engine/README.md).
- Run Record: [run-record/overlay-values.yaml](run-record/overlay-values.yaml),
  explained in [run-record/README.md](run-record/README.md).

A minimal Overlay's `kustomization.yaml`:

```yaml
resources:
  - https://github.com/river-banks/argo-ci-engine//engine?ref=v0.3.5
  - https://github.com/river-banks/argo-ci-engine//run-record?ref=v0.3.5
  - ci-github-app.yaml   # however the Install makes that Secret
```

Working examples that the tests render are in
[tests/argo_ci_render/samples/](tests/argo_ci_render/samples/).

## Layout

| Path | What |
|---|---|
| `engine/` | The Engine: workflows, poller, janitor, Checks library, alerts, dashboards |
| `run-record/` | The Run Record service and the Pane (its web page) |
| `tests/argo_ci_*/` | One folder per test: render, poller, run record, pane, setup, shards, VM Lane, Performance Review |
| `tests/test_*.py` | Unit tests for scripts in the Engine |
| `tests/argo_ci_properties/` | Every past bug as a property test, with `bugs.tsv` and `prove.py` |
| `GLOSSARY.md` | The words |

## Tests

```
tests/run-unit.sh                       every unit test that needs no Docker
tests/argo_ci_properties/prove.py       each past-bug property fails before its fix and passes after
                                        (the properties themselves run in run-unit.sh; Hypothesis 6.122.3)
tests/argo_ci_render/run.sh             renders the Engine alone and each sample Overlay, runs every rule
                                        (ARGO_CI_RENDER_HERE=1 installs the tools in this shell instead of Docker)
tests/argo_ci_poller/run.sh             poller, rerun and janitor against fakes (Docker, or
                                        ARGO_CI_POLLER_HERE=1 to run in this shell, as run-unit.sh does)
tests/argo_ci_run_record/run.sh         Run Record API against a real Postgres
tests/argo_ci_pane/run.sh               the Pane's page (Node 22 or newer)
tests/argo_ci_setup/run.sh              the CI App wizard (Docker)
tests/argo_ci_vm_lane/run.sh            the VM Lane's Statuses (Docker)
```

Each test's header says what it needs. Nothing touches a cluster or GitHub.

## Releases

A release is a Git tag (`v0.1.2`). Overlays pin `?ref=<tag>`.

To release: a PR changes `VERSION` and the `?ref=` lines above, and merges.
Then run `tools/release.sh` (by hand or from your own CI, with a token that
can write Contents) for the merged commit. It makes a
GitHub release at the merged commit, which creates the tag in the same API
call, so no tag ref is pushed. It refuses when the tag exists, the commit is not on main, or the
README pins a different tag.
