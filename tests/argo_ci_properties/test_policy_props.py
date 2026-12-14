"""Properties of the Engine's admission policies: the CEL in them is CEL the
cluster's API server has.

The list of functions the cluster's Kubernetes has, and how a call is found
in an expression, are the render rule's (tests/argo_ci_render/rules/
cel-functions.py, its definitions above its checks, loaded not copied); this
reads the Engine's own files, so the ledger can run it on trees from before
that rule existed.

Each property names the bug it would have caught (tests/bugs.tsv); the ledger runs
it on the code from just before that bug's fix and expects it to fail."""
import unittest
from functools import lru_cache

from hypothesis import given, strategies as st

import props

RULE = props.ROOT / 'tests/argo_ci_render/rules/cel-functions.py'


def rule():
    """The render rule's definitions (KNOWN, KUBERNETES, STRING, CALL, cel),
    without the part that reads a render and exits."""
    src = RULE.read_text()
    head, sep, _ = src.partition('\nfails = []')
    if not sep:
        raise RuntimeError(f'{RULE}: no "fails = []" line to stop at')
    ns = {'__name__': 'cel_functions'}
    exec(compile(head, str(RULE), 'exec'), ns)
    return ns


R = rule()


def unknown_calls(text):
    return sorted(set(R['CALL'].findall(R['STRING'].sub("''", text))) - R['KNOWN'])


@lru_cache(maxsize=None)
def engine_cel():
    """(file kind/name where, text) for every CEL expression in the Product's
    files (the Engine and the Run Record)."""
    return tuple(_engine_cel())


def _engine_cel():
    for p in props.product_files('.yaml'):
        try:
            ds = props.docs(p)
        except Exception:
            continue
        for d in ds:
            if isinstance(d, dict):
                name = f'{p.relative_to(props.ROOT)} {d.get("kind")}/{(d.get("metadata") or {}).get("name")}'
                for where, text in R['cel'](d):
                    yield f'{name} {where}', text


# Functions in CEL libraries Kubernetes 1.32 does not give a new expression
# (ext.Lists, two-variable comprehensions, ext.Math and the like), less any
# the rule's list has once it is redone for a newer Kubernetes.
MISSING = [f for f in ['flatten', 'sort', 'sortBy', 'distinct', 'slice', 'first', 'last', 'range', 'reverse',
           'transformList', 'transformMap', 'transformMapEntry', 'greatest', 'least', 'ceil', 'floor']
           if f not in R['KNOWN']]


class CelFunctionProperties(unittest.TestCase):

    def test_every_cel_expression_in_the_engine_calls_only_functions_the_cluster_has(self):
        # #1286 (883cff25): the release-secrets ValidatingAdmissionPolicy
        # called flatten(), which is in CEL's ext.Lists, not in the CEL
        # Kubernetes 1.32 gives a new expression. The API server refused the
        # whole policy and every argo-ci sync failed on it: the app sat at an
        # old commit for hours on 3 Dec 2026, and nothing merged after it was
        # live.
        self.assertTrue(engine_cel(), 'found no CEL in the Engine: the scan is broken')
        found = {where: unknown_calls(text) for where, text in engine_cel()}
        self.assertEqual({k: v for k, v in found.items() if v}, {},
                         f'CEL functions Kubernetes {R["KUBERNETES"]} does not have')

    @unittest.skipUnless(MISSING, 'the cluster has every function this property knows to be missing')
    @given(st.data(), st.sampled_from(MISSING or ['unused']))
    def test_a_missing_function_is_found_wherever_it_is_called_and_never_inside_a_string(self, data, fn):
        # Why the rule above can be trusted: a missing function called on
        # any of the Engine's expressions is found; the same name inside a
        # string literal is not a call.
        exprs = [t for _, t in engine_cel()]
        self.assertTrue(exprs, 'the Engine has no CEL expressions to check')
        text = data.draw(st.sampled_from(exprs))
        self.assertIn(fn, unknown_calls(f'({text}).{fn}()'))
        quoted = data.draw(st.sampled_from(["'", '"']))
        self.assertNotIn(fn, unknown_calls(f'{text} || {quoted}{fn}(x){quoted} == {quoted}{quoted}'))
