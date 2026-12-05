# argo-ci lane: sandbox
# argo-ci image: docker.io/library/python:3.12-alpine@sha256:1b668429b3511ab407d8e00648891631b0b1a4d7e15e3ca70f38ab5b91ad4ab4
# argo-ci service: db postgres:16.4 5432
. /ci-checks/tools.sh
ci_wait_service 5432
python -m unittest
