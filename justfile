# The justfile of pfcon's development: a wrapper around `docker compose`, `podman compose`
# and `kubectl`. Run `just -l` to list the recipes, and see https://just.systems/man/en/.
#
# The public recipes are the same whatever runs pfcon. Those that start, stop, inspect,
# test, build or pull the stack hand their work to a private recipe of the compute in use,
# `_<verb>-docker` or `_<verb>-kubernetes`, in the last two sections of this file.

# ---------------------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------------------

# Storage mode: "fslink" (default), "swift", "s3", "filesystem" or "zipfile" (out-of-network).
# Usage: `just storage=swift up`, or persist it with `just set-storage swift`.
storage := `if [ -f .storage ]; then cat .storage; else echo fslink; fi`

# Where pfcon runs its jobs: "docker" (default) or "kubernetes", on the kind cluster of
# `just kind-create`. pfcon still accepts CONTAINER_ENV=swarm, which no recipe runs.
# Usage: `just compute=kubernetes up`, or persist it with `just set-compute kubernetes`.
compute := `if [ -f .compute ]; then cat .compute; else echo docker; fi`

# The container engine, as in CUBE: Podman if it is installed, unless `just prefer docker`.
engine := `if [ -f .preference ]; then cat .preference; elif type podman > /dev/null 2>&1; then echo podman; else echo docker; fi`

# Whether to allocate a terminal, from stdin: `just bash` needs one, and CI must have none.
tty := `if [ -t 0 ]; then echo true; else echo false; fi`

# Podman's socket and whether it is rootless, in one call: "<socket> <true|false>". Empty when
# `podman info` fails: `just check-socket` says so, and `just prefer docker` still works.
podman_info := if engine == "podman" { `podman info --format '{{ .Host.RemoteSocket.Path }} {{ .Host.Security.Rootless }}' 2> /dev/null || true` } else { "" }

# The engine's socket, through which pfcon and tests/compute run containers.
socket := if engine == "podman" { replace_regex(podman_info, ' .*$', '') } else { "/var/run/docker.sock" }

# `just test-unit` mounts the socket at /var/run/docker.sock, where tests/compute finds Podman's.
podman_host := if engine == "podman" { "-e CONTAINER_HOST=unix:///var/run/docker.sock" } else { "" }

# Under rootless Podman a container's root is you, and any other user maps to a
# subordinate UID that cannot write the checkout. So there, containers run as root.
uid_gid := `id -u` + ":" + `id -g`
user := if replace_regex(podman_info, '^.* ', '') == "true" { "0:0" } else { uid_gid }

# This just, and this just with this run's settings, for a recipe that runs another one. A
# recipe that pipes into another one gives it no terminal: `docker run -t` refuses a pipe.
just_cmd := quote(just_executable()) + " --justfile " + quote(justfile())
settings := " storage=" + quote(storage) + " compute=" + quote(compute) + " engine=" + quote(engine)
self := just_cmd + settings + " tty=" + quote(tty)
piped := just_cmd + settings + " tty=false"

# The development images. None takes the name of a published image.
pfcon_image := "localhost/fnndsc/pfcon:dev"
opjob_storage := if storage == "swift" { "swift" } else if storage == "s3" { "s3" } else { "" }
opjob_suffix := if opjob_storage == "" { "" } else { "-" + opjob_storage }
opjob_image := "localhost/fnndsc/pfconopjob" + opjob_suffix + ":dev"
build_dev_image := engine + " build --build-arg ENVIRONMENT=local -t " + pfcon_image
build_pfcon_image := build_dev_image + " " + quote(justfile_directory())

# The plugin the integration tests run, and the image `just lock` runs uv in. Its uv is the
# one Dockerfile pins, whose comment lists every place that pins it.
plugin_image := "docker.io/fnndsc/pl-simplefsapp"
uv_image := "ghcr.io/astral-sh/uv:0.12.13-python3.13-trixie-slim"

# The integration suite of the storage mode. filesystem has none of its own: it runs fslink's,
# which tests fslink storage.
suite := if storage == "swift" { "swift" } else if storage == "s3" { "s3" } else if storage == "zipfile" { "zipfile" } else { "fslink" }

# The label of the stack's jobs. `just nuke` removes the jobs that carry it, and so never
# the jobs of another stack on the same engine, such as CUBE's.
job_label := "org.chrisproject.pfcon_dev=job"

# The label of the development pfcon's container, from docker-compose.yml.
dev_label := "org.chrisproject.role=pfcon-dev"

# Docker and Podman: the compose files of the storage mode, and all of them for `down`.
compose_files := "-f docker-compose.yml" + if storage == "swift" { " -f docker-compose_swift.yml" } else if storage == "s3" { " -f docker-compose_s3.yml" } else { "" }
compose := engine + " compose " + compose_files
compose_all := engine + " compose -f docker-compose.yml -f docker-compose_swift.yml -f docker-compose_s3.yml"

