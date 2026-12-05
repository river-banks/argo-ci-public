#!/usr/bin/env bash
# The CI App wizard's test (engine/setup/github-app.sh).
# Runs the wizard end to end, answered by drive.py, against a fake GitHub
# (fake_github.py), a throwaway k3s for the plain-Secret Install
# (tests/argo_ci_render/samples/plain-secret) and a throwaway OpenBao for
# platform's Overlay and its store command. cases.sh says what is checked.
# Needs only Docker (and the internet, for the tools container's packages);
# never touches GitHub, a live cluster or a live secret store.
#
#   tests/argo_ci_setup/run.sh
#
# Images are pinned by digest. Where a registry can't be reached, point
# ARGO_CI_SETUP_<NAME>_IMAGE at a mirror of the same digest.
set -euo pipefail

here=$(cd "$(dirname "$0")" && pwd)
repo=$(cd "$here/../.." && pwd)
run=argo-ci-setup-$$
# The tools container: Ubuntu 24.04, whose packages hold every tool the
# wizard and its test need (bash, curl, jq, openssl, Python with PyYAML).
TOOLS=${ARGO_CI_SETUP_TOOLS_IMAGE:-ubuntu:24.04@sha256:534baea6a22c03a63003dbc8dbe78fe34bc0d7e595d9a9dc9834884ff530eb55}
K3S=${ARGO_CI_SETUP_K3S_IMAGE:-rancher/k3s:v1.32.9-k3s1@sha256:af1f66e58580ea4027eeef9a65ef95cc29554ff96c8eddb4fc1267c71fe15328}
OPENBAO=${ARGO_CI_SETUP_OPENBAO_IMAGE:-registry.example.internal/docker-hub-cache/openbao/openbao:2.7.1@sha256:6d2b93856e3fcf7b18ad855a0b51eaba474dc8b79cf554379ea32034797d2acf}

tmp=$(mktemp -d)
cleanup() {
  rm -rf "$tmp"
  docker rm -f "$run-tools" "$run-k3s" "$run-bao" >/dev/null 2>&1 || true
  docker network rm "$run" >/dev/null 2>&1 || true
}
trap cleanup EXIT

# shellcheck source=tests/openbao_e2e/base.sh
source "$repo/tests/openbao_e2e/base.sh"

ip_of() { docker inspect -f "{{(index .NetworkSettings.Networks \"$run\").IPAddress}}" "$1"; }

echo "== start k3s, OpenBao and the tools container"
# OpenBao comes from the registry's Docker Hub cache, or from Docker Hub by the same
# digest when the registry can't serve it (platform#1152): see base.sh.
OPENBAO=$(pull_or_hub "$OPENBAO")
docker network create "$run" >/dev/null
# No pods run in this k3s: the wizard needs only its API server.
# shellcheck disable=SC2016 # "$@" is for the container's shell
docker run -d --name "$run-k3s" --network "$run" --privileged --entrypoint /bin/sh "$K3S" \
  -c '[ -e /dev/kmsg ] || mknod /dev/kmsg c 1 11; exec /bin/k3s "$@"' k3s server \
  --disable traefik,metrics-server,local-storage,servicelb,coredns --snapshotter=native >/dev/null
BAO_TOKEN=$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')
docker run -d --name "$run-bao" --network "$run" --cap-add IPC_LOCK "$OPENBAO" \
  server -dev -dev-root-token-id="$BAO_TOKEN" -dev-listen-address=0.0.0.0:8200 >/dev/null
docker run -d --name "$run-tools" --network "$run" -v "$repo:/repo:ro" --entrypoint sleep "$TOOLS" 3600 >/dev/null
# In an Argo CI VM only port 443 is open, and Ubuntu's apt starts on plain HTTP
# with no CA bundle. So where this machine has a bundle, give it to the
# container and switch apt to HTTPS (security.ubuntu.com isn't reachable from
# the VM, archive.ubuntu.com carries the same pocket). Elsewhere, apt runs as is.
if [ -r /etc/ssl/certs/ca-certificates.crt ]; then
  docker exec "$run-tools" mkdir -p /etc/ssl/certs
  docker cp -q /etc/ssl/certs/ca-certificates.crt "$run-tools:/etc/ssl/certs/ca-certificates.crt"
  docker exec "$run-tools" sh -c 'sed -i "s|http://|https://|g; s|https://security.ubuntu.com/ubuntu|https://archive.ubuntu.com/ubuntu|g" \
    /etc/apt/sources.list.d/ubuntu.sources'
fi
docker exec -e DEBIAN_FRONTEND=noninteractive "$run-tools" sh -c 'apt-get -o Acquire::Retries=3 update -qq &&
  apt-get -o Acquire::Retries=3 install -qq -y --no-install-recommends ca-certificates curl jq openssl python3 python3-yaml >/dev/null'
# kubectl and the Vault CLI are the ones in the k3s and OpenBao images.
docker cp -q "$run-k3s:/bin/k3s" "$tmp/k3s"
docker cp -q "$tmp/k3s" "$run-tools:/usr/local/bin/k3s"
docker cp -qL "$run-bao:/usr/bin/bao" "$tmp/vault"
docker cp -q "$tmp/vault" "$run-tools:/usr/local/bin/vault"
docker exec "$run-tools" ln -s k3s /usr/local/bin/kubectl

k3s_ip=$(ip_of "$run-k3s")
for _ in $(seq 120); do
  docker exec "$run-k3s" kubectl get --raw /readyz >/dev/null 2>&1 && break
  sleep 1
done
docker exec "$run-k3s" cat /etc/rancher/k3s/k3s.yaml | sed "s#https://127.0.0.1:6443#https://$k3s_ip:6443#" |
  docker exec -i "$run-tools" sh -c 'mkdir -p /test && cat >/test/kubeconfig'

echo "== the cases"
docker exec -e KUBECONFIG=/test/kubeconfig -e VAULT_ADDR="http://$(ip_of "$run-bao"):8200" \
  -e TEST_BAO_TOKEN="$BAO_TOKEN" "$run-tools" bash /repo/tests/argo_ci_setup/cases.sh
