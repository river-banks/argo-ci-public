# Argo CI property tests: every past bug as a rule

Each test here takes a bug Argo CI has had and states the rule that bug broke,
then checks the rule against many generated inputs instead of the one case
the fix's own test pinned. "An unreadable Statuses read never sums to green"
is checked for empty reads, cut-off JSON, HTML error pages and random text,
not only for the empty string that caused #275.

`bugs.tsv` lists every Argo CI fix found in the Engine's history and, for each one,
the test that would have caught it, or `-` with why there is none yet.
`prove.py` shows each listed test really catches its bug: it runs the test
on the code from just before the fix (it must fail on an assertion) and on
the fix itself (it must pass).

## Running

```
pip install --user hypothesis==6.122.3 PyYAML==6.0.2
python3 -m unittest discover -s tests/argo_ci_properties -p 'test_*_props.py'
python3 tests/argo_ci_properties/prove.py            # every bug with a test
python3 tests/argo_ci_properties/prove.py 275 827    # only these
```

`tests/run-unit.sh` runs the properties (not `prove.py`), and skips them
with a message when Hypothesis 6.122.3 is not installed.

Most bugs here were fixed before this repo existed, in the history the
Engine was imported from (commit 2007045 names it); their rows say
`upstream` in `history`. `prove.py` proves those against a checkout of
that history with full history, given as `ARGO_CI_PROPS_HISTORY=<path>`,
laying each old tree out as this repo's `engine/` (see its header for the
mapping). Without it, it prints `SKIPPED` for each such row and passes.
Rows that say `here` were fixed in this repo and prove from this checkout,
which needs its full history (`git fetch --unshallow`).

```
ARGO_CI_PROPS_HISTORY=<checkout> python3 tests/argo_ci_properties/prove.py
```

Where `busybox` is installed the shell properties also run under busybox
ash, the shell of the Engine's Alpine pods, which behaves differently from
dash (it fails a FIFO open when a background job ends: #827).

Hypothesis profiles (`ARGO_CI_PROPS_PROFILE`):

- `ci` (default): the same examples every run, so a red run is never luck.
- `explore`: 1000 fresh random examples a property. Run it now and then; a
  failure is a real bug in today's code.
- `prove`: what `prove.py` uses: like `ci`, without shrinking a failure.

## What a test reads

`props.ROOT` is this checkout, or `ARGO_CI_PROPS_ROOT` (how `prove.py` points
a test at an old tree). Read Engine files only through `props.engine(name)`
(`ROOT/engine/name`), and scan whole folders only through
`props.product_files()` (the Product's `engine/` and `run-record/`, and
`image-builds/` where an old tree had image-build Workflows). Shell
functions are cut from the real ConfigMaps (`props.function`) and run with
`props.sh`, so the test runs the code that ships, never a copy.

Harnesses reused from the example tests: the fake curl of
`tests/test_ci_gh_api.py`, the stub Kubernetes and Run Record of
`tests/test_ci_pull_router_record.py`, and the fake Kubernetes of
`tests/argo_ci_poller/test_janitor.py`. `tests/argo_ci_poller/podbox.py`
moves a script's fixed paths and ports to where any user can have them, for
these tests and those alike, so no root is needed.

A property whose upstream fix has not been re-synced into this Engine yet
carries `@props.not_resynced('<commit or PR>')`: it skips on this checkout,
naming that fix, and still runs on the trees `prove.py` builds. Drop the
decorator in the re-sync that brings the fix.

## Adding a bug

1. Write the rule as a test in the `test_<area>_props.py` it belongs to,
   with a comment naming the bug and what it did.
2. Add a row to `bugs.tsv`: id (issue number, or the fix's short hash when
   there is none), fix commit, `here` (a fix in this repo), area, the bug in
   one line, the test's `module.Class.test_name`, a note.
3. `python3 tests/argo_ci_properties/prove.py <id>` must print `PROVEN`.
   An error before the fix (the test could not even run the old code) is
   not a proof: make the test cope with the old code, or say so in the note.

A row with `-` is a fix with no property yet. Its note says why: `candidate`
rows are Engine logic still waiting for a property; the rest (configuration
values, dashboards, Check content) have nothing a property would add.
Issue numbers (`#275`) on `upstream` rows are the imported history's own.