# Kubernetes: the kind cluster of `just kind-create` and its registry. Every kubectl call
# that reaches a cluster names this cluster's context: the current context can be another
# cluster, which the recipes must not touch.
kind_cluster := "pfcon-k8s"
kind_node_image := "kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"
kubectl := "kubectl --context kind-" + kind_cluster
cluster_answers := kubectl + " --request-timeout=5s get nodes > /dev/null 2>&1"
# The registry's host port, beside the stack's (30006, 30080, 30090 and 30091): macOS keeps
# 5000 for AirPlay, 5001 is the port of kind's own guide, and 5005 is pfcon's own port, which
# miniChRIS-docker publishes.
registry_port := "30500"
registry := "localhost:" + registry_port
registry_container := kind_cluster + "-registry"
registry_image := "docker.io/library/registry:2.8.3@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
kube_selector := "app in (pfcon,swift,s3),env=development"

# kind runs on Docker, as the recipes that inspect its containers do, whatever provider the
# environment asks for.
export KIND_EXPERIMENTAL_PROVIDER := "docker"

# What docker-compose.yml and the Kubernetes manifests read.
export PFCON_IMAGE := pfcon_image
export PFCON_OP_IMAGE := opjob_image
export STORAGE_ENV := storage
export PFCON_INNETWORK := if storage == "zipfile" { "false" } else { "true" }
export CONTAINER_ENV := compute
export JOB_LABELS := job_label
export STOREBASE := justfile_directory() / "CHRIS_REMOTE_FS"
export SOURCEDIR := justfile_directory()
export DOCKER_SOCK := socket

# ---------------------------------------------------------------------------------------
# Recipes
# ---------------------------------------------------------------------------------------

# Start pfcon, then follow its logs.
[group('(1) start-up')]
dev: up
    @{{ self }} logs -f

# Build the images, start pfcon and what its storage needs, and wait until pfcon answers.
[group('(1) start-up')]
up: check-settings check-socket check-cluster build
    @{{ self }} _up-{{ compute }}

# git then runs the hooks of .githooks/ rather than .git/hooks/. The pre-push hook runs
# `just check`.
#
# Turn on this repository's git hooks in this clone (run once).
[group('(1) start-up')]
code-setup:
    git config core.hooksPath .githooks
    @echo "Each push now runs 'just check' first. 'git push --no-verify' skips it once."

# Stop pfcon and what its storage needs.
[group('(2) shutdown')]
down: check-settings check-socket
    @{{ self }} _down-{{ compute }}

# Stop the stack of the compute in use, then remove its jobs and all data: volumes and the storeBase.
[group('(2) shutdown')]
nuke: down reap-jobs
    @{{ self }} _nuke-{{ compute }}

# Remove the job containers or Kubernetes jobs of the stack.
[group('(2) shutdown')]
reap-jobs: check-settings
    @{{ self }} _reap-{{ compute }}

# tests/compute talks to the engine's socket, so this runs as root, without bytecode or
# pytest's cache: it writes no file. `label=disable` lets it reach the socket on an SELinux
# host, as in docker-compose.yml. The image is built first, from the build cache when nothing
# changed, so that the tests run on the current lock. Under Podman, CONTAINER_HOST names its
# socket to the Podman tests of tests/compute, which skip without it. The integration
# suites, marked `integration`, are left out: they run in the stack (`just test-integration`).
#
# Run the unit tests: every test but the integration suites. No stack is needed.
[group('(3) development')]
test-unit: check-socket check-builder
    {{ build_pfcon_image }}
    {{ engine }} run --rm {{ if tty == "true" { "-t" } else { "" } }} --security-opt label=disable \
        -v {{ quote(justfile_directory() + ":/app:z") }} -w /app -e PYTHONDONTWRITEBYTECODE=1 \
        -v {{ quote(socket + ":/var/run/docker.sock") }} {{ podman_host }} {{ pfcon_image }} \
        python -m pytest -p no:cacheprovider --color=yes -m 'not integration' tests

# Start pfcon, then run the integration tests of the storage mode in it: they run real jobs.
[group('(3) development')]
test-integration: up
    @{{ self }} _plugin-{{ compute }}
    @{{ self }} test tests/test_resources_{{ suite }}.py

# Run the unit tests, then the integration tests.
[group('(3) development')]
test-all: test-unit test-integration

# Run pytest in the running pfcon, e.g. `just test tests/test_resources_fslink.py -k lifecycle`.
[group('(3) development')]
[positional-arguments]
test +args:
    @{{ self }} exec python -m pytest -p no:cacheprovider --color=yes "$@"

# Run a command in the running pfcon container or pod.
[group('(3) development')]
[positional-arguments]
exec +command:
    @{{ self }} _exec-{{ compute }} "$@"

# Open a Bash shell in the running pfcon.
[group('(3) development')]
bash: (exec "bash")

# Print the logs of pfcon, e.g. `just logs -f` to follow them.
[group('(3) development')]
[positional-arguments]
logs *args:
    @{{ self }} _logs-{{ compute }} "$@"

