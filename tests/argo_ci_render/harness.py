"""Argo CI's render test. run.sh runs it in a container; see run.sh for usage.

Cases, each a folder kustomize builds:
  engine            engine, the base alone
  overlays/<name>   each real Overlay in overlays/
  samples/<name>    each sample Overlay here
  bad/<name>        each broken sample: must fail on one rule and pass the rest

Rules: every rules/<rule>.py, run once per case with these variables set,
picked up with no edit here. A rule exits 0 to pass and 1 to fail, and
prints one line per problem starting "FAIL "; other lines are notes.
  CASE             the case's name, as above
  CASE_DIR         its folder
  RENDERED         what kustomize built from it
  ENGINE_DIR       its Engine: CASE_DIR/engine if it brings one, else the real one
  EXPECT           the values it must render, if any: CASE_DIR/expect.yaml,
                   or expect/<name>.yaml here for engine and overlays/<name>
  RENDER_TEST_DIR  this folder
  PRODUCT_FOLDERS  the Product's other folders beside the Engine, split by spaces

A bad case breaks the rule named in its rule.txt, or else the rule its
folder is named after. Failing to render counts as failing rule "render".
"""
import os
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
ARGO_CI = REPO


class Case:
    def __init__(self, name, folder, bad_rule=None, only=None):
        self.name, self.dir, self.bad_rule = name, folder, bad_rule
        # The rules that apply to this case; None: all of them. A Product
        # folder holds no Argo objects, so the Engine's rules do not.
        self.only = only
        self.short = name.rsplit("/", 1)[-1]

    @property
    def expect(self):
        own = self.dir / "expect.yaml"
        if own.exists():
            return own
        shared = HERE / "expect" / f"{self.short}.yaml"
        return shared if self.name in ("engine", f"overlays/{self.short}") and shared.exists() else None

    @property
    def engine(self):
        own = self.dir / "engine"
        return own if own.is_dir() else ARGO_CI / "engine"


# Product folders beside the Engine (ADR 0017): rendered as cases of their own,
# checked by the rules the Engine's Argo objects don't matter to, and scanned by
# the purity rule.
PRODUCT_FOLDERS = ("run-record",)
PRODUCT_RULES = ("schema", "pinned-images", "purity")


def folders(parent):
    return sorted(p for p in parent.iterdir() if (p / "kustomization.yaml").exists()) if parent.is_dir() else []


def good_cases():
    return ([Case("engine", ARGO_CI / "engine")]
            + [Case(p.name, p, only=PRODUCT_RULES) for p in folders(ARGO_CI) if p.name in PRODUCT_FOLDERS]
            + [Case(f"overlays/{p.name}", p) for p in folders(ARGO_CI / "overlays")]
            + [Case(f"samples/{p.name}", p) for p in folders(HERE / "samples")])


def bad_cases():
    out = []
    for p in folders(HERE / "bad"):
        rule = (p / "rule.txt").read_text().strip() if (p / "rule.txt").exists() else p.name
        out.append(Case(f"bad/{p.name}", p, rule))
    return out


def rules():
    return {p.stem: p for p in sorted((HERE / "rules").glob("*.py"))}


def render(case, out):
    r = subprocess.run(["kustomize", "build", str(case.dir)], capture_output=True, text=True)
    out.write_text(r.stdout)
    err = [l for l in r.stderr.splitlines() if "'vars' is deprecated" not in l and "never replaced" not in l]
    return r.returncode == 0, err


def run_rule(path, case, rendered):
    env = dict(os.environ, CASE=case.name, CASE_DIR=str(case.dir), RENDERED=str(rendered),
               ENGINE_DIR=str(case.engine), EXPECT=str(case.expect or ""), RENDER_TEST_DIR=str(HERE),
               RENDER_CACHE=str(rendered.parent / "cache"), PRODUCT_FOLDERS=" ".join(PRODUCT_FOLDERS))
    r = subprocess.run([sys.executable, str(path)], capture_output=True, text=True, env=env)
    lines = (r.stdout + r.stderr).splitlines()
    return r.returncode == 0, lines


class Report:
    """Collects a case's lines so cases can run side by side and still print in order."""

    def __init__(self):
        self.failures = 0
        self.failed = []
        self.lines = []

    def line(self, ok, text, notes=()):
        self.lines.append(f"{'ok  ' if ok else 'FAIL'}  {text}")
        self.lines += [f"        {n}" for n in notes]
        if not ok:
            self.failures += 1
            self.failed.append(text)

    def summary(self):
        """The last line of a failed run, naming what failed: the CI status
        shows a run's last matching line, and its log keeps only 60."""
        return "FAILED: " + "; ".join(self.failed)

    def flush(self):
        print("\n".join(self.lines), flush=True)
        self.lines = []


def run_all(tasks, report):
    """Runs each task(Report) on a few threads (every case is a handful of
    subprocesses) and prints their lines in task order, as each finishes."""
    jobs = int(os.environ.get("RENDER_JOBS") or min(4, os.cpu_count() or 1))

    def one(task):
        r = Report()
        task(r)
        return r

    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        for r in [pool.submit(one, t) for t in tasks]:
            r = r.result()
            r.flush()
            report.failures += r.failures
            report.failed += r.failed


def check_case(case, chosen, report, work):
    """Runs the chosen rules on case. Returns {rule: passed}."""
    rendered = work / (case.name.replace("/", "_") + ".yaml")
    ok, err = render(case, rendered)
    results = {"render": ok}
    if case.only is not None:
        chosen = {r: p for r, p in chosen.items() if r in case.only}
    if case.bad_rule is None:
        report.line(ok, f"{case.name}: renders", err if not ok else ())
    if not ok:
        return results, err
    notes = {}
    for rule, path in chosen.items():
        results[rule], notes[rule] = run_rule(path, case, rendered)
        if case.bad_rule is None:
            report.line(results[rule], f"{case.name}: {rule}", notes[rule])
    return results, notes


