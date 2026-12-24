"""A pod's fixed paths and the Kubernetes API address, moved to where an
ordinary user can have them.

The Engine's scripts read their mounts at fixed paths (/github-app,
/ci-checks, ...), write to /tmp, and talk to https://kubernetes.default.svc.
A Box is a temp folder that holds all of those, plus fakes served on free
localhost ports. point() rewrites a script to look there, and run() runs it,
so a test needs no root, no Docker, no port 443 and no /etc/hosts entry, and
two test files can run side by side.

The one copy of this: test_poller.py and test_janitor.py here, and the
properties in tests/argo_ci_properties that drive the same scripts, use it."""
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

import fakes

API = 'https://kubernetes.default.svc'
SA = '/var/run/secrets/kubernetes.io/serviceaccount'


def shell():
    """The pods run stock Alpine: busybox ash where it is installed, else sh
    (which is that same ash in the Alpine test container)."""
    return ['busybox', 'ash'] if shutil.which('busybox') else ['sh']


class Box:
    def __init__(self, name, mounts):
        """MOUNTS: the pod's mount paths that the scripts read. Only these
        move: janitor.sh, which mounts no /ci-limits, matches a lock's name
        that has "/ci-limits/" in it."""
        self.root = Path(tempfile.mkdtemp(prefix=f'{name}-'))
        self.sa, self.tmp, self.bin = (self.root / d for d in ('sa', 'tmp', 'bin'))
        for d in (self.sa, self.tmp, self.bin):
            d.mkdir()
        self.servers = []
        self.moves = {SA: str(self.sa), '/tmp/': f'{self.tmp}/', **{m: f'{self.root}{m}' for m in mounts}}
        subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                        '-keyout', str(self.root / 'kube.key'), '-out', str(self.sa / 'ca.crt'),
                        '-subj', '/CN=localhost', '-addext', 'subjectAltName=DNS:localhost,IP:127.0.0.1'],
                       check=True, capture_output=True)
        self.account('argo-ci')

    def account(self, namespace):
        """The pod's service account, in this namespace."""
        (self.sa / 'namespace').write_text(namespace)
        (self.sa / 'token').write_text(fakes.SA_TOKEN)

    def serve(self, handler):
        """Serve a fake on a free port. Returns the port."""
        return self._serve(handler)

    def serve_kube(self, handler):
        """Serve the fake Kubernetes, which the scripts then find at API."""
        port = self._serve(handler, str(self.sa / 'ca.crt'), str(self.root / 'kube.key'))
        self.moves[API] = f'https://localhost:{port}'

    def _serve(self, *args):
        server = fakes.serve(args[0], 0, *args[1:])
        self.servers.append(server)
        return server.server_address[1]

    def point(self, text):
        """TEXT with the pod's paths and API address moved here. One pass, so
        a path already moved is never moved again (the Box is under /tmp)."""
        # Not inside a longer path or name; after "-" too, as in ${X:-/tmp/y}.
        pattern = '|'.join(r'(?<![\w.}/])' + re.escape(k) + (r'(?![\w-])' if k[-1].isalnum() else '') for k in self.moves)
        return re.sub(pattern, lambda m: self.moves[m[0]], text)

    def path(self, pod_path):
        """Where a path of the pod's is here."""
        moved = self.point(str(pod_path))
        assert moved != str(pod_path), f'{pod_path} is not in the Box'
        return Path(moved)

    def fake_sleep(self, only=None):
        """Make `sleep` return at once in every script run from here on. ONLY:
        just a `sleep` of this many seconds; any other still waits."""
        real = f'[ "$1" = {only} ] || exec /bin/sleep "$@"\n' if only else ''
        (self.bin / 'sleep').write_text(f'#!/bin/sh\n{real}exit 0\n')
        (self.bin / 'sleep').chmod(0o755)

    def env(self, **more):
        """What a script gets: nothing of this shell's but PATH."""
        return {'PATH': f'{self.bin}:{os.environ["PATH"]}', 'HOME': str(self.root), 'TMPDIR': str(self.tmp), **more}

    def run(self, source, timeout=600, **env):
        """Run a pod's script, its install line left out: the tools are here."""
        source = self.point(re.sub(r'^.*\bapk add\b.*$', ':', source, flags=re.M))
        if (self.bin / 'sleep').exists():
            # Some builds of busybox ash (Debian's and Ubuntu's) run their own
            # sleep, even through `env`, and never look on PATH: name the file.
            source = f'sleep() {{ {self.bin}/sleep "$@"; }}\n' + source
        return subprocess.run(shell(), input=source, text=True, capture_output=True, timeout=timeout,
                              env=self.env(**env))

    def close(self):
        """Stop the fakes and leave nothing behind: the folder holds a fake
        token and keys."""
        for s in self.servers:
            s.shutdown()
            s.server_close()
        shutil.rmtree(self.root, ignore_errors=True)