# Run a command in the development image as yourself, with the checkout at /app and stdin passed through.
[group('(3) development')]
[positional-arguments]
dev-run +command: check-image
    @{{ engine }} run --rm -i {{ if tty == "true" { "-t" } else { "" } }} -u '{{ user }}' -e HOME=/tmp -e PYTHONDONTWRITEBYTECODE=1 \
        -v {{ quote(justfile_directory() + ":/app:z") }} -w /app {{ pfcon_image }} "$@"

# Refresh uv.lock from pyproject.toml.
[group('(3) development')]
lock: (uv "lock")

# Upgrade one dependency in uv.lock, e.g. `just lock-upgrade kubernetes`.
[group('(3) development')]
lock-upgrade package: (uv "lock" "--upgrade-package" package)

# Fail if uv.lock is out of date with pyproject.toml.
[group('(3) development')]
lock-check: (uv "lock" "--check")

# The tools behind nearly all of Codacy's Python findings: Bandit, pyflakes, dodgy and
# Pylint with CUBE's rules. Ruff's docstring rules and comments.py check comments too.
# They read every Python file git lists. See scripts/lint.py.
#
# List the issues of every Python file: exit 1 on any, 2 if a tool failed.
[group('(3) development')]
lint:
    @{{ just_cmd }} python-files | {{ piped }} dev-run python scripts/lint.py check

# Ruff's safe fixes for the pyflakes and docstring-layout issues `lint` reports, and its
# unsafe pyflakes fixes too with `--unsafe`.
#
# Fix the issues Ruff can fix, then list what is left.
[group('(3) development')]
[positional-arguments]
lint-fix *args:
    @{{ just_cmd }} python-files | {{ piped }} dev-run python scripts/lint.py fix "$@"

# Format every Python file git lists in Ruff's default style.
[group('(3) development')]
format:
    @{{ just_cmd }} python-files | {{ piped }} dev-run python scripts/lint.py format

# Print as a diff what `format` would change, and exit 1 if anything.
[group('(3) development')]
format-check:
    @{{ just_cmd }} python-files | {{ piped }} dev-run python scripts/lint.py format --check

# mypy reads [tool.mypy] of pyproject.toml: the folders to check, without the tests. Its
# cache stays in the container.
#
# List the type errors mypy finds: exit 1 on any.
[group('(3) development')]
typecheck:
    @{{ self }} dev-run mypy --cache-dir=/tmp/mypy

# Run scripts/test_*.py in the development image.
[group('(3) development')]
scripts-test:
    @{{ self }} dev-run python -m unittest discover -s scripts

# CI's Checks job runs the same four recipes. The development image is built first, as for
# `just test-unit`, so that the checkers are the lock's. Each check runs even when one
# before it failed.
#
# Check formatting, lint, types and the scripts' tests, as CI does.
[group('(3) development')]
check: check-builder
    #!/usr/bin/env bash
    set -uo pipefail
    # Ctrl-C stops every check, not only the one that runs
    trap 'exit 130' INT
    if ! log=$({{ build_dev_image }} {{ quote(justfile_directory()) }} 2>&1); then
        >&2 printf '%s\n' "$log"
        >&2 echo "just check: the development image did not build"
        exit 1
    fi
    failed=''
    for recipe in format-check lint typecheck scripts-test; do
        {{ self }} "$recipe" || failed="$failed $recipe"
    done
    if [ -n "$failed" ]; then
        >&2 echo "just check failed:$failed"
        exit 1
    fi

# `uv audit` asks OSV about the locked packages, without the dev group, as Codacy's Trivy
# does for CUBE.
# Its data grows daily, so CI runs this daily and on lockfile changes, never as a gate.
#
# List the known advisories of the locked packages.
[group('(3) development')]
audit: (uv "audit" "--frozen" "--no-dev" "--preview-features" "audit-command")

# git lists the files on the host and skips nested checkouts such as .claude/worktrees/.
# No git runs in the container.
#
# List the Python files git tracks or does not ignore, NUL-separated.
[group('helper function')]
python-files:
    @git ls-files -z --cached --others --exclude-standard -- '*.py'

# The images build from the lock (`uv sync --locked`), so a stale lock cannot be fixed with
# them: uv runs in its own image.
#
# Run uv in a throwaway container, as yourself, so no local uv installation is required.
[group('helper function')]
[positional-arguments]
uv +args:
    @{{ engine }} run --rm -u '{{ user }}' -e HOME=/tmp -e UV_CACHE_DIR=/w/.uv-cache \
        -e UV_LINK_MODE=copy -e UV_PYTHON_DOWNLOADS=never \
        -v {{ quote(justfile_directory() + ":/w:z") }} -w /w {{ uv_image }} uv "$@"

# Run `docker compose` or `podman compose` on the stack, e.g. `just storage=swift docker-compose logs swift_service`.
[group('helper function')]
[positional-arguments]
docker-compose +args:
    @{{ compose }} "$@"

