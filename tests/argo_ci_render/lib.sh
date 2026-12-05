# shellcheck shell=bash
# Sourced by run.sh (and by an Install's own diff script). tools_start starts one container
# with Python, PyYAML, kustomize, kubeconform and promtool, every one pinned and
# checked against its sha256, plus Alpine's bash, and sets $container; the container goes when
# the calling script exits. Needs Docker (and the internet, for the
# downloads; the schemas are vendored). Never touches a cluster.
#
#   tools_start -v "$repo:/repo:ro"     # extra docker run flags
#   docker exec "$container" kustomize build /repo/...
#
# tools_here installs the same pinned tools for this shell instead, with no
# Docker: PyYAML with the python3 on PATH (pip --user), the binaries in a
# folder under $TMPDIR put first on PATH. For a place with no Docker, such as
# the Sandbox Lane, whose Check image is a pinned Python 3.12.

PYTHON=python:3.12-alpine@sha256:1b668429b3511ab407d8e00648891631b0b1a4d7e15e3ca70f38ab5b91ad4ab4
PYYAML=PyYAML==6.0.2
# kustomize is the renderer Argo CD runs on these folders (5.7 is what Argo
# CD 3.x bundles). Move both pins on purpose, with their sums.
KUSTOMIZE_URL=https://github.com/kubernetes-sigs/kustomize/releases/download/kustomize%2Fv5.7.1/kustomize_v5.7.1_linux_amd64.tar.gz
KUSTOMIZE_SHA=ea375e7372f9aa029129d4b2d16c66b7750b7f1213c4f66f910d981c895818d8
KUBECONFORM_URL=https://github.com/yannh/kubeconform/releases/download/v0.7.0/kubeconform-linux-amd64.tar.gz
KUBECONFORM_SHA=c31518ddd122663b3f3aa874cfe8178cb0988de944f29c74a0b9260920d115d3
# promtool, for the alerts rule (promtool check/test rules).
PROMTOOL_URL=https://github.com/prometheus/prometheus/releases/download/v3.5.0/prometheus-3.5.0.linux-amd64.tar.gz
PROMTOOL_SHA=e811827af26d822afb09a4f28314f61b618b12cff5369835a67f674d8b46f39a

tools_start() {
  container=$(docker run -d --rm "$@" --entrypoint sleep "$PYTHON" 3600)
  # shellcheck disable=SC2064 # $container is meant to be expanded now
  trap "docker rm -f '$container' >/dev/null 2>&1 || true" EXIT
  # bash, for the scripts-parse rule (bash -n on the Checks' scripts).
  docker exec "$container" apk add -q --no-cache bash
  docker exec "$container" pip install -q --disable-pip-version-check --root-user-action=ignore "$PYYAML"
  docker exec -i "$container" python - /usr/local/bin "${TOOLS[@]}" <<<"$TOOLS_PY"
  docker exec "$container" chmod 0755 /usr/local/bin/kustomize /usr/local/bin/kubeconform /usr/local/bin/promtool
}

tools_here() {
  local bin="${TMPDIR:-/tmp}/argo-ci-render-bin"
  mkdir -p "$bin"
  python3 -m pip install -q --user --disable-pip-version-check "$PYYAML"
  python3 - "$bin" "${TOOLS[@]}" <<<"$TOOLS_PY"
  chmod 0755 "$bin/kustomize" "$bin/kubeconform" "$bin/promtool"
  export PATH="$bin:$PATH"
}

# URL, sha256 and member of each tool's tarball, for TOOLS_PY.
TOOLS=("$KUSTOMIZE_URL" "$KUSTOMIZE_SHA" kustomize
  "$KUBECONFORM_URL" "$KUBECONFORM_SHA" kubeconform
  "$PROMTOOL_URL" "$PROMTOOL_SHA" prometheus-3.5.0.linux-amd64/promtool)
# Downloads each tool into the folder named by its first argument. A download
# that fails on a network error or a 5xx (GitHub's release CDN answers 504 now
# and then) is retried with a growing wait, and a tarball that passed its
# sha256 is kept in a cache folder, so a re-run, or the next tool after a bad
# one, doesn't fetch it again. A tarball that fails its sha256 is never
# retried, cached or used.
TOOLS_PY=$(cat <<'PY'
import hashlib, io, os, sys, tarfile, time, urllib.error, urllib.request
out_dir, args = sys.argv[1], sys.argv[2:]
cache = os.path.join(os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache"), "argo-ci-render")
attempts = int(os.environ.get("ARGO_CI_RENDER_ATTEMPTS", "8"))

def fetch(url):
    for n in range(1, attempts + 1):
        try:
            return urllib.request.urlopen(url, timeout=120).read()
        except urllib.error.HTTPError as e:
            if e.code < 500 and e.code != 429:
                sys.exit(f"{url}: HTTP {e.code}")
            err = f"HTTP {e.code}"
        except (urllib.error.URLError, OSError) as e:
            err = str(e)
        if n == attempts:
            sys.exit(f"{url}: gave up after {attempts} attempts, last error: {err}")
        wait = min(5 * 2 ** (n - 1), 60)
        print(f"{url}: {err}, attempt {n} of {attempts}, retrying in {wait}s", file=sys.stderr, flush=True)
        time.sleep(wait)

for url, sha, name in zip(args[0::3], args[1::3], args[2::3]):
    cached = os.path.join(cache, sha)
    data = None
    try:
        with open(cached, "rb") as f:
            data = f.read()
        if hashlib.sha256(data).hexdigest() != sha:
            data = None
    except OSError:
        pass
    source = "cache"
    if data is None:
        source = url.rsplit("/", 2)[-2]
        data = fetch(url)
        if hashlib.sha256(data).hexdigest() != sha:
            sys.exit(f"{url}: sha256 does not match the pin")
        try:
            os.makedirs(cache, exist_ok=True)
            with open(cached + ".part", "wb") as f:
                f.write(data)
            os.replace(cached + ".part", cached)
        except OSError:
            pass  # a cache that can't be written is only slower
    with tarfile.open(fileobj=io.BytesIO(data)) as tar:
        member = tar.getmember(name)
        with open(f"{out_dir}/{name.rsplit('/', 1)[-1]}", "wb") as out:
            out.write(tar.extractfile(member).read())
    print(f"{name.rsplit('/', 1)[-1]}: {source}, sha256 ok")
PY
)
