# Sourced by a vm or sandbox check: installs the tools it names, pinned where
# the GitHub Actions job pinned them. In a vm check repo-ci has already
# installed bash, GNU coreutils, curl, jq, git and the Docker CLI. A sandbox
# check (docs/sandbox-lane.md) runs in its own image with sh, as a non-root
# user, and usually names no tool: it calls ci_wait_service.
#
#   . /ci-checks/tools.sh shellcheck python kubectl helm yq
#
# The image is Alpine (docker:28.5.1-cli), or a host's Debian golden VM image.
# Every download is checked against its sha256 before it is installed (kind:
# Go checks the module's sum).
#
# Tools that a job runs inside another image (ci_run, below) go in /ci/bin,
# which every container of the check can see. It is first on PATH here.
#
# Also defines, for the check to call:
#   ci_run IMAGE SCRIPT      run SCRIPT with bash in IMAGE, in /ci/src
#   ci_postgres IMAGE DB USER PASSWORD
#                            a throwaway PostgreSQL on 127.0.0.1:5432
#                            (ci_run, ci_postgres and ci_https_base: vm
#                            checks only)
#   ci_https_base DOCKERFILE ARG TAG
#                            a Debian base whose apt works on port 443
#   ci_kind_create NAME [FLAG...]
#                            kind create cluster; on failure, the node's
#                            kubelet log and an "ERROR:" line (vm checks)
#   ci_wait_service PORT [SECONDS]
#                            wait until a Service answers on 127.0.0.1:PORT
#                            (default 120 seconds); sandbox checks
#   ci_need_hosts HOST...    fail in seconds, naming every HOST the pod cannot
#                            reach on 443 (DNS or egress policy), instead of a
#                            test timing out minutes later. Any HTTP answer
#                            counts as reachable.
#   ci_shard_pick WEIGHTS NAME...
#                            a check with `# argo-ci shards: N` runs N times,
#                            each with CI_SHARD (1..N) and CI_SHARDS (N). This
#                            prints the NAMEs that shard runs, one per line,
#                            splitting them by the seconds recorded in the
#                            file WEIGHTS ("name seconds" per line; a name not
#                            in it counts as the median) so the shards finish
#                            together. Without CI_SHARDS it prints every NAME.
#   ci_trusted PATH...       make each PATH of the checkout (the current
#                            directory) the default branch's copy: a check
#                            with `# argo-ci fetch: <owner>/<repo>@<default
#                            branch>:trusted` gets that tree at /ci/trusted,
#                            and this copies each PATH from there over the PR's
#                            (removing the PR's when the default branch has
#                            none), so the PR's code is only data to the
#                            scanner and tests the check runs. See "Trusted
#                            Checks" in the Engine's README.

mkdir -p /ci/bin 2>/dev/null || true
export PATH="/ci/bin:$PATH"
# Where a tool goes: /usr/local/bin as root (a vm check), else /ci/bin (a
# sandbox check, non-root), which is first on PATH.
ci_dest=/usr/local/bin
[ -w "$ci_dest" ] || ci_dest=/ci/bin
# Packages by the image's own manager, as root: apk in Alpine, apt-get in
# Debian (a host's golden VM image). A sandbox check is not root: its image
# must already have what this would install.
ci_pkg() { # APK_PACKAGES APT_PACKAGES (each one word, space separated)
  local IFS=' ' # the check's own may not split on a space
  if [ "$(id -u)" -ne 0 ]; then
    echo "tools.sh: not root, so the check's image must have $1" >&2
    return 1
  elif command -v apk >/dev/null 2>&1; then
    # shellcheck disable=SC2086  # a list of packages
    apk add --no-cache -q $1 >/dev/null
  elif command -v apt-get >/dev/null 2>&1; then
    # The image build clears the apt lists, so refresh them first. TMPDIR: a
    # check's own is on the /ci share, where apt can't verify a signature
    # (see ci_run).
    # shellcheck disable=SC2086
    TMPDIR=/tmp apt-get update -qq >/dev/null &&
      TMPDIR=/tmp DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends $2 >/dev/null
  else
    echo "tools.sh: no supported package manager (apk or apt-get) to install $1" >&2
    return 1
  fi
}