# On Kubernetes, the images also go to the registry of the kind cluster.
#
# Build pfcon's development image and the op-job image of the storage mode.
[group('(4) images')]
build: check-settings check-builder
    {{ build_pfcon_image }}
    {{ engine }} build -f opjob.Dockerfile --build-arg STORAGE_ENV={{ opjob_storage }} -t {{ opjob_image }} {{ quote(justfile_directory()) }}
    @{{ self }} _push-{{ compute }}

# The integration tests run pl-simplefsapp: pulling it first keeps their polls from timing out.
#
# Pull the images of the stack and the plugin the integration tests run.
[group('(4) images')]
pull: check-settings
    @{{ self }} _pull-{{ compute }}

# Set a preference for using either Docker or Podman.
[group('(5) settings')]
prefer docker_or_podman:
    @case '{{ docker_or_podman }}' in docker|podman) ;; *) >&2 echo 'argument must be either "docker" or "podman"'; exit 1;; esac
    @type '{{ docker_or_podman }}' > /dev/null 2>&1 || { >&2 echo '{{ docker_or_podman }} is not installed'; exit 1; }
    echo '{{ docker_or_podman }}' > .preference

# Remove your preference for Docker or Podman.
[group('(5) settings')]
unset-preference:
    rm -f .preference

# Set a preference for the storage mode: "fslink", "swift", "s3", "filesystem" or "zipfile".
[group('(5) settings')]
set-storage mode:
    @{{ self }} storage={{ quote(mode) }} check-settings
    echo {{ quote(mode) }} > .storage

# Remove your preference for the storage mode.
[group('(5) settings')]
unset-storage:
    rm -f .storage

# Set a preference for where pfcon runs its jobs: "docker" or "kubernetes".
[group('(5) settings')]
set-compute env:
    @{{ self }} compute={{ quote(env) }} check-settings
    echo {{ quote(env) }} > .compute

# Remove your preference for where pfcon runs its jobs.
[group('(5) settings')]
unset-compute:
    rm -f .compute

# The node mounts the checkout at the same path, and pfcon's pod mounts it from there. The
# host reaches pfcon's NodePort at 30006, as on Docker, so the Docker or Podman stack must be
# down. Swift and MinIO keep their ports too (30080, 30090 and 30091). kind makes a new
# cluster the current context; the recipes name their own, so this puts back the one that
# was current. A cluster that is already there gets repaired: its node and registry are
# started, its context is exported again, and the recipe waits for its API server.
#
# Make the kind cluster and registry of development and CI, unless they are there.
[group('(6) kind cluster')]
kind-create:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ '{{ engine }}' != docker ]; then
        >&2 echo "kind-create runs kind on Docker: run 'just prefer docker'."
        exit 1
    fi
    for tool in kind kubectl envsubst; do
        type "$tool" > /dev/null 2>&1 || { >&2 echo "kind-create needs $tool: see the README."; exit 1; }
    done
    # Fail if a Docker or Podman container publishes the host's port 30006, naming it.
    port_free() {
        local e containers holder
        for e in docker podman; do
            type "$e" > /dev/null 2>&1 || continue
            containers=$("$e" ps --format '{{{{ .Names }} {{{{ .Ports }}' 2> /dev/null || true)
            holder=$(printf '%s\n' "$containers" | awk '/:30006->/ && !found { print $1; found = 1 }')
            if [ -n "$holder" ]; then
                >&2 echo "The $e container $holder holds port 30006: stop it first, with" \
                    "'just compute=docker engine=$e down' if it is pfcon's stack of this checkout."
                return 1
            fi
        done
    }
    state=$({{ self }} _kind-state)
    exists=yes
    if [ "$state" = absent ]; then exists=no; port_free; fi
    # a registry that listens on another port, such as one made for master's make.sh, is made again
    published=$(docker container inspect -f '{{{{ range (index .HostConfig.PortBindings "5000/tcp") }}{{{{ .HostPort }}{{{{ end }}' \
        {{ registry_container }} 2> /dev/null || true)
    if [ -n "$published" ] && [ "$published" != {{ registry_port }} ]; then
        echo "The registry {{ registry_container }} listens on port $published: making it again on {{ registry_port }}."
        docker rm -f -v {{ registry_container }} > /dev/null
    fi
    if ! docker container inspect {{ registry_container }} > /dev/null 2>&1; then
        docker run -d --restart=always -p 127.0.0.1:{{ registry_port }}:5000 --name {{ registry_container }} \
            {{ registry_image }} > /dev/null
    elif [ "$(docker container inspect -f '{{{{ .State.Running }}' {{ registry_container }})" != true ]; then
        docker start {{ registry_container }} > /dev/null
    fi
    current=$(kubectl config current-context 2> /dev/null || true)
    restore_context() {
        if [ -n "$current" ] && [ "$(kubectl config current-context 2> /dev/null || true)" != "$current" ]; then
            kubectl config use-context "$current" > /dev/null
        fi
    }
    # also when kind fails, which can leave no current context
    trap restore_context EXIT
    if [ "$exists" = yes ]; then
        {{ self }} _kind-checkout
        nodes=$({{ self }} _kind-nodes)
        for node in $nodes; do
            if [ "$(docker container inspect -f '{{{{ .State.Running }}' "$node")" != true ]; then
                port_free
                docker start "$node" > /dev/null
            fi
        done
        # Export the context again: it may be missing, or stale from an older cluster.
        kind export kubeconfig --name {{ kind_cluster }} > /dev/null \
            || { >&2 echo "kind cannot export the context of {{ kind_cluster }}."; exit 1; }
        echo "The kind cluster {{ kind_cluster }} is there."
    else
        kind create cluster --name {{ kind_cluster }} --wait 180s --config=- <<EOF
    kind: Cluster
    apiVersion: kind.x-k8s.io/v1alpha4
    nodes:
    - role: control-plane
      image: {{ kind_node_image }}
      extraMounts:
      - hostPath: {{ justfile_directory() }}
        containerPath: {{ justfile_directory() }}
      extraPortMappings:
      - {containerPort: 30006, hostPort: 30006, listenAddress: 127.0.0.1}
      - {containerPort: 30080, hostPort: 30080, listenAddress: 127.0.0.1}
      - {containerPort: 30090, hostPort: 30090, listenAddress: 127.0.0.1}
      - {containerPort: 30091, hostPort: 30091, listenAddress: 127.0.0.1}
    EOF
    fi
    restore_context
    # a node that was just started takes some seconds to serve its API, which `kubectl wait`
    # does not wait for
    for _ in $(seq 120); do
        {{ cluster_answers }} && break
        sleep 1
    done
    {{ kubectl }} wait --for=condition=Ready nodes --all --timeout=180s > /dev/null
    # the node pulls from the registry's host port through its container, on kind's network
    if [ "$(docker container inspect -f '{{{{ json .NetworkSettings.Networks.kind }}' {{ registry_container }})" = null ]; then
        docker network connect kind {{ registry_container }}
    fi
    nodes=$({{ self }} _kind-nodes)
    for node in $nodes; do
        docker exec "$node" mkdir -p /etc/containerd/certs.d/{{ registry }}
        printf '[host."http://%s:5000"]\n' {{ registry_container }} \
            | docker exec -i "$node" tee /etc/containerd/certs.d/{{ registry }}/hosts.toml > /dev/null
    done

