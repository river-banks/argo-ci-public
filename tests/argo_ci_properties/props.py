"""Shared helpers for the Argo CI property tests (README.md here).

Every test reads the Engine's scripts from ROOT, which is this checkout
unless ARGO_CI_PROPS_ROOT names another tree. prove.py points it at the
tree from just before a bug's fix, to show the test fails there.

Engine files live under engine/. prove.py lays an older tree out the same
way (its history mode maps the Engine's old homes onto engine/), so a test
never needs to know where a file used to be.
"""
import os
import re
import subprocess
import unittest
from pathlib import Path

import yaml
from hypothesis import HealthCheck, Phase, settings
from hypothesis.configuration import set_hypothesis_home_dir

ROOT = Path(os.environ.get('ARGO_CI_PROPS_ROOT') or Path(__file__).resolve().parents[2])
HERE = Path(__file__).resolve().parent

# Hypothesis's own files go beside the tests (and are ignored there), not
# into whatever folder the run starts in.
set_hypothesis_home_dir(str(HERE / '.hypothesis'))

# Each example runs real shell, so no per-example deadline. "ci" is the
# default: the same examples every run, so a red check is never luck.
# ARGO_CI_PROPS_PROFILE=explore searches far more, with fresh randomness.
settings.register_profile('ci', derandomize=True, deadline=None, max_examples=60,
                          suppress_health_check=[HealthCheck.too_slow])
settings.register_profile('explore', deadline=None, max_examples=1000,
                          suppress_health_check=[HealthCheck.too_slow])
# prove.py's runs: the same examples as "ci", but a failure is reported as
# found, not shrunk to its smallest form (shrinking the old code's failures
# took minutes and proves nothing more).
settings.register_profile('prove', parent=settings.get_profile('ci'),
                          phases=[Phase.explicit, Phase.reuse, Phase.generate])
settings.load_profile(os.environ.get('ARGO_CI_PROPS_PROFILE', 'ci'))


# The Product's folders a test scans as a whole (the Engine and the Run
# Record), and where prove.py's history mode puts image-build Workflows
# (none ship in the Product today; the rule still holds for any added).
PRODUCT = ('engine', 'run-record')
IMAGE_BUILDS = 'image-builds'


def not_resynced(upstream_fix):
    """Skips a property on this checkout's Engine while the upstream fix it
    pins (a commit or PR of the history the Engine is imported from) has not
    been re-synced here. It still runs on any other tree (ARGO_CI_PROPS_ROOT,
    so prove.py proves it). Drop the decorator with the re-sync."""
    here = not os.environ.get('ARGO_CI_PROPS_ROOT')
    return unittest.skipIf(here, f'upstream fix {upstream_fix} is not re-synced into this Engine yet')


def engine(name):
    """Path of an Engine file: ROOT/engine/NAME."""
    p = ROOT / 'engine' / name
    if p.exists():
        return p
    raise FileNotFoundError(f'{name} under {ROOT}/engine')


def product_files(*suffixes):
    """Every file of the Product's folders (and of image-builds/, when a
    tree has one) with one of SUFFIXES, sorted."""
    out = []
    for base in PRODUCT + (IMAGE_BUILDS,):
        d = ROOT / base
        if d.is_dir():
            out += [p for p in d.rglob('*') if p.is_file() and p.suffix in suffixes]
    return sorted(out)


class Loader(yaml.SafeLoader):
    pass


# kustomize's `=` key and the like: read as plain strings.
Loader.add_constructor('tag:yaml.org,2002:value', Loader.construct_yaml_str)


def docs(path):
    with open(path) as f:
        return [d for d in yaml.load_all(f, Loader=Loader) if d]


def configmap(name, key):
    """A value from a ConfigMap file's data (scripts.yaml's github.sh, say)."""
    return docs(engine(name))[0]['data'][key]


def template(name, template_name):
    """A template of a WorkflowTemplate / CronWorkflow / Workflow file."""
    for d in docs(engine(name)):
        spec = d.get('spec', {})
        spec = spec.get('workflowSpec', spec)
        for t in spec.get('templates', []):
            if t.get('name') == template_name:
                return t
    raise KeyError(f'{template_name} in {name}')


def poller_find():
    """The script of github-poller's find step: poller/find.sh, or in a tree
    from before #42 the template's own source."""
    try:
        return engine('poller/find.sh').read_text()
    except FileNotFoundError:
        return template('github-poller.yaml', 'find')['script']['source']


def function(src, name):
    """The text of shell function NAME in SRC, from `name() {` to the `}`
    line at the same indent."""
    m = re.search(r'^([ \t]*)' + re.escape(name) + r'\(\) \{', src, re.M)
    if not m:
        raise KeyError(f'no shell function {name}')
    e = re.compile('^' + m.group(1) + r'\}$', re.M).search(src, m.end())
    return src[m.start():e.end()] + '\n'


def shells():
    """The shells the Engine's scripts meet: busybox ash (the stock Alpine
    images of the poller, janitor and helpers) and dash/sh. Only those
    present here; at least one."""
    out = []
    for argv in (['busybox', 'ash'], ['dash'], ['sh']):
        try:
            subprocess.run(argv + ['-c', ':'], check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError):
            continue
        if argv == ['sh'] and out:
            continue
        out.append(argv)
    return out


def sh(script, *args, stdin='', env=None, shell=None, timeout=60):
    shell = shell or shells()[0]
    return subprocess.run(shell + ['-c', script, 'sh', *args], input=stdin, capture_output=True,
                          text=True, env=env, timeout=timeout)
