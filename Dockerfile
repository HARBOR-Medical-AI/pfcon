#
# Docker file for pfcon's image
#
# Build the production image:
#
#   docker build -t <name> .
#
# Build the development image, which adds the dev dependency group:
#
#   docker build --build-arg ENVIRONMENT=local -t localhost/fnndsc/pfcon:dev .
#
# CI builds the production image for linux/amd64, linux/arm64 and linux/ppc64le.
#

# Pinned by version and by the digest of its multi-arch index, so that a build is
# reproducible. Bump both together, deliberately, for Python or OS updates.
FROM docker.io/library/python:3.13.18-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7

# uv comes from PyPI, which has a wheel for each of the three platforms. Its own image has
# no linux/ppc64le variant. Keep its version in step with CUBE's, and with the three other
# places that pin it: opjob.Dockerfile, the `Lockfiles are current` job of
# .github/workflows/ci.yml, and `uv_image` in the justfile.
RUN pip install --no-cache-dir --root-user-action=ignore uv==0.12.13

# The environment lives in /opt/venv rather than in /app: `just test-unit` and `just dev-run`
# mount the whole checkout at /app, which would shadow it. Its bin folder comes first on PATH,
# so gunicorn and python are the environment's. PYTHONPATH lets pfcon, which is not installed
# as a package, import from any working directory, such as one a deployment sets.
#
# UV_PYTHON_DOWNLOADS=never keeps uv from silently swapping in an interpreter of its own if
# the image's ever stops satisfying requires-python; that must fail loudly. UV_LINK_MODE=copy
# because uv's cache (a cache mount below) and the environment are on different filesystems.
#
# gunicorn's control socket is of no use here, and it logs a permission error when pfcon runs
# as a user whose home it cannot write, such as an arbitrary UID on OpenShift.
# GUNICORN_CMD_ARGS turns it off for every gunicorn that the image starts, also under a
# command that replaces CMD, as CUBE's does. A deployment that sets GUNICORN_CMD_ARGS of its
# own, as the Helm chart does, replaces this one, and must add --no-control-socket to it.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PATH=/opt/venv/bin:$PATH \
    PYTHONPATH=/app \
    PYTHONUNBUFFERED=1 \
    GUNICORN_CMD_ARGS=--no-control-socket

WORKDIR /app

# pyproject.toml and uv.lock are bind-mounted, so they never land in a layer. The builder must
# still key this step on their content, which Podman does only from 5.4: see
# `just check-builder`. uv's cache is a cache mount, kept between builds and never in a layer.
#
# `--locked` fails the build if uv.lock is stale rather than silently re-resolving; `--frozen`
# would skip the check entirely and is the wrong choice here. Any ENVIRONMENT but the two below
# fails the build, so that a typo cannot ship the dev group.
#
# Every dependency has a wheel for linux/amd64 and linux/arm64, so there uv builds nothing from
# source (UV_NO_BUILD): a lock bump that drops a wheel then fails the build, instead of
# building that package from source unnoticed. On linux/ppc64le, PyYAML has no wheel and builds
# from its sdist, with the build tools that pyproject.toml pins.
ARG ENVIRONMENT=production
ARG TARGETARCH
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    if [ "$TARGETARCH" != ppc64le ]; then export UV_NO_BUILD=1; fi; \
    case "$ENVIRONMENT" in \
        production) uv sync --locked --no-dev ;; \
        local) uv sync --locked ;; \
        *) echo "ENVIRONMENT must be production or local, not '$ENVIRONMENT'" >&2; exit 1 ;; \
    esac

COPY pfcon/ ./pfcon/

EXPOSE 5005

# pfcon is an ASGI application, which gunicorn's own ASGI worker serves. A request that waits
# for Docker, Kubernetes or the storeBase runs in a thread, up to 40 of them in each worker:
# so 4 workers answer 160 requests at once. A request that takes long has no time limit.
# --timeout, 30 s by default, ends a worker whose event loop is stuck, and a wait of that
# length for more of a request's body.
#
# pfcon.wsgi:application is the same application for a command that names it, such as
# CUBE's `gunicorn ... pfcon.wsgi:application`. It runs under gunicorn's sync workers, each
# with one request at a time and --timeout as that request's limit.
#
# --no-control-socket again, for a deployment that sets GUNICORN_CMD_ARGS of its own.
CMD ["gunicorn", "--bind", "0.0.0.0:5005", "--worker-class", "asgi", "--workers", "4", "--no-control-socket", "pfcon.asgi:application"]
