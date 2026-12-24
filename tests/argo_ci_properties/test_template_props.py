"""Rules every Argo file of Argo CI keeps, checked over every file (a property
quantified over the whole Product and any image builds, rather than over
generated input).

Each rule names the bug it would have caught (bugs.tsv); prove.py runs it on
the code from just before that bug's fix and expects it to fail."""
import re
import unittest

import props

ARGO_KINDS = {'WorkflowTemplate', 'ClusterWorkflowTemplate', 'CronWorkflow', 'Workflow'}
PLACEHOLDER = re.compile(r'\{\{\s*([^{}]*?)\s*\}\}')
# What Argo can fill in inside a template's own text. A step's or task's
# fields (arguments, when, withParam) may also name item, steps.* and
# tasks.*, but those are the caller's, not the template's.
GLOBAL = ('workflow.', 'pod.', 'node.', 'retries', 'lastRetry.', 'outputs.', 'status', 'duration',
          'exitCode', 'inputs.parameters', 'inputs.artifacts')


def argo_docs():
    for p in props.product_files('.yaml'):
        yield from ((p, d) for d in _docs(p) if isinstance(d, dict) and d.get('kind') in ARGO_KINDS)


def _docs(p):
    try:
        return props.docs(p)
    except Exception:  # a kustomize patch or a Helm file: not an Argo object
        return []


def templates(doc):
    spec = doc.get('spec') or {}
    spec = spec.get('workflowSpec', spec)
    return spec.get('templates') or []


def own_text(t):
    """The text Argo substitutes inside template T itself: its script or
    container (source, command, args, env values)."""
    out = []
    for key in ('script', 'container'):
        c = t.get(key) or {}
        out += [str(c.get('source', ''))] + [str(a) for a in c.get('command', []) + c.get('args', [])]
        out += [str(e.get('value', '')) for e in c.get('env', []) if isinstance(e, dict)]
    return '\n'.join(out)


def declared_inputs(t):
    i = t.get('inputs') or {}
    return ({f'inputs.parameters.{p["name"]}' for p in i.get('parameters', [])}
            | {f'inputs.artifacts.{a["name"]}' for a in i.get('artifacts', [])})


class TemplateRules(unittest.TestCase):

    def test_every_placeholder_in_a_templates_own_text_resolves_in_that_template(self):
        # #256 (31f890ca): a comment in clone's script named {{item.services}}.
        # Argo substitutes script text too and clone has no item, so every
        # base run was refused at submit: "failed to resolve {{item.services}}".
        bad = []
        for path, doc in argo_docs():
            for t in templates(doc):
                have = declared_inputs(t)
                for m in PLACEHOLDER.finditer(own_text(t)):
                    ref = m.group(1)
                    if ref.startswith('='):
                        continue  # an expression; Argo checks those itself
                    if ref.startswith('inputs.'):
                        ok = ref in have
                    else:
                        ok = ref.startswith(GLOBAL)
                    if not ok:
                        bad.append(f'{path.relative_to(props.ROOT)}: {doc["metadata"].get("name")}/'
                                   f'{t.get("name")}: {{{{{ref}}}}}')
        self.assertEqual(bad, [], 'placeholders Argo cannot resolve inside these templates')

    def test_no_image_build_workflow_is_replaced_on_every_sync(self):
        # #857 (988336a9): image-build Workflows carried sync-options
        # Force=true,Replace=true, so every Argo CD sync of an image app deleted
        # and re-ran its finished build and could move the tag off its pin.
        # Every Workflow an Install syncs is checked, not only image builds.
        bad = []
        for p in props.product_files('.yaml'):
            for d in _docs(p):
                if not isinstance(d, dict) or d.get('kind') != 'Workflow':
                    continue
                opts = ((d.get('metadata') or {}).get('annotations') or {}).get('argocd.argoproj.io/sync-options', '')
                if re.search(r'(^|,)\s*Replace=true', opts):
                    bad.append(f'{p.relative_to(props.ROOT)}: {d["metadata"].get("name") or d["metadata"].get("generateName")}')
        self.assertEqual(bad, [], 'image builds Argo CD would delete and re-run on each sync')


    def assertEveryPodStartsAgain(self, run):
        """Every pod run RUN (a WorkflowTemplate) can start on its way to its
        Checks' statuses is started again if it dies: its own template
        retries, or a steps template around it runs the lot again."""
        known = {(doc['metadata'].get('name'), t.get('name')): t for _, doc in argo_docs() for t in templates(doc)}
        spec = next(doc['spec'] for _, doc in argo_docs() if doc['metadata'].get('name') == run)
        bad, seen = set(), set()
        todo = [(run, spec.get(k), False) for k in ('entrypoint', 'onExit')]
        while todo:
            home, name, covered = todo.pop()
            if (home, name, covered) in seen or (home, name) not in known:
                continue
            seen.add((home, name, covered))
            t = known[home, name]
            # A lost pod ends in Error, which Argo's default policy (OnFailure) does not retry.
            r = t.get('retryStrategy') or {}
            covered = covered or r.get('retryPolicy') in ('Always', 'OnError') and str(r.get('limit')) != '0'
            if not covered and any(k in t for k in ('script', 'container', 'resource')):
                bad.add(f'{home}/{name}')
            for s in [s for g in t.get('steps') or [] for s in g] + (t.get('dag') or {}).get('tasks', []):
                ref = s.get('templateRef') or {}
                todo.append((ref.get('name', home), ref.get('template', s.get('template')), covered))
        self.assertTrue(seen, f'{run} has no templates to walk')
        self.assertEqual(sorted(bad), [], 'pods nothing starts again when they die')

    def test_every_pod_a_routed_check_goes_through_is_started_again_if_it_dies(self):
        # 3682ce56: the router pod had no retry, so one evicted (or on a node
        # that went away) before it wrote its answer ended its Check in error.
        self.assertEveryPodStartsAgain('repo-ci-vm')

    def test_every_pod_a_plain_check_goes_through_is_started_again_if_it_dies(self):
        # The same rule for the parent run: a lost clone or create-vm-run pod
        # left the commit with Checks that never started.
        self.assertEveryPodStartsAgain('repo-ci')


if __name__ == '__main__':
    unittest.main()