# A command the check may lack, from its package.
ci_need() { # COMMAND APK_PACKAGES APT_PACKAGES
  command -v "$1" >/dev/null 2>&1 || ci_pkg "$2" "$3"
}

# A sandbox check's Services start in no set order beside it. TCP only: a
# port that takes connections, by bash's /dev/tcp, python3 or nc,
# whichever the image has.
ci_wait_service() { # PORT [SECONDS]
  ci_w=0
  until ci_port_open "$1"; do
    ci_w=$((ci_w + 2))
    if [ "$ci_w" -ge "${2:-120}" ]; then
      echo "tools.sh: no Service answered on 127.0.0.1:$1 in ${2:-120}s" >&2
      return 1
    fi
    sleep 2
  done
  echo "Service on 127.0.0.1:$1 answers"
}

ci_port_open() { # PORT
  if command -v bash >/dev/null 2>&1; then
    bash -c "exec 3<>/dev/tcp/127.0.0.1/$1" 2>/dev/null
  elif command -v python3 >/dev/null 2>&1; then
    python3 -c "import socket, sys; socket.create_connection(('127.0.0.1', int(sys.argv[1])), 2).close()" "$1" 2>/dev/null
  elif command -v nc >/dev/null 2>&1; then
    nc -z 127.0.0.1 "$1" 2>/dev/null
  else
    echo "tools.sh: ci_wait_service needs bash, python3 or nc in the check's image" >&2
    return 1
  fi
}

# A download that fails on the network or a 5xx (GitHub's release CDN answers
# 504 now and then) is retried, up to 8 tries over about four minutes. A file
# that downloads but fails its sha256 is never retried: the pin is wrong.
ci_fetch() { # URL SHA256 FILE
  command -v curl >/dev/null 2>&1 || ci_pkg curl "curl ca-certificates" || return 1
  ci_f=1
  while :; do
    if curl -fsSLo "$3" "$1"; then
      printf '%s  %s\n' "$2" "$3" | sha256sum -c - >/dev/null
      return $?
    fi
    [ "$ci_f" -lt 8 ] || return 1
    echo "tools.sh: download of $1 failed, try $ci_f of 8, retrying in $((ci_f * 10))s" >&2
    sleep $((ci_f * 10))
    ci_f=$((ci_f + 1))
  done
}

