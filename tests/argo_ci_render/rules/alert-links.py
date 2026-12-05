"""Alert links: every alert's push opens its dashboard and runbook section.

On every case, each rendered alert has:
  - annotation dashboard_url, <grafana>/d/<uid>[?<query>], where uid is a dashboard
    this case renders (such as argo-ci-now);
  - annotation runbook_url, <runbook>#<alert name in lower case>, the
    anchor GitHub gives a heading "### <alert name>".
<runbook> is an http(s) link or a path in this repo. A path, or a GitHub
link .../blob/<ref>/<path> to a file here, must name a file that holds the
heading the anchor names; other links aren't checked.
"""
import os
import re
import sys
from pathlib import Path

sys.path.insert(0, os.environ["RENDER_TEST_DIR"])
import obslib  # noqa: E402

REPO = Path(os.environ["RENDER_TEST_DIR"]).parents[1]
fail = obslib.fail


def anchor(heading):
    """The anchor GitHub gives a Markdown heading."""
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def anchors(path):
    return {anchor(m.group(1)) for m in re.finditer(r"^#+\s+(.+)$", path.read_text(), re.M)}


def local_file(link):
    """(the repo file a runbook link names or None, whether it must exist)."""
    m = re.match(r"https://github\.com/[^/]+/[^/]+/blob/[^/]+/(.+)$", link)
    if m:
        p = REPO / m.group(1)
        return (p if p.is_file() else None), False
    if re.match(r"https?://", link):
        return None, False
    p = REPO / link
    return (p if p.is_file() else None), True


uids = {dash.get("uid") for _, _, dash in obslib.dashboards()}
headings = {}
count = 0
for group, alert, rule in obslib.alerts():
    count += 1
    notes = rule.get("annotations") or {}
    dash, runbook = notes.get("dashboard_url"), notes.get("runbook_url")
    cause = notes.get("cause")
    if not cause or len(cause) > 200:
        fail(f"{alert} ({group}): needs a cause annotation of 1 to 200 characters")
    if not dash:
        fail(f"{alert} ({group}): no dashboard_url annotation")
    else:
        m = re.match(r"^\S+/d/([\w-]+)(\?.*)?$", dash)
        if not m:
            fail(f"{alert} ({group}): dashboard_url {dash} isn't <grafana>/d/<uid>")
        elif m.group(1) not in uids:
            fail(f"{alert} ({group}): dashboard_url names uid {m.group(1)}, "
                 f"not a dashboard this case renders ({', '.join(sorted(uids))})")
    if not runbook:
        fail(f"{alert} ({group}): no runbook_url annotation")
        continue
    base, _, frag = runbook.partition("#")
    if frag != alert.lower():
        fail(f"{alert} ({group}): runbook_url {runbook} doesn't end #{alert.lower()}")
        continue
    path, must_exist = local_file(base)
    if path is None:
        if must_exist:
            fail(f"{alert} ({group}): runbook {base!r} is neither an http(s) link nor a file in this repo")
        continue
    if path not in headings:
        headings[path] = anchors(path)
    if frag not in headings[path]:
        fail(f"{alert} ({group}): {path.relative_to(REPO)} has no heading \"### {alert}\"")

print(f"{count} alerts, dashboards {', '.join(sorted(uids))}; "
      f"runbooks checked here: {', '.join(str(p.relative_to(REPO)) for p in headings) or 'none'}")
obslib.done()