def check_bad(case, all_rules, report, work):
    results, notes = check_case(case, all_rules, report, work)
    failed = sorted(r for r, ok in results.items() if not ok)
    good = failed == [case.bad_rule]
    detail = []
    if not good:
        detail.append(f"failed: {', '.join(failed) or 'nothing'}; should fail on {case.bad_rule} alone")
        detail += [f"{r}: {l}" for r in failed if isinstance(notes, dict) for l in notes.get(r, [])]
        if not isinstance(notes, dict):
            detail += notes
    report.line(good, f"{case.name} fails on {case.bad_rule} alone", detail)


def main(args):
    if args == ["selftest"]:
        return selftest()
    if args == ["refresh-schemas"]:
        if os.environ.get("ARGO_CI_RENDER_HERE") != "1":
            print("refresh-schemas writes into the repo: run ARGO_CI_RENDER_HERE=1 tests/argo_ci_render/run.sh refresh-schemas")
            return 2
        return subprocess.run([sys.executable, str(HERE / "schemas" / "refresh.py")]).returncode
    all_rules, good, bad = rules(), good_cases(), bad_cases()
    report = Report()
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "cache").mkdir()
        if not args:
            run_all([lambda r, c=c: (r.lines.append(f"== {c.name}"), check_case(c, all_rules, r, work))
                     for c in good], report)
            print("== bad cases: each fails on its own rule alone")
            run_all([lambda r, c=c: check_bad(c, all_rules, r, work) for c in bad], report)
        else:
            name = args[0]
            cases = [c for c in good if name in (c.name, c.short)]
            if name not in all_rules and not cases:
                known = sorted({c.short for c in good} | set(all_rules))
                print(f"unknown case or rule {name}; known: {', '.join(known)}, selftest")
                return 2
            run_all([lambda r, c=c: (r.lines.append(f"== {c.name}"), check_case(c, all_rules, r, work))
                     for c in cases], report)
            if name in all_rules:
                print(f"== rule {name} on every case")
                run_all([lambda r, c=c: check_case(c, {name: all_rules[name]}, r, work)
                         for c in good if c not in cases], report)
            mine = [c for c in bad if c.bad_rule == name or c.short.startswith(name) or c.bad_rule.startswith(name)]
            if mine:
                print("== bad cases: each fails on its own rule alone")
            run_all([lambda r, c=c: check_bad(c, all_rules, r, work) for c in mine], report)
    if report.failures:
        print(f"{report.failures} checks failed")
        print(report.summary())
        return 1
    print("all checks passed")
    return 0


SELFTEST_RULE = '''"""Selftest: fails on any case that holds a file named selftest-flag."""
import os, sys
from pathlib import Path
if (Path(os.environ["CASE_DIR"]) / "selftest-flag").exists():
    print("FAIL the case holds selftest-flag")
    sys.exit(1)
print("no selftest-flag")
'''


def selftest():
    """Adds a rule, a sample and a bad case to a copy, and checks the harness
    picks all three up with no edit to it."""
    report = Report()
    with tempfile.TemporaryDirectory() as tmp:
        copy = Path(tmp) / "repo"
        for part in ("engine", "run-record", "tests/argo_ci_render"):
            shutil.copytree(REPO / part, copy / part)
        t = copy / "tests" / "argo_ci_render"
        (t / "rules" / "zz-selftest.py").write_text(SELFTEST_RULE)
        engine = "../../../../engine"
        for folder in (t / "samples" / "zz-selftest", t / "bad" / "zz-selftest"):
            folder.mkdir(parents=True)
            (folder / "kustomization.yaml").write_text(f"resources:\n  - {engine}\n")
        (t / "bad" / "zz-selftest" / "selftest-flag").write_text("")
        r = subprocess.run([sys.executable, str(t / "harness.py")], capture_output=True, text=True)
        out = r.stdout.splitlines()
        n_good = len([c for c in good_cases() if c.only is None]) + 1
        report.line(r.returncode == 0, "the harness passes with the new rule, sample and bad case",
                    out[-20:] if r.returncode else ())
        report.line("ok    samples/zz-selftest: renders" in out, "the new sample is rendered as a case")
        ran = [l for l in out if l.startswith("ok    ") and l.endswith(": zz-selftest")]
        report.line(len(ran) == n_good, f"the new rule ran on every case ({len(ran)} of {n_good})")
        report.line("ok    bad/zz-selftest fails on zz-selftest alone" in out,
                    "the new bad case fails on the new rule alone")
        r = subprocess.run([sys.executable, str(t / "harness.py"), "zz-selftest"], capture_output=True, text=True)
        report.line(r.returncode == 0 and "ok    bad/zz-selftest fails on zz-selftest alone" in r.stdout,
                    "run.sh zz-selftest runs the new sample, the new rule and its bad case",
                    r.stdout.splitlines()[-10:] if r.returncode else ())
        (t / "bad" / "zz-selftest" / "selftest-flag").unlink()
        r = subprocess.run([sys.executable, str(t / "harness.py"), "zz-selftest"], capture_output=True, text=True)
        report.line(r.returncode == 1, "a bad case that no longer breaks its rule makes the run fail")
    report.flush()
    if report.failures:
        print(f"{report.failures} checks failed")
        print(report.summary())
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