# The registry declares a volume, which `-v` removes with it.
#
# Remove the kind cluster and its registry.
[group('(6) kind cluster')]
kind-delete:
    kind delete cluster --name {{ kind_cluster }}
    @if docker container inspect {{ registry_container }} > /dev/null 2>&1; then docker rm -f -v {{ registry_container }} > /dev/null; fi

# ---------------------------------------------------------------------------------------
# Guards
# ---------------------------------------------------------------------------------------

# Fail on a storage mode, compute or engine that pfcon's development stack does not have.
[group('helper function')]
check-settings:
    @case '{{ storage }}' in fslink|swift|s3|filesystem|zipfile) ;; *) >&2 echo "unknown storage '{{ storage }}'"; exit 1;; esac
    @case '{{ compute }}' in docker|kubernetes) ;; swarm) >&2 echo "No recipe runs Swarm: pfcon still accepts CONTAINER_ENV=swarm, unsupported."; exit 1;; *) >&2 echo "unknown compute '{{ compute }}'"; exit 1;; esac
    @case '{{ engine }}' in docker|podman) ;; *) >&2 echo "unknown engine '{{ engine }}'"; exit 1;; esac
    @if [ '{{ engine }}' = podman ] && [ '{{ compute }}' = kubernetes ]; then \
        >&2 echo "compute=kubernetes needs Docker, which runs kind: run 'just prefer docker'."; \
        exit 1; \
    fi

# Podman runs containers without its service, so `just test-unit` would pass with the
# tests of tests/compute skipped. `podman info` can report a missing socket as there
# (Podman 5.7), and the socket's file outlives the service: only a request tells. A remote
# Podman, such as Podman Desktop's machine, has its socket in its VM. Rootless Docker has
# no socket at /var/run/docker.sock, where pfcon and tests/compute look for Docker's, and
# its containers cannot write the checkout: it is refused.
#
# Fail unless the engine's socket answers: pfcon runs its jobs through it.
[group('helper function')]
check-socket:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ '{{ engine }}' = docker ]; then
        options=$(docker info --format '{{{{ .SecurityOptions }}' 2> /dev/null) \
            || { >&2 echo "Docker does not answer: start it, or run 'just prefer podman'."; exit 1; }
        case "$options" in
        *name=rootless*)
            >&2 echo "Rootless Docker is not supported: run Docker as root, or rootless Podman ('just prefer podman')."
            exit 1 ;;
        esac
        exit 0
    fi
    if [ -z '{{ socket }}' ]; then
        >&2 echo "Podman does not answer: start it, or run 'just prefer docker'."
        exit 1
    fi
    [ "$(podman info --format '{{{{ .Host.ServiceIsRemote }}')" != true ] || exit 0
    if ! podman --url 'unix://{{ socket }}' version > /dev/null 2>&1; then
        >&2 echo "Podman's service is not running: run 'systemctl --user start podman.service', or 'just prefer docker'."
        exit 1
    fi

