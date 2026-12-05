"""Refreshes the vendored schemas that rules/schema.py checks against, so the
render test needs no network. Run it where there is internet, after adding a
kind (or a CRD version) to anything the render test renders, and commit the
result:

  ARGO_CI_RENDER_HERE=1 tests/argo_ci_render/run.sh refresh-schemas

It renders every case, runs kubeconform on all of them with a local mirror as
its only schema location, and the mirror fetches each schema kubeconform asks
for from the pinned upstream, minifies it and keeps it here as <name>.json.gz.
"""
import gzip
import json
import os
import subprocess
import sys
import tempfile
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
import harness  # noqa: E402

sys.path.insert(0, str(HERE.parent / "rules"))
UPSTREAM = {
    "k8s": "https://raw.githubusercontent.com/yannh/kubernetes-json-schema/master/",
    "crds": "https://raw.githubusercontent.com/datreeio/CRDs-catalog/f1e7f6bc0537bf0622ffe6e47dbaa85914fabbec/",
}
# Where kubeconform looks, relative to the mirror's root (and to this folder).
TEMPLATES = {
    "k8s": "k8s/master-standalone-strict/{{.ResourceKind}}{{.KindSuffix}}.json",
    "crds": "crds/{{.Group}}/{{.ResourceKind}}_{{.ResourceAPIVersion}}.json",
}


class Mirror(BaseHTTPRequestHandler):
    def do_GET(self):
        kind, _, rest = self.path.lstrip("/").partition("/")
        try:
            with urllib.request.urlopen(UPSTREAM[kind] + rest, timeout=60) as r:
                data = r.read()
        except Exception:
            self.send_response(404)
            self.end_headers()
            return
        out = HERE / kind / (rest + ".gz")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(gzip.compress(json.dumps(json.loads(data), separators=(",", ":"), sort_keys=True).encode(), mtime=0))
        self.send_response(200)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def main():
    server = ThreadingHTTPServer(("127.0.0.1", 0), Mirror)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_port}/"
    for kind in TEMPLATES:
        for old in (HERE / kind).rglob("*.gz") if (HERE / kind).exists() else []:
            old.unlink()
    with tempfile.TemporaryDirectory() as tmp:
        files = []
        for case in harness.good_cases() + harness.bad_cases():
            out = Path(tmp) / (case.name.replace("/", "_") + ".yaml")
            if harness.render(case, out)[0]:
                files.append(str(out))
        args = ["kubeconform", "-strict", "-summary"]
        for template in TEMPLATES.values():
            args += ["-schema-location", base + template]
        r = subprocess.run(args + files, capture_output=True, text=True, env=dict(os.environ, NO_PROXY="127.0.0.1"))
    # bad cases are meant to be invalid; what matters is that every kind found a schema
    missing = sorted({l.split(" failed validation: ")[0].split(" - ")[-1] for l in (r.stdout + r.stderr).splitlines()
                      if "could not find schema" in l})
    print(r.stdout.splitlines()[-1] if r.stdout.strip() else r.stderr)
    if missing:
        sys.exit(f"no schema upstream for: {', '.join(missing)}")
    print(f"{len(list(HERE.rglob('*.gz')))} schemas in {HERE}")


main()