# A job's commands in the image its Actions job used (Debian or Ubuntu, with
# glibc), on the pod's network so ci_postgres and the like are on 127.0.0.1.
# /ci is the same folder inside, so the source is /ci/src and tools /ci/bin.
# Like GitHub's runner, the commands run as uid 1001, not root (some tests
# skip as root); pip then installs to ~/.local, which is on PATH.
# CI_APT="pkg ...": Debian or Ubuntu packages GitHub's runner has and the
# image doesn't (gawk, jq), installed first as root. apt is switched to
# HTTPS, since only port 443 is open.
ci_run() { # IMAGE SCRIPT
  printf 'set -euo pipefail\nexport PATH="/ci/bin:$HOME/.local/bin:$PATH"\n%s\n' "$2" > /ci/tmp/ci-run.sh
  # On a Pull Lane host the router rewrites "/ci/" to "/scratch/ci/" only after a
  # space, quote, = : or (. A redirect glued to the path (>/ci/...) and "-v /ci:/ci"
  # were left as /ci: the redirect failed ("/ci/tmp/ci-run.sh: No such file or
  # directory") and the mount was empty. So: a space before every path, and the
  # folder mounted at its own path, so the rewritten paths inside exist too.
  ci_root=$(dirname /ci/tmp)
  # The share may refuse chown (guest root is not the host user); mode bits then.
  chown -R 1001:1001 /ci/src /ci/home /ci/tmp 2>/dev/null || chmod -R a+rwX /ci/src /ci/home /ci/tmp
  if [ -n "${CI_APT:-}" ]; then
    # Only port 443 is open, so the VM has no NTP; a wrong clock makes every apt signature invalid.
    ci_now=$(date -u +%s); ci_hdr=$(curl -sI -m 15 https://archive.ubuntu.com/ubuntu/dists/noble/InRelease 2>/dev/null | grep -i "^date:" | head -n 1 | cut -d" " -f2- | tr -d "\r")
    # No header (the mirror did not answer): leave the clock. date -d "" means midnight today.
    ci_srv=""
    [ -z "$ci_hdr" ] || ci_srv=$(date -u -d "$ci_hdr" +%s 2>/dev/null || echo "")
    if [ -n "$ci_srv" ] && [ $((ci_srv - ci_now)) -gt 30 -o $((ci_now - ci_srv)) -gt 30 ]; then
      echo "tools.sh: VM clock $(date -u +%FT%TZ) is off from the mirror ($ci_hdr), setting it" >&2
      date -u -s "@$ci_srv" >/dev/null 2>&1 || echo "tools.sh: could not set the clock" >&2
    fi
  fi
  docker run --rm --network host -v "$ci_root:$ci_root" -w /ci/src \
    -e HOME=/ci/home -e TMPDIR=/ci/tmp -e CI=true -e USER=runner -e CI_APT="${CI_APT:-}" \
    "$1" bash -c '
      set -eu
      # Tests look the user and group up by id, as on the runner.
      getent group 1001 >/dev/null || groupadd -g 1001 runner
      getent passwd 1001 >/dev/null || useradd -u 1001 -g 1001 -d /ci/home -M -s /bin/bash runner
      if [ -n "$CI_APT" ]; then
        # apt gets the container disk as TMPDIR, not the job one: /ci/tmp is on the VM
        # scratch share, where a file the _apt user makes (gpgv splits each InRelease into
        # 0600 temp files) shows up owned by the host user, so gpgv cannot read it back and
        # every index fails with "At least one invalid signature was encountered".
        ci_job_tmpdir=$TMPDIR
        export TMPDIR=/tmp
        sed -i "s|http://|https://|g" /etc/apt/sources.list /etc/apt/sources.list.d/* 2>/dev/null || true
        # security.ubuntu.com is not reachable from the VM (the repository fails as a whole, and so
        # does apt-get update); archive.ubuntu.com carries the same -security pocket.
        sed -i "s|https://security.ubuntu.com/ubuntu|https://archive.ubuntu.com/ubuntu|g" /etc/apt/sources.list /etc/apt/sources.list.d/* 2>/dev/null || true
        # One unreachable source (nodesource, a mirror) fails the whole update, yet the packages come
        # from the sources that did load. So a failed update only warns; the install below fails
        # loudly if a package is really missing.
        # Each step on its own line: in "a && b" under set -e a failed update did not stop the
        # container, so a missing package (postgresql) only showed up later as a test error.
        for ci_try in 1 2 3; do apt-get -o Acquire::Retries=2 -o Acquire::https::Timeout=30 update > /ci/tmp/apt-update.log 2>&1 && break; [ "$ci_try" -lt 3 ] || { tail -n 30 /ci/tmp/apt-update.log >&2; echo "DIAG: clock $(date -u +%FT%TZ), mirror $(curl -sI -m 15 https://archive.ubuntu.com/ubuntu/dists/noble/InRelease 2>&1 | grep -i "^date:" | head -n 1 | tr -d "\r")" >&2; curl -s -m 20 -o /ci/tmp/ir https://archive.ubuntu.com/ubuntu/dists/noble/InRelease || true; echo "gpgv=$(command -v gpgv | wc -l) kr=$(ls -l /usr/share/keyrings/ubuntu-archive-keyring.gpg 2>&1 | cut -d" " -f5) sz=$(wc -c < /ci/tmp/ir 2>/dev/null) h=$(head -c 12 /ci/tmp/ir 2>/dev/null | tr -c "[:alnum:]-" "_") g=$(gpgv --keyring /usr/share/keyrings/ubuntu-archive-keyring.gpg /ci/tmp/ir 2>&1 | grep -iE "bad|can.t|no public|expired|error|unknown" | head -n 1 | cut -c1-40)" > /ci/tmp/apt-diag 2>&1; cat /ci/tmp/apt-diag >&2; ls /usr/share/keyrings 2>&1 | head -n 8 | tr "\n" " " >&2; echo "WARN: apt-get update failed 3 times, installing from the indexes that loaded: $(grep -E "^(E:|Err:)" /ci/tmp/apt-update.log | tail -n 1 | sed "s/^E: The repository //" | cut -c1-90)" >&2; break; }; sleep 10; done
        DEBIAN_FRONTEND=noninteractive apt-get install -y -qq $CI_APT > /ci/tmp/apt-install.log 2>&1 || { tail -n 30 /ci/tmp/apt-install.log >&2; echo "ERROR: apt [$(cat /ci/tmp/apt-diag 2>/dev/null)] $CI_APT: $(grep -E "^E:" /ci/tmp/apt-install.log | head -n 1 | sed "s/^E: //" | cut -c1-50); update: $(grep -E "^(E:|Err:)" /ci/tmp/apt-update.log | head -n 1 | sed "s/^E: //" | cut -c1-70)" >&2; exit 1; }
        for ci_pkg in $CI_APT; do
          dpkg -s "$ci_pkg" >/dev/null 2>&1 || { echo "ERROR: $ci_pkg is not installed after apt-get install" >&2; exit 1; }
        done
        export TMPDIR=$ci_job_tmpdir
      fi
      exec setpriv --reuid=1001 --regid=1001 --clear-groups bash /ci/tmp/ci-run.sh'
}

# A GitHub Actions "services: postgres" for the check, on 127.0.0.1:5432.
ci_postgres() { # IMAGE DB USER PASSWORD
  docker run -d --name ci-postgres -p 127.0.0.1:5432:5432 \
    -e POSTGRES_DB="$2" -e POSTGRES_USER="$3" -e POSTGRES_PASSWORD="$4" "$1" >/dev/null || return 1
  for _ in $(seq 60); do
    docker exec ci-postgres pg_isready -q -h 127.0.0.1 -U "$3" -d "$2" && return 0
    sleep 2
  done
  docker exec ci-postgres pg_isready -h 127.0.0.1 -U "$3" -d "$2"
}

# Only port 443 is open, and Debian bases fetch apt over HTTP. Build the
# Dockerfile's base (its ARG's default) once more with apt on HTTPS and a CA
# bundle to check it (apt still checks every package's signature), as TAG,
# for the build to take through --build-arg ARG=TAG. The rest of the build
# is the Dockerfile's own.
ci_https_base() { # DOCKERFILE ARG TAG
  local from
  from=$(sed -n "s/^ARG $2=//p" "$1")
  [ -n "$from" ] || { echo "no ARG $2 in $1" >&2; return 1; }
  mkdir -p "/ci/tmp/$3"
  cp /etc/ssl/certs/ca-certificates.crt "/ci/tmp/$3/"
  cat >"/ci/tmp/$3/Dockerfile" <<DOCKERFILE
FROM $from
COPY ca-certificates.crt /etc/ssl/certs/
RUN find /etc/apt -name '*.sources' -o -name '*.list' | xargs -r sed -i 's|http://|https://|g'
DOCKERFILE
  docker build -q -t "$3" "/ci/tmp/$3" >/dev/null
}

# kind create cluster, and when it fails, why. kind's own error names only
# the kubeadm command, and a VM check keeps no log once it ends, so this
# prints the node's kubelet log, its containers and the control plane's own
# logs, then one "ERROR:" line for the GitHub status, the likeliest cause
# first: a pod the kubelet couldn't start, then the last words of a control
# plane container that exited, then the kubelet's first fatal line or
# error. vm checks only.
ci_kind_create() { # NAME [KIND CREATE FLAG...]
  ci_node=$1-control-plane
  ci_k=$1
  shift
  kind create cluster --name "$ci_k" --retain "$@" && return 0
  if ! docker inspect "$ci_node" >/dev/null 2>&1; then
    echo "ERROR: kind node: no $ci_node container, so kind failed before kubeadm"
    return 1
  fi
  echo "--- kind node $ci_node: kubelet log, containers"
  docker exec "$ci_node" journalctl -u kubelet --no-pager -o cat > /ci/tmp/kubelet.log 2>&1 || true
  tail -n 40 /ci/tmp/kubelet.log
  docker exec "$ci_node" crictl ps -a 2>&1 || true
  ci_e=$(grep -m 1 -E '^E[0-9]{4} .*(RunPodSandbox|CreateContainer|StartContainer)' /ci/tmp/kubelet.log |
    sed 's/^[EF][0-9]* [0-9:.]* *[0-9]* [^]]*\] //') || true
  # Only a container that exited speaks for the status: a healthy etcd's
  # last line says nothing about an API server that died after it.
  for ci_c in kube-apiserver etcd; do
    ci_id=$(docker exec "$ci_node" crictl ps -a -q --name "$ci_c" 2>/dev/null | head -n 1) || true
    [ -n "$ci_id" ] || continue
    echo "--- $ci_c log"
    docker exec "$ci_node" crictl logs --tail 20 "$ci_id" >"/ci/tmp/$ci_c.log" 2>&1 || true
    cat "/ci/tmp/$ci_c.log"
    ci_x=$(docker exec "$ci_node" crictl ps -a -q --name "$ci_c" --state exited 2>/dev/null | head -n 1) || true
    [ -n "$ci_e" ] || [ -z "$ci_x" ] || ci_e=$(tail -n 1 "/ci/tmp/$ci_c.log" | sed "s/^/$ci_c: /")
  done
  [ -n "$ci_e" ] || ci_e=$({ grep -m 1 -E '^F[0-9]{4} ' /ci/tmp/kubelet.log || grep -m 1 -E '^E[0-9]{4} ' /ci/tmp/kubelet.log || true; } |
    sed 's/^[EF][0-9]* [0-9:.]* *[0-9]* [^]]*\] //')
  echo "ERROR: kind node: ${ci_e:-kubelet logged no error}"
  return 1
}

ci_tool() {
  case "$1" in
    # 0.9.0 is the version on GitHub's ubuntu-24.04 runners, so the same
    # files pass or fail as they did on Actions.
    # unxz: Debian's tar needs xz-utils for -J; Alpine's busybox has both.
    shellcheck)
      ci_need unxz xz xz-utils &&
        ci_fetch https://github.com/koalaman/shellcheck/releases/download/v0.9.0/shellcheck-v0.9.0.linux.x86_64.tar.xz \
        700324c6dd0ebea0117591c6cc9d7350d9c7c5c287acbad7630fa17b1d4d9e2f /tmp/shellcheck.tar.xz &&
        tar -xJf /tmp/shellcheck.tar.xz -C /tmp &&
        install -m 0755 /tmp/shellcheck-v0.9.0/shellcheck "$ci_dest/shellcheck" ;;
    # Alpine 3.22's python3 is 3.12, the version the Actions jobs set up. As
    # root, pip too: the Debian golden image ships python3 without it.
    python)
      { ci_need python3 "python3 py3-pip" "python3 python3-pip" &&
        { [ "$(id -u)" -ne 0 ] || python3 -m pip --version >/dev/null 2>&1 ||
          ci_pkg "python3 py3-pip" "python3 python3-pip"; }; } &&
        export PIP_BREAK_SYSTEM_PACKAGES=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore ;;
    kubectl)
      ci_fetch https://dl.k8s.io/release/v1.32.0/bin/linux/amd64/kubectl \
        646d58f6d98ee670a71d9cdffbf6625aeea2849d567f214bc43a35f8ccb7bf70 /tmp/kubectl &&
        install -m 0755 /tmp/kubectl "$ci_dest/kubectl" ;;
    helm)
      ci_fetch https://get.helm.sh/helm-v3.19.0-linux-amd64.tar.gz \
        a7f81ce08007091b86d8bd696eb4d86b8d0f2e1b9f6c714be62f82f96a594496 /tmp/helm.tgz &&
        tar -xzf /tmp/helm.tgz -C /tmp linux-amd64/helm &&
        install -m 0755 /tmp/linux-amd64/helm "$ci_dest/helm" ;;
    yq)
      ci_fetch https://github.com/mikefarah/yq/releases/download/v4.47.2/yq_linux_amd64 \
        1bb99e1019e23de33c7e6afc23e93dad72aad6cf2cb03c797f068ea79814ddb0 /tmp/yq &&
        install -m 0755 /tmp/yq "$ci_dest/yq" ;;
    # Static uv and uvx, from the musllinux wheel on PyPI.
    uv)
      ci_need unzip unzip unzip &&
        ci_fetch https://files.pythonhosted.org/packages/19/5a/b57c401bf3032a382b745396a6fbb5a09f77b9f31e7d6217c7e320cf3148/uv-0.13.0-py3-none-musllinux_1_1_x86_64.whl \
        5cb956988442f5b1ca281344818a6b9fa296a799d7024cc53ae571d464150ca2 /tmp/uv.whl &&
        unzip -o -q -j /tmp/uv.whl uv-0.13.0.data/scripts/uv uv-0.13.0.data/scripts/uvx -d /ci/bin &&
        chmod 0755 /ci/bin/uv /ci/bin/uvx ;;
    # Built from the tagged module; Go checks it against sum.golang.org.
    # v0.26.0 is helm/kind-action@v1.12.0's default: Kubernetes 1.32.0,
    # matching kubectl above. kind v0.33.0's 1.37 kubeadm gives the API
    # server one minute to answer, which a cluster in the VM misses.
    kind)
      docker run --rm -v /ci/bin:/out -e GOBIN=/out -e CGO_ENABLED=0 \
        golang:1.25-bookworm@sha256:3b4a11519ad929d1e1d261a12cff056f0c85b735253d7d861346b9c6f8b36437 \
        go install sigs.k8s.io/kind@v0.26.0 >/dev/null ;;
    crane)
      ci_fetch https://github.com/google/go-containerregistry/releases/download/v0.20.6/go-containerregistry_Linux_x86_64.tar.gz \
        c1d593d01551f2c9a3df5ca0a0be4385a839bd9b86d4a76e18d7b17d16559127 /tmp/crane.tgz &&
        tar -xzf /tmp/crane.tgz -C /tmp crane &&
        install -m 0755 /tmp/crane "$ci_dest/crane" ;;
    psql)
      ci_need psql postgresql-client postgresql-client ;;
    # glibc build: for ci_run images (Debian, Ubuntu), not this Alpine shell.
    lychee)
      ci_fetch https://github.com/lycheeverse/lychee/releases/download/lychee-v0.24.2/lychee-x86_64-unknown-linux-gnu.tar.gz \
        1f4e0ef7f6554a6ed33dd7ac144fb2e1bbed98598e7af973042fc5cd43951c9a /tmp/lychee.tgz &&
        tar -xzf /tmp/lychee.tgz -C /tmp lychee-x86_64-unknown-linux-gnu/lychee &&
        install -m 0755 /tmp/lychee-x86_64-unknown-linux-gnu/lychee /ci/bin/lychee ;;
    # The source arrives as an archive with no .git. Some checks ask git for
    # the file list or run git in their tests: give them a one-commit repo.
    # A source pull-host-1 fetched itself is already a repo: leave it as it is (an
    # empty "source" commit on a clean checkout would exit 1).
    git-repo)
      [ -e /ci/src/.git ] && return 0
      ci_need git git git &&
        git -C /ci/src init -q &&
        git -C /ci/src add -A &&
        git -C /ci/src -c user.name=argo-ci -c user.email=argo-ci@localhost commit -qm source ;;
    *)
      echo "tools.sh: unknown tool $1" >&2
      return 1 ;;
  esac
}

for ci_t in "$@"; do
  ci_tool "$ci_t" || { echo "tools.sh: could not install $ci_t" >&2; exit 1; }
done
unset ci_t

ci_need_hosts() { # HOST...
  local h blocked=""
  for h in "$@"; do
    curl -sS -o /dev/null -m 10 --retry 2 --retry-all-errors --retry-delay 2 "https://$h/" 2>/dev/null \
      || [ $? -eq 22 ] \
      || blocked="$blocked $h"
  done
  [ -z "$blocked" ] || {
    echo "ci_need_hosts: cannot reach$blocked on 443; the egress allowlist or DNS is missing it" >&2
    return 1
  }
}

# Longest-processing-time split: heaviest name first, onto the shard with the
# least work so far (ties: the lowest shard). The same on every shard, so each
# name lands on exactly one of them.
ci_shard_pick() { # WEIGHTS NAME...
  local weights=$1
  shift
  local n=${CI_SHARDS:-1} i=${CI_SHARD:-1}
  case "$n$i" in *[!0-9]*) echo "ci_shard_pick: CI_SHARD and CI_SHARDS must be numbers" >&2; return 1 ;; esac
  if [ "$n" -le 1 ]; then
    printf '%s\n' "$@"
    return 0
  fi
  [ "$i" -ge 1 ] && [ "$i" -le "$n" ] || { echo "ci_shard_pick: CI_SHARD $i is not in 1..$n" >&2; return 1; }
  { [ -f "$weights" ] && cat "$weights"; printf '@names\n'; printf '%s\n' "$@"; } | awk -v n="$n" -v me="$i" '
    /^@names$/ { names = 1; next }
    !names { if (NF >= 2 && $1 !~ /^#/ && $2 ~ /^[0-9]+$/) w[$1] = $2; next }
    NF { name[++k] = $1 }
    END {
      # the median of the known seconds stands in for a name with none
      c = 0
      for (x in w) v[++c] = w[x]
      for (a = 2; a <= c; a++) { t = v[a]; b = a - 1; while (b >= 1 && v[b] > t) { v[b + 1] = v[b]; b-- } v[b + 1] = t }
      med = c ? v[int((c + 1) / 2)] : 1
      for (a = 1; a <= k; a++) sec[name[a]] = (name[a] in w) ? w[name[a]] : med
      # heaviest first, ties by name
      for (a = 2; a <= k; a++) { t = name[a]; b = a - 1
        while (b >= 1 && (sec[name[b]] < sec[t] || (sec[name[b]] == sec[t] && name[b] > t))) { name[b + 1] = name[b]; b-- }
        name[b + 1] = t }
      for (s = 1; s <= n; s++) load[s] = 0
      for (a = 1; a <= k; a++) {
        best = 1
        for (s = 2; s <= n; s++) if (load[s] < load[best]) best = s
        load[best] += sec[name[a]]
        if (best == me) pick[++m] = name[a]
      }
      for (a = 1; a <= m; a++) print pick[a]
    }'
}

# Where main's tree comes from, in order: /ci/trusted, from a fetch line (the
# VM Lane and the cluster's Sandbox Lane hand the download a token in a Secret);
# else the checkout's own history (a run-on Check with `# argo-ci history:
# full`; a fetch line there would mint a download link the Argo UI shows):
# CI_BASE_SHA, the base a PR into the default branch sits on, else, on a push
# to the default branch, the tested commit, if the runner's clone shows it on
# the default branch (refs/remotes/origin/<default>). Anything else (a PR into
# another branch, a PR head tested without its base) fails.
# Nothing found fails the check rather than run the PR's copy.
# The PR's checkout may hold symlinks, so each PATH is refused when it or a
# folder above it is one: a copy through it could land outside the checkout,
# or leave the PR's file where the check reads.
ci_trusted() { # PATH...
  local t p d base tar dref
  t=${CI_TRUSTED:-}
  [ -n "$t" ] || t=/ci/trusted
  base=''
  if [ ! -d "$t" ]; then
    if [ -d .git ] && command -v git >/dev/null 2>&1; then
      git config --global --add safe.directory "$PWD" 2>/dev/null || true
      base=${CI_BASE_SHA:-}
      if [ -z "$base" ]; then
        # No CI_BASE_SHA: trusted only when HEAD is on the default branch as
        # the runner's clone fetched it (refs/remotes/origin/<default>), never
        # by HEAD's own shape: pull-host-1's direct route tests a PR's head itself,
        # and gives no CI_BASE_SHA when one of that head's PRs is into another
        # branch, so a PR head of one parent, or a merge with any message,
        # would pass for a push to main.
        dref=$(git symbolic-ref -q refs/remotes/origin/HEAD 2>/dev/null) || dref=''
        for dref in $dref refs/remotes/origin/main refs/remotes/origin/master; do
          git rev-parse -q --verify "$dref^{commit}" >/dev/null 2>&1 && break
          dref=''
        done
        if [ -n "$dref" ] && git merge-base --is-ancestor HEAD "$dref" 2>/dev/null; then
          base=$(git rev-parse -q --verify HEAD) || base=''
        else
          echo "ci_trusted: no CI_BASE_SHA and HEAD is not on the default branch (${dref:-no refs/remotes/origin/<default> in this checkout: the runner fetched no default branch, see the Engine README, Trusted Checks}), so there is no trusted base to read: a PR into another branch, or a PR head tested without its base" >&2
          return 1
        fi
      fi
      if [ -z "$base" ] || ! git cat-file -e "$base^{commit}" 2>/dev/null; then
        echo "ci_trusted: the base commit ${base:-(none)} is not in this checkout's history; the check needs '# argo-ci history: full'" >&2
        return 1
      fi
      echo "ci_trusted: main's copies from $base"
    else
      echo "ci_trusted: no trusted tree at $t and no git history here; the check needs a fetch line naming its repo's default branch into trusted, or '# argo-ci history: full' on a run-on lane" >&2
      return 1
    fi
  fi
  [ "$#" -gt 0 ] || { echo "ci_trusted: name at least one path" >&2; return 1; }
  tar=''
  if [ -n "$base" ]; then tar=$(mktemp) || return 1; fi
  for p in "$@"; do
    case "/$p/" in
      //* | */../* | */./* | *//*) echo "ci_trusted: $p is not a plain path in the repo" >&2; return 1 ;;
    esac
    d=$p
    while :; do
      if [ -L "$d" ]; then
        echo "ci_trusted: $d is a symlink in the checkout; refusing to copy $p over it" >&2
        return 1
      fi
      case "$d" in */*) d=${d%/*} ;; *) break ;; esac
    done
    rm -rf "./$p" || return 1
    if [ -n "$base" ]; then
      if git cat-file -e "$base:$p" 2>/dev/null; then
        # Through a file, not a pipe: a pipe's status is tar's, and tar can
        # pass on part of an archive git failed to finish.
        git archive --format=tar -o "$tar" "$base" -- "$p" && tar -xf "$tar" || { rm -f "$tar"; return 1; }
        rm -f "$tar"
        echo "ci_trusted: $p from the default branch"
      else
        echo "ci_trusted: $p is not on the default branch, so the PR's copy is removed"
      fi
    elif [ -e "$t/$p" ] || [ -L "$t/$p" ]; then
      case "$p" in */*) mkdir -p "./${p%/*}" || return 1 ;; esac
      cp -a "$t/$p" "./$p" || return 1
      echo "ci_trusted: $p from the default branch"
    else
      echo "ci_trusted: $p is not on the default branch, so the PR's copy is removed"
    fi
  done
  [ -z "$tar" ] || rm -f "$tar"
}