# Both Dockerfiles bind-mount pyproject.toml and uv.lock. Buildah before 1.39 (the one in
# Podman before 5.4) leaves bind-mounted files out of its layer cache key, so a rebuild
# after a lock change would keep the old dependencies (containers/buildah#5400).
#
# Fail if the container engine cannot rebuild pfcon's images correctly.
[group('helper function')]
check-builder:
    @if [ '{{ engine }}' = podman ]; then                                                        \
      v="$(podman info --format '{{{{ .Version.Version }} {{{{ .Host.BuildahVersion }}' 2>/dev/null)"; \
      if [ -z "$v" ]; then                                                                       \
        >&2 echo "Cannot tell which Buildah builds pfcon's images: 'podman info' failed.";       \
        exit 1;                                                                                  \
      fi;                                                                                        \
      if [ "$(printf '%s\n' 1.39.0 "${v#* }" | sort -V | head -n 1)" != '1.39.0' ]; then         \
        >&2 echo "Podman ${v% *} (Buildah ${v#* }) is too old to rebuild pfcon's images:"        \
          "Podman 5.4 or above is required, or use Docker ('just prefer docker').";              \
        exit 1;                                                                                  \
      fi;                                                                                        \
    fi

# Kubernetes needs the kind cluster, made from this checkout. The Docker or Podman stack
# needs the host's port 30006, which the cluster takes for pfcon: one address for pfcon,
# whatever runs it. kind runs on Docker, so Docker is asked whatever the engine.
#
# Fail unless the kind cluster runs for compute=kubernetes, and does not run for Docker.
[group('helper function')]
check-cluster:
    #!/usr/bin/env bash
    set -euo pipefail
    if [ '{{ compute }}' = kubernetes ]; then
        {{ self }} _kind-running
        exec {{ self }} _kind-checkout
    fi
    if type docker > /dev/null 2>&1 \
            && [ -n "$(docker ps -q -f name='^{{ kind_cluster }}-control-plane$' 2> /dev/null)" ]; then
        >&2 echo "The kind cluster {{ kind_cluster }} holds port 30006: run 'just kind-delete' first."
        exit 1
    fi

# Build the development image if it is missing.
[group('helper function')]
check-image: check-builder
    @{{ engine }} image inspect {{ pfcon_image }} > /dev/null 2>&1 || {{ build_pfcon_image }}

# ---------------------------------------------------------------------------------------
# Helpers of the kind cluster
# ---------------------------------------------------------------------------------------

# A cluster that kind lists but whose API server does not answer is stopped, as after a
# reboot. The recipes that remove things must not take it for no cluster, and succeed having
# removed nothing.
#
# Print the state of the kind cluster: "running", "stopped" or "absent".
[private]
_kind-state:
    #!/usr/bin/env bash
    set -euo pipefail
    if {{ cluster_answers }}; then echo running; exit 0; fi
    if ! type kind > /dev/null 2>&1; then echo absent; exit 0; fi
    clusters=$(kind get clusters 2> /dev/null) \
        || { >&2 echo "kind cannot list its clusters: is Docker running?"; exit 1; }
    case $'\n'"$clusters"$'\n' in
    *$'\n''{{ kind_cluster }}'$'\n'*) echo stopped ;;
    *) echo absent ;;
    esac

# Fail unless the kind cluster answers, saying whether it is missing or stopped.
[private]
_kind-running:
    #!/usr/bin/env bash
    set -euo pipefail
    state=$({{ self }} _kind-state)
    case $state in
    stopped) >&2 echo "The kind cluster {{ kind_cluster }} does not answer: run 'just kind-create' to start it."; exit 1 ;;
    absent) >&2 echo "No kind cluster {{ kind_cluster }}: run 'just kind-create' first."; exit 1 ;;
    esac

# A loop over `$(kind get nodes ...)` would run zero times, and succeed, when kind fails or
# finds no node: an assignment from this recipe fails instead.
#
# Print the nodes of the kind cluster, or fail if it has none.
[private]
_kind-nodes:
    #!/usr/bin/env bash
    set -euo pipefail
    nodes=$(kind get nodes --name {{ kind_cluster }} 2> /dev/null) \
        || { >&2 echo "kind cannot list the nodes of {{ kind_cluster }}: is Docker running?"; exit 1; }
    if [ -z "$nodes" ]; then
        >&2 echo "The kind cluster {{ kind_cluster }} has no node: run 'just kind-create'."
        exit 1
    fi
    echo "$nodes"

