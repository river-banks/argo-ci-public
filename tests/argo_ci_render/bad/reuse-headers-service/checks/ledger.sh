# argo-ci lane: sandbox
# argo-ci image: docker.io/library/python:3.12-alpine@sha256:1b668429b3511ab407d8e00648891631b0b1a4d7e15e3ca70f38ab5b91ad4ab4
# argo-ci service: db postgres:16.4@sha256:e62fbf9d3e2b49816a32c400ed2dba83e3b361e6833e624024309c35d334b412 5432
# argo-ci service-command: db docker-entrypoint.sh postgres
# argo-ci reuse: tree
. /ci-checks/tools.sh
ci_wait_service 5432
python -m unittest
