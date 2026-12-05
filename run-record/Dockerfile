# The Run Record service's image. An Install builds it from this folder and
# sets kustomize `images:` for docker.io/library/argo-ci-run-record (README.md).
FROM python:3.12-alpine@sha256:1b668429b3511ab407d8e00648891631b0b1a4d7e15e3ca70f38ab5b91ad4ab4
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir --disable-pip-version-check -r requirements.txt
COPY . .
USER 10001
CMD ["python", "-B", "-m", "service"]
