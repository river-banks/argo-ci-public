# argo-ci lane: vm
# argo-ci paths: src/** tests/**
ci_run docker.io/library/python:3.12-alpine@sha256:1b668429b3511ab407d8e00648891631b0b1a4d7e15e3ca70f38ab5b91ad4ab4 'python -m unittest'
