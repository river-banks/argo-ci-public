"""Schema: everything the case renders is valid Kubernetes, checked by
kubeconform (strict: unknown fields fail) against the Kubernetes schemas and
the CRD catalog's (Argo, Cilium, Kyverno, External Secrets, the Prometheus
operator). A kind with no schema fails too.

The schemas are vendored in schemas/ (gzipped, pinned as in refresh.py) so the
check needs no network: downloads that stalled held the Check for its whole
timeout (issues #433, #435). A new kind or CRD version needs
`ARGO_CI_RENDER_HERE=1 run.sh refresh-schemas` once, with internet."""
import gzip
import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

vendored = Path(os.environ["RENDER_TEST_DIR"]) / "schemas"
run_dir = Path(os.environ.get("RENDER_CACHE", "/tmp/argo-ci-render-schemas"))
unpacked, passed = run_dir / "schemas", run_dir / "schema-passed"
passed.mkdir(parents=True, exist_ok=True)

# kubeconform reads plain JSON, so the vendored files are unpacked once per
# run, by rename, as the cases run side by side.
if not unpacked.exists():
    tmp = run_dir / f"schemas-{os.getpid()}"
    for gz in vendored.rglob("*.gz"):
        out = tmp / gz.relative_to(vendored).with_suffix("")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(gzip.decompress(gz.read_bytes()))
    try:
        os.rename(tmp, unpacked)
    except OSError:  # another case unpacked first
        pass
LOCATIONS = [f"{unpacked}/k8s/master-standalone-strict/{{{{.ResourceKind}}}}{{{{.KindSuffix}}}}.json",
             f"{unpacked}/crds/{{{{.Group}}}}/{{{{.ResourceKind}}}}_{{{{.ResourceAPIVersion}}}}.json"]

# Every case renders nearly the same documents (the Engine, plus a change or
# two), so a document that has passed once is not checked again in this run:
# its sha256 is kept under the run's cache folder.
docs = [d for d in re.split(r"(?m)^---\s*$", Path(os.environ["RENDERED"]).read_text()) if d.strip()]
keyed = {hashlib.sha256(d.encode()).hexdigest(): d for d in docs}
todo = {h: d for h, d in keyed.items() if not (passed / h).exists()}
if not todo:
    print(f"Summary: {len(keyed)} resources found, all already valid in this run")
    sys.exit(0)
work = run_dir / f"schema-{os.getpid()}.yaml"
work.write_text("---\n".join(todo.values()))
args = ["kubeconform", "-strict", "-summary"]
for location in LOCATIONS:
    args += ["-schema-location", location]
try:
    r = subprocess.run(args + [str(work)], capture_output=True, text=True, timeout=300)
finally:
    work.unlink()
out = r.stdout + r.stderr
if r.returncode == 0:
    for h in todo:
        (passed / h).touch()
for line in out.splitlines():
    print(line if line.startswith("Summary") else f"FAIL {line}")
if "could not find schema" in out:
    print("FAIL a kind has no vendored schema: run `ARGO_CI_RENDER_HERE=1 tests/argo_ci_render/run.sh refresh-schemas` with internet and commit tests/argo_ci_render/schemas")
sys.exit(0 if r.returncode == 0 else 1)
