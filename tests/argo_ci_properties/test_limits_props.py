"""Properties of what the Engine's containers are held to: a Go program's
own limits (GOMEMLIMIT, GOMAXPROCS) against the container's.

Each property names the bug it would have caught (tests/bugs.tsv); the ledger runs
it on the code from just before that bug's fix and expects it to fail."""
import math
import re
import unittest

from hypothesis import given, strategies as st

import props

GIB = 1 << 30
# Kubernetes quantities (binary and decimal suffixes) and Go's GOMEMLIMIT
# (runtime/debug: a byte count with an optional B, KiB, MiB, GiB or TiB).
K8S_UNITS = {'': 1, 'Ki': 1 << 10, 'Mi': 1 << 20, 'Gi': 1 << 30, 'Ti': 1 << 40,
             'k': 10 ** 3, 'M': 10 ** 6, 'G': 10 ** 9, 'T': 10 ** 12}
GO_UNITS = {'': 1, 'B': 1, 'KiB': 1 << 10, 'MiB': 1 << 20, 'GiB': 1 << 30, 'TiB': 1 << 40}


def k8s_bytes(q):
    m = re.fullmatch(r'(\d+(?:\.\d+)?)([KMGT]i|[kMGT])?', str(q).strip())
    if not m:
        raise ValueError(f'not a memory quantity: {q!r}')
    return int(float(m.group(1)) * K8S_UNITS[m.group(2) or ''])


def k8s_cpus(q):
    q = str(q).strip()
    return int(q[:-1]) / 1000 if q.endswith('m') else float(q)


def go_bytes(v):
    m = re.fullmatch(r'(\d+)(B|KiB|MiB|GiB|TiB)?', str(v).strip())
    if not m:
        raise ValueError(f'not a GOMEMLIMIT: {v!r}')
    return int(m.group(1)) * GO_UNITS[m.group(2) or '']


def containers(node, where=''):
    """(where, container) for every container spec in NODE: a mapping with an
    env list beside an image, as a template's script or container, an
    initContainer or a pod's containers have."""
    if isinstance(node, dict):
        if isinstance(node.get('env'), list) and 'image' in node:
            yield where, node
        for k, v in node.items():
            yield from containers(v, f'{where}.{k}')
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from containers(v, f'{where}[{i}]')


def env(c):
    return {e.get('name'): str(e.get('value', '')) for e in c.get('env') or [] if 'value' in e}


def engine_containers():
    for p in props.product_files('.yaml'):
        try:
            ds = props.docs(p)
        except Exception:
            continue
        for d in ds:
            for where, c in containers(d):
                yield f'{p.relative_to(props.ROOT)}{where}', c


class GoLimitProperties(unittest.TestCase):

    def test_the_nightly_scan_holds_its_go_scanner_to_the_container_and_leaves_git_a_gib(self):
        # #1146 (b04877f0): the nightly secret scan's gitleaks is Go, which
        # sizes its heap and threads to the node, not to its container: on
        # the biggest history it reached 2.8 GiB and the 2Gi limit OOMKilled
        # it (30 Nov 2026), so the scan never finished. GOMEMLIMIT holds only
        # the Go heap; the `git log -p` child feeding gitleaks shares the
        # container's memory, so the scan step sets GOMAXPROCS to at most its
        # CPU limit and GOMEMLIMIT at least 1 GiB under its memory limit.
        scan = props.template('nightly-scan.yaml', 'scan')['script']
        limits = scan.get('resources', {}).get('limits', {})
        e = env(scan)
        self.assertIn('GOMAXPROCS', e, 'the scan step leaves gitleaks a thread per node CPU')
        self.assertIn('GOMEMLIMIT', e, 'the scan step leaves gitleaks a heap sized to the node')
        self.assertLessEqual(int(e['GOMAXPROCS']), math.ceil(k8s_cpus(limits['cpu'])))
        room = k8s_bytes(limits['memory']) - go_bytes(e['GOMEMLIMIT'])
        self.assertGreaterEqual(room, GIB, f'git gets {room / GIB:.2f} GiB beside gitleaks\' heap, under 1 GiB')

    def test_every_go_limit_in_the_engine_sits_under_its_containers_limit(self):
        # The same rule for any container that sets one: a Go limit at or
        # over the container's is no limit, and the kernel's OOM kill comes
        # first.
        bad, seen = [], 0
        for where, c in engine_containers():
            seen += 1
            e, limits = env(c), (c.get('resources') or {}).get('limits') or {}
            if 'GOMEMLIMIT' in e and (
                    'memory' not in limits or go_bytes(e['GOMEMLIMIT']) >= k8s_bytes(limits['memory'])):
                bad.append(f'{where}: GOMEMLIMIT {e["GOMEMLIMIT"]}, memory limit {limits.get("memory")}')
            if 'GOMAXPROCS' in e and (
                    'cpu' not in limits or int(e['GOMAXPROCS']) > math.ceil(k8s_cpus(limits['cpu']))):
                bad.append(f'{where}: GOMAXPROCS {e["GOMAXPROCS"]}, cpu limit {limits.get("cpu")}')
        self.assertGreater(seen, 20, 'found almost no containers in the Engine: the scan is broken')
        self.assertEqual(bad, [])

    @given(st.integers(0, 1 << 20), st.sampled_from(sorted(K8S_UNITS)), st.sampled_from(sorted(GO_UNITS)))
    def test_the_rules_read_every_unit_kubernetes_and_go_write(self, n, k8s_unit, go_unit):
        # The arithmetic the two rules above rest on.
        self.assertEqual(k8s_bytes(f'{n}{k8s_unit}'), n * K8S_UNITS[k8s_unit])
        self.assertEqual(go_bytes(f'{n}{go_unit}'), n * GO_UNITS[go_unit])
        self.assertEqual(k8s_cpus(f'{n}m'), n / 1000)
