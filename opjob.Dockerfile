#
# Docker file for the op-job images, which run the copy, upload and delete workers
#
#   docker build -f opjob.Dockerfile -t <name> .                              # fslink, filesystem and zipfile
#   docker build -f opjob.Dockerfile --build-arg STORAGE_ENV=swift -t <name> .
#   docker build -f opjob.Dockerfile --build-arg STORAGE_ENV=s3 -t <name> .
#
# The image holds the workers, the module they share (pfcon/worker.py), pfcon/storage and, for
# swift or s3, the storage client at the versions of uv.lock, with urllib3 for swift. The
# workers must import nothing else of pfcon's: see CLAUDE.md.
#

# `uv export` lists the dependency group of the storage mode with the hashes of every
# platform's files. It runs on the build platform only, so it never runs under QEMU. The
# image and uv are the ones Dockerfile pins: keep them in step.
#
# STORAGE_ENV takes pfcon's storage modes: swift and s3 install their client, and the other
# three, like no value, install nothing. Any other value fails the build, so that it cannot
# install another dependency group, such as dev.
FROM --platform=$BUILDPLATFORM docker.io/library/python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS requirements
RUN pip install --no-cache-dir --root-user-action=ignore uv==0.12.13
ARG STORAGE_ENV
WORKDIR /w
RUN --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    case "$STORAGE_ENV" in \
        swift|s3) uv export --locked --only-group "$STORAGE_ENV" --no-emit-project -o /requirements.txt ;; \
        ''|fslink|filesystem|zipfile) : > /requirements.txt ;; \
        *) echo "STORAGE_ENV must be a storage mode of pfcon, or empty, not '$STORAGE_ENV'" >&2; exit 1 ;; \
    esac

# Pinned by version and by the digest of its multi-arch index.
FROM docker.io/library/python:3.13.18-alpine3.25@sha256:b47659d21a60135f52f162f9a9234784dcef99bdbaf6cd57c8486bfd0eddb29d

# COPY, not a bind mount from the stage: Buildah keys a RUN that bind-mounts another stage's
# file on the instruction alone, so the swift, s3 and fslink images would share one cached
# layer. COPY keys on the file's content, with Buildah and BuildKit alike. pip checks each
# file it installs against the lock's hashes, and installs wheels only: a source build would
# pull build tools that nothing pins.
COPY --from=requirements /requirements.txt /tmp/requirements.txt
RUN if [ -s /tmp/requirements.txt ]; then \
        pip install --no-cache-dir --root-user-action=ignore --require-hashes \
            --only-binary :all: -r /tmp/requirements.txt; \
    fi \
    && rm /tmp/requirements.txt

COPY pfcon/__init__.py pfcon/worker.py pfcon/copy_worker.py pfcon/upload_worker.py pfcon/delete_worker.py /app/pfcon/
COPY pfcon/storage /app/pfcon/storage

WORKDIR /app