# The node mounts only the checkout that made the cluster. Another checkout's pfcon/ and
# tests/ are not on the node, so pfcon's pod would not start, and `just up` would wait 300 s
# for it.
#
# Fail unless the kind cluster's node mounts this checkout.
[private]
_kind-checkout:
    #!/usr/bin/env bash
    set -euo pipefail
    nodes=$({{ self }} _kind-nodes)
    for node in $nodes; do
        mounts=$(docker container inspect -f '{{{{ range .Mounts }}{{{{ println .Destination }}{{{{ end }}' "$node")
        if ! printf '%s\n' "$mounts" | grep -xF {{ quote(justfile_directory()) }} > /dev/null; then
            >&2 echo "The kind cluster {{ kind_cluster }} was made from another checkout: run 'just kind-delete kind-create' here."
            exit 1
        fi
    done

# ---------------------------------------------------------------------------------------
# compute=docker: Docker or Podman, with Compose
# ---------------------------------------------------------------------------------------

[private]
_up-docker:
    mkdir -p "$STOREBASE"
    {{ compose }} up -d --wait --wait-timeout 180

[private]
_down-docker:
    {{ compose_all }} down

# Only this stack uses the storeBase folder of the checkout. When both engines are installed,
# it can run on the other one, which `down` does not stop: its folder is then left alone.
[private]
_nuke-docker:
    #!/usr/bin/env bash
    set -euo pipefail
    {{ compose_all }} down -v
    other={{ if engine == "docker" { "podman" } else { "docker" } }}
    if type "$other" > /dev/null 2>&1 \
            && [ -n "$("$other" ps -q -f label={{ dev_label }} \
                -f label=com.docker.compose.project.working_dir={{ quote(justfile_directory()) }} 2> /dev/null)" ]; then
        >&2 echo "pfcon's stack runs on $other, on this storeBase: run 'just engine=$other nuke'."
        exit 1
    fi
    {{ self }} _clear-storebase

# The job containers write as root, so a container removes what they left. Under rootless
# Podman the container's root is you, which cannot remove files that the host's root owns,
# such as those a Docker stack left.
[private]
_clear-storebase:
    #!/usr/bin/env bash
    set -euo pipefail
    [ -d "$STOREBASE" ] || exit 0
    rm -rf "$STOREBASE" 2> /dev/null && exit 0
    {{ self }} check-image
    if ! {{ engine }} run --rm -v "$STOREBASE:/storebase:z" {{ pfcon_image }} find /storebase -mindepth 1 -delete; then
        >&2 printf 'Some files of the storeBase are not yours. Remove them with:\n  sudo rm -rf %q\n' "$STOREBASE"
        exit 1
    fi
    rmdir "$STOREBASE"

[private]
_reap-docker:
    #!/usr/bin/env bash
    set -euo pipefail
    jobs=$({{ engine }} ps -aq -f label={{ job_label }})
    [ -z "$jobs" ] || {{ engine }} rm -f $jobs > /dev/null

[positional-arguments]
[private]
_exec-docker +command:
    @{{ compose }} exec {{ if tty == "true" { "" } else { "-T" } }} pfcon "$@"

[positional-arguments]
[private]
_logs-docker *args:
    @{{ compose }} logs "$@" pfcon

# The engine runs the local images: there is nothing to push.
[private]
_push-docker:

[private]
_pull-docker:
    {{ compose }} pull -q --ignore-buildable
    {{ engine }} pull -q {{ plugin_image }}

# Pull the plugin image of the integration tests, unless it is there.
[private]
_plugin-docker:
    @{{ engine }} image inspect {{ plugin_image }} > /dev/null 2>&1 || {{ engine }} pull -q {{ plugin_image }}

# ---------------------------------------------------------------------------------------
# compute=kubernetes: the kind cluster of `just kind-create`
# ---------------------------------------------------------------------------------------

# The node can route its port a moment after the pod is ready: this waits for the host's port.
#
# Deploy the storage service the storage mode needs, then pfcon, and wait until both answer.
[private]
_up-kubernetes:
    #!/usr/bin/env bash
    set -euo pipefail
    case '{{ storage }}' in
    swift|s3)
        {{ self }} kube-manifest {{ storage }} | {{ kubectl }} apply -f -
        {{ kubectl }} rollout status deployment/{{ storage }} --timeout=300s
        ;;
    esac
    {{ self }} kube-manifest pfcon | {{ kubectl }} apply -f -
    {{ kubectl }} rollout status deployment/pfcon --timeout=300s
    for _ in $(seq 30); do
        curl -fsS -o /dev/null http://localhost:30006/api/v1/health/ 2> /dev/null && exit 0
        sleep 1
    done
    >&2 echo "pfcon does not answer at localhost:30006: does the cluster map it? 'just kind-delete kind-create' remakes it."
    exit 1

# pfcon's storeBase volume goes with `nuke`, not here.
[private]
_down-kubernetes:
    #!/usr/bin/env bash
    set -euo pipefail
    state=$({{ self }} _kind-state)
    if [ "$state" = absent ]; then
        echo "No kind cluster {{ kind_cluster }}: nothing to stop."
        exit 0
    fi
    {{ self }} _kind-running
    {{ kubectl }} delete deployment,service -l '{{ kube_selector }}' --ignore-not-found --wait

[private]
_nuke-kubernetes:
    #!/usr/bin/env bash
    set -euo pipefail
    state=$({{ self }} _kind-state)
    [ "$state" != absent ] || exit 0
    {{ self }} _kind-running
    {{ kubectl }} delete persistentvolumeclaim,rolebinding,role,serviceaccount \
        -l '{{ kube_selector }}' --ignore-not-found --wait

[private]
_reap-kubernetes:
    #!/usr/bin/env bash
    set -euo pipefail
    state=$({{ self }} _kind-state)
    [ "$state" != absent ] || exit 0
    {{ self }} _kind-running
    {{ kubectl }} delete jobs -l {{ job_label }} --ignore-not-found --wait

[positional-arguments]
[private]
_exec-kubernetes +command:
    @{{ kubectl }} exec {{ if tty == "true" { "-it" } else { "-i" } }} deploy/pfcon -- "$@"

[positional-arguments]
[private]
_logs-kubernetes *args:
    @{{ kubectl }} logs "$@" deploy/pfcon

# A node keeps a `:dev` image it pulled once, so the deployment names the pushed images by
# digest (`_kube-image`): a rebuilt image always runs.
#
# Push the development images to the registry of the kind cluster.
[private]
_push-kubernetes:
    #!/usr/bin/env bash
    set -euo pipefail
    if ! curl -fsS -o /dev/null --connect-timeout 2 http://{{ registry }}/v2/; then
        >&2 echo "No registry at {{ registry }}: run 'just kind-create' first."
        exit 1
    fi
    for image in {{ pfcon_image }} {{ opjob_image }}; do
        target={{ registry }}/${image#localhost/}
        docker tag "$image" "$target"
        docker push --quiet "$target"
    done

# pfcon's own images come from the registry; the storage service's are in its manifest.
#
# Pull the plugin image of the integration tests and the storage service's into the node.
[private]
_pull-kubernetes:
    #!/usr/bin/env bash
    set -euo pipefail
    {{ self }} _kind-running
    images='{{ plugin_image }}'
    case '{{ storage }}' in
    swift|s3) images="$images $(sed -n 's/^ *image: *\([^ #"]*\).*/\1/p' kubernetes/{{ storage }}.yaml)" ;;
    esac
    nodes=$({{ self }} _kind-nodes)
    for node in $nodes; do
        for image in $images; do
            docker exec "$node" crictl pull "$image" > /dev/null
        done
    done

# Pull the plugin image of the integration tests into the node, unless it is there.
[private]
_plugin-kubernetes:
    #!/usr/bin/env bash
    set -euo pipefail
    {{ self }} _kind-running
    nodes=$({{ self }} _kind-nodes)
    for node in $nodes; do
        docker exec "$node" crictl inspecti -q {{ plugin_image }} > /dev/null 2>&1 \
            || docker exec "$node" crictl pull {{ plugin_image }} > /dev/null
    done

# The registry says which digest its tag points to: the image `just build` pushed last.
#
# Print the reference by digest of a development image in the kind cluster's registry.
[private]
_kube-image image:
    #!/usr/bin/env bash
    set -euo pipefail
    name=$(echo '{{ image }}' | sed 's|^localhost/||')
    repository=${name%:*} tag=${name##*:}
    digest=$(curl -fsSI --connect-timeout 2 \
        -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.oci.image.manifest.v1+json' \
        -H 'Accept: application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json' \
        "http://{{ registry }}/v2/$repository/manifests/$tag" 2> /dev/null \
        | tr -d '\r' | awk -F': ' 'tolower($1) == "docker-content-digest" { print $2 }' || true)
    if [ -z "$digest" ]; then
        >&2 echo "No $name in the registry at {{ registry }}: run 'just compute=kubernetes storage={{ storage }} build'."
        exit 1
    fi
    echo "{{ registry }}/$repository@$digest"

# Print a Kubernetes manifest of kubernetes/ with its variables filled in, e.g. `just kube-manifest pfcon`.
[group('helper function')]
kube-manifest name:
    #!/usr/bin/env bash
    set -euo pipefail
    pfcon_ref=$({{ self }} _kube-image {{ pfcon_image }})
    opjob_ref=$({{ self }} _kube-image {{ opjob_image }})
    export PFCON_IMAGE="$pfcon_ref" PFCON_OP_IMAGE="$opjob_ref"
    envsubst '${PFCON_IMAGE} ${PFCON_OP_IMAGE} ${PFCON_INNETWORK} ${STORAGE_ENV} ${SOURCEDIR} ${JOB_LABELS}' \
        < kubernetes/{{ name }}.yaml
