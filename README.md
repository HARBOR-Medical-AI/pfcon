# ![ChRIS logo](https://raw.githubusercontent.com/HARBOR-Medical-AI/ChRIS_ultron_backEnd/master/docs/assets/logo_chris.png) pfcon

[![CI](https://github.com/HARBOR-Medical-AI/pfcon/actions/workflows/ci.yml/badge.svg)](https://github.com/HARBOR-Medical-AI/pfcon/actions/workflows/ci.yml)
[![Docker Image Version](https://img.shields.io/docker/v/fnndsc/pfcon?sort=semver)](https://hub.docker.com/r/fnndsc/pfcon)
[![License](https://img.shields.io/github/license/HARBOR-Medical-AI/pfcon.svg)](./LICENSE)

_pfcon_ is the "compute resource" service of a _ChRIS_ backend
([CUBE](https://github.com/HARBOR-Medical-AI/ChRIS_ultron_backEnd)). It is a
[FastAPI](https://fastapi.tiangolo.com/) application, served by
[gunicorn](https://gunicorn.org/)'s ASGI worker. It runs _ChRIS_ plugins as
containers on Docker, Podman or Kubernetes, and stages their data.

## TL;DR

With Docker or Podman, [Docker Compose](https://docs.docker.com/compose/) and
[just](https://just.systems/) 1.29 or above installed, run

```shell
git clone https://github.com/HARBOR-Medical-AI/pfcon.git
cd pfcon
just code-setup   # once: each push then runs CI's checks first
just
```

pfcon's API is now at http://localhost:30006/api/v1/, and `just` follows its logs. In
development mode, as here, pfcon describes its API at http://localhost:30006/docs. In another
terminal:

```shell
curl http://localhost:30006/api/v1/health/
just test-all     # the unit tests, then the integration tests of the running stack
just nuke         # stop it and remove its data
```

## Introduction

pfcon is deployed either "in-network", with direct access to the storage that _CUBE_ uses,
or "out-of-network":

- **In-network**: _CUBE_ and pfcon share the storage. With `fslink`, Swift or S3, a copy
  step first puts a job's input into a folder of the job in the "storeBase", pfcon's storage
  space. Then the plugin runs. With Swift or S3, an upload step then sends the output back.
  Each of these steps runs in a container of its own. With `filesystem` there is no copy:
  the plugin reads its input where _CUBE_ keeps it.
- **Out-of-network**: _CUBE_ sends a job's input as a zip file in the request, and downloads
  its output as a zip file once the job is finished.

The storage modes (`STORAGE_ENV`):

| Mode | Deployment | Data |
|---|---|---|
| `fslink` | in-network | a POSIX filesystem that _CUBE_ shares |
| `filesystem` | in-network | the same, without _ChRIS_ links or several input folders, but faster |
| `swift` | in-network | Swift object storage |
| `s3` | in-network | S3 object storage, such as MinIO |
| `zipfile` | out-of-network | zip files in the requests |

A _ChRIS_ link is a `.chrislink` file that points to another folder of _CUBE_'s storage.
pfcon follows it when it copies a job's input, in every mode but `filesystem`.

The copy, upload and delete steps run in "op-job" containers, from the small `pfconopjob`
images.

[Client Request/Response Flow](req_resp_flow.md) describes the HTTP calls of each mode, and
[python-pfconclient](https://github.com/FNNDSC/python-pfconclient) is a Python client of
the API.

## Development

Development is mainly supported on Linux. macOS works too, with Docker Desktop.

Install Docker (version 27 or above, not rootless) or Podman (version 5.4 or above, rootless
or not), Docker Compose, and
[just](https://github.com/casey/just?tab=readme-ov-file#installation) 1.29 or above.
Distribution packages of just can be older: `just --version` tells. For Kubernetes,
install [kind](https://kind.sigs.k8s.io/) 0.33 or above, `kubectl` and `envsubst` too.
`envsubst` comes with GNU gettext: `apt install gettext-base` on Ubuntu, and
`brew install gettext` on macOS. The recipes run kind on Docker: with Podman installed too,
run `just prefer docker` first.

### Settings

Three settings choose the stack. Give them on the command line, or keep them in a file of
the checkout:

| Setting | Values | Command line | Kept by |
|---|---|---|---|
| Storage | `fslink` (default), `swift`, `s3`, `zipfile`, `filesystem` | `just storage=swift up` | `just set-storage swift`, in `.storage` |
| Compute | `docker` (default), `kubernetes` | `just compute=kubernetes up` | `just set-compute kubernetes`, in `.compute` |
| Engine | Podman if it is installed, else Docker | `just engine=docker up` | `just prefer docker` or `just prefer podman`, in `.preference` |

Compute `docker` means the engine, whether Docker or Podman. `just unset-storage`,
`just unset-compute` and `just unset-preference` go back to the default.

### Recipes

| Recipe | What it does |
|---|---|
| `just`, `just dev` | `up`, then follow pfcon's logs |
| `just up` | build the images, start the stack and wait until pfcon answers |
| `just down` | stop the stack |
| `just nuke` | `down`, then remove the stack's jobs, its volumes and its storeBase |
| `just test-unit` | every test but the integration suites, with no stack |
| `just test-integration` | `up`, then the integration tests of the storage mode, in the running pfcon |
| `just test-all` | `test-unit`, then `test-integration` |
| `just test <args>` | pytest with these arguments in the running pfcon, e.g. `just test tests/test_resources_fslink.py -k links` |
| `just build`, `just pull` | build the images; pull the images of the stack and of the plugin the tests run |
| `just logs`, `just bash`, `just exec <command>` | pfcon's logs (`just logs -f` follows them), a shell, or a command, in the running pfcon |
| `just dev-run <command>` | a command in the development image, as yourself, with the checkout at `/app` |
| `just docker-compose <args>` | `docker compose` or `podman compose` on the stack, e.g. `just storage=swift docker-compose logs swift_service` |
| `just lock`, `just lock-upgrade <package>`, `just lock-check` | refresh `uv.lock`, bump one package, check the lock |
| `just check`, `just format`, `just lint-fix` | CI's checks of the code; apply Ruff's style; apply Ruff's fixes (see below) |
| `just code-setup` | turn on the pre-push hook, which runs `just check` |
| `just kind-create`, `just kind-delete` | the kind cluster and its registry, for Kubernetes |

`just --list` lists them all. Every recipe exits with the status of what it ran, so a failing
test fails its recipe.

`pfcon/` and `tests/` are bind-mounted into the running pfcon, so an edit to pfcon's server or
to the tests needs no rebuild: the server starts again by itself, and `just test <args>` runs
the tests again. The op-job images hold their own
copy of `pfcon/worker.py`, `pfcon/*_worker.py` and `pfcon/storage/`: after an edit there, run
`just up`, which rebuilds the images and, on kind, deploys them again. `just test-unit` rebuilds the
development image itself. `just test-integration` runs the integration suite of the storage
mode. `filesystem` has none of its own: it runs fslink's, which tests fslink storage. The
integration suites carry the pytest mark `integration`, and `just test-unit` runs every other
test: a new test file runs there unless it carries the mark. To run
one unit test without a stack, use `just dev-run python -m pytest tests/test_resources_mocked.py -k <name>`.

The job containers write the storeBase (`CHRIS_REMOTE_FS/`) as root. `just nuke` removes it
from a container, with no `sudo`. Rootless Podman cannot remove files that the host's root
owns, such as those a Docker stack left. Remove them once with `sudo rm -rf CHRIS_REMOTE_FS`.

The stack can run beside _CUBE_'s on the same engine. Its ports differ, and its pfcon finds
its own container by the label `org.chrisproject.role=pfcon-dev`. `just nuke` removes only
the jobs that this stack labelled.

### Kubernetes

The Kubernetes recipes run on a [kind](https://kind.sigs.k8s.io/) cluster of their own,
`pfcon-k8s`. The recipes run kind on Docker:

```shell
just kind-create                                 # about a minute
just compute=kubernetes up test-integration      # `just set-compute kubernetes` keeps compute=kubernetes
just compute=kubernetes nuke
just kind-delete                                 # before you use the Docker stack again
```

- **The cluster** mounts the checkout that made it at the same path, so pfcon's pod runs your
  code. The recipes refuse a cluster made from another checkout. The cluster's registry at
  `localhost:30500` holds the development images, which `just up` deploys by digest.
- **The host** reaches pfcon at `localhost:30006`, whether pfcon runs on Docker, Podman or
  kind. Swift answers at `localhost:30080`, and MinIO at `localhost:30090` (its console at
  `30091`). These ports listen on 127.0.0.1 only. The Docker or Podman stack uses the same
  ports, so it cannot run while the cluster does. That stack's `just up` stops with a message
  until `just kind-delete`, and `just kind-create` stops until `just compute=docker down`.
- **Your other clusters** are safe. Every `kubectl` call of the recipes that reaches a
  cluster names the kind cluster's context. `just kind-create` puts back the context that was
  current. Docker Desktop's own Kubernetes is not this cluster.

After a reboot, run `just kind-create` again: it starts the stopped cluster. Until then,
the Kubernetes recipes stop with a message, `just nuke` included. After `just kind-delete`,
run `just unset-compute` if you had run `just set-compute kubernetes`.

### Podman

Rootless Podman is supported, except for Kubernetes: the recipes run kind on Docker.

Podman must be version 5.4 or above. The Dockerfiles bind-mount `pyproject.toml` and
`uv.lock`. Older Podman reuses a stale cached layer after they change, so a rebuild would
silently keep the old dependencies. `just build` refuses older Podman.

Install `docker-compose` for Podman to use, _not_ `podman-compose`, which lacks features
(issues [#575](https://github.com/containers/podman-compose/issues/575) and
[#866](https://github.com/containers/podman-compose/issues/866)). `podman compose` runs
`docker-compose` when it finds it, and `PODMAN_COMPOSE_PROVIDER` pins the choice.

Podman's service must run, because pfcon runs its jobs through the service's socket. On
Linux, run

```shell
systemctl --user start podman.service
```

On an SELinux host, such as Fedora, SELinux keeps a container from using the engine's
socket. So pfcon's container, and `just test-unit`'s, run with SELinux labelling turned off
(`label=disable`). No CI job runs on such a host.

If both Podman and Docker are installed, Podman is used by default. To choose, run

```shell
just prefer podman  # or
just prefer docker
```

On Ubuntu 26.04, `just down` or `just nuke` can fail with "rootless netns: kill network
process: permission denied". The AppArmor profile of `pasta` does not let it receive a signal
from Podman ([Debian bug 1100135](https://bugs.debian.org/1100135)). Add the missing rule
(running this again changes nothing):

```shell
profile=/etc/apparmor.d/usr.bin.pasta
if ! grep -q 'peer=podman' "$profile"; then
  sudo sed -i 's|^}|  signal (receive) peer=podman,\n}|' "$profile"
  sudo apparmor_parser -r "$profile"
fi
```

The profile belongs to the `passt` package. If an update asks whether to keep your edit and
you take the package's version, the rule is gone: run the commands again.

Under rootless Podman, `just uv` and `just dev-run` run their container as `root`, not as
your UID and GID. Podman maps that `root` to your own user on the host. Any other user would
map to a subordinate UID, which cannot write into your checkout.

Rootless Podman can set the jobs' resource limits only when systemd delegates the CPU and
memory controllers to your user. See
[Podman's troubleshooting guide](https://github.com/containers/podman/blob/v5.7.0/troubleshooting.md#26-running-containers-with-resource-limits-fails-with-a-permissions-error).

### Dependencies and editors

Dependencies are managed with [uv](https://docs.astral.sh/uv/), and the resolved versions
are committed in `uv.lock`. Change a version constraint in `pyproject.toml`, then refresh the
lock:

```shell
just lock                       # re-resolve
just lock-upgrade kubernetes    # bump a single dependency
just lock-check                 # fail if the lock is stale (also runs in CI)
just build                      # the images install the lock's versions
```

The lock recipes run uv in a throwaway container, so they need no local uv. With
[uv installed](https://docs.astral.sh/uv/getting-started/installation/), `uv sync` gives the
checkout a `.venv` for your editor, on Linux and on macOS. `.python-version` asks for Python
3.13, the images' Python.

The op-job images install the storage client of their mode at the versions of the lock:
the `swift` and `s3` dependency groups name them. The `swift` group also names `urllib3`,
whose errors `pfcon/storage` imports.

### Check your changes before pushing

CI's `Checks` job runs four checks on every pull request against master. Format and lint
read every Python file git lists. Typecheck reads the folders that `[tool.mypy]` names.
Run them before you push:

```shell
just check                # the four below; each runs even when one before it failed
just format-check         # Ruff's default style; `just format` applies it
just lint                 # Bandit, pyflakes, dodgy and Pylint as Codacy runs them for
                          #   CUBE, and the docstring and comment rules; `just lint-fix`
                          #   fixes some
just typecheck            # mypy, with the settings of [tool.mypy] in pyproject.toml
just scripts-test         # scripts/test_*.py: the tests of the checks' scripts
```

`just check` builds the development image first, so the checkers are those of the lock.
The single checks use the image there is: if one says a tool is missing, `just check`
builds a new one.

`just code-setup`, run once per clone, turns on a pre-push hook (`.githooks/pre-push`), and
git then ignores this clone's `.git/hooks`. The hook runs `just check`;
`git push --no-verify` skips it. The checks read the checked-out tree, not the commits a
push sends. So push what is checked out, and commit or stash (`git stash -u`) other
changes first.

The rules of comments and docstrings are in `CLAUDE.md`. Rewrite a text that breaks them:
they are never silenced. Silence a false positive of another tool as the code does, e.g.
`# nosec B105 - a development value` for Bandit.

`just audit` lists the known advisories of the locked packages. CI runs it daily and on
lockfile changes, without blocking a merge.

The checkers, and the scripts of `scripts/`, started as _CUBE_'s. pfcon changes them as
its own needs require. A new Ruff, mypy or Pylint can fail every pull request: bump one
with `just lock-upgrade <tool>`, and fix what it reports in the same pull request.

### Swarm

pfcon still accepts `CONTAINER_ENV=swarm`, but it is unsupported: no recipe or CI job runs it.
Its copy and upload jobs do not join pfcon's network, unlike Docker's. So they cannot reach a
Swift or S3 service that only that network resolves, such as the development stack's.

## Configuration

pfcon is configured by environment variables; `pfcon/config.py` reads them.

### How pfcon is served

pfcon is an ASGI application, `pfcon.asgi:application`. The image serves it with gunicorn's
own ASGI worker:

```shell
gunicorn --bind 0.0.0.0:5005 --worker-class asgi --workers 4 --no-control-socket pfcon.asgi:application
```

- **A request that waits runs in a thread.** pfcon's calls to Docker, Kubernetes and the
  storeBase block. So each job request runs in a thread, up to 40 of them in each worker: four
  workers answer 160 requests at once.
- **Each worker keeps its clients of Docker, Podman or Kubernetes,** with a connection for
  each of its 40 threads. The worker's first request that looks up or schedules a job makes
  them, and the worker closes them when it stops gracefully. A request then opens no
  connection when one is free. With an engine behind TCP, pfcon keeps 10 connections, and
  logs a warning for each one past them. The client keeps the API version that it agreed
  with Docker or Podman when it was made: after an upgrade of the engine that drops that
  version, restart pfcon.
- **`/health/` takes no thread.** It answers while all 40 threads of its worker wait for the
  cluster, as a readiness probe needs.
- **`GUNICORN_CMD_ARGS` adds gunicorn's options,** such as `--log-level=debug`. An option of
  the command wins over it: to change `--workers`, change the command. The image sets the
  variable to `--no-control-socket`, and a value of your own replaces that: keep the option
  in it.
- **A request that takes long has no time limit.** With this worker, `--timeout` ends a
  worker whose event loop is stuck. It also ends a wait of that length, 30 s by default, for
  more of a request's body.
- **A command that names `pfcon.wsgi:application` still works,** as _CUBE_'s does:
  `gunicorn ... pfcon.wsgi:application`. gunicorn's sync workers then serve the same
  application, one request at a time in each worker, with `--timeout` as that request's
  limit. Its adapter reads a body by its `Content-Length`: it takes none that is sent in
  chunks. Each worker makes its clients when a request first needs them there too, and
  keeps them until it ends: a2wsgi runs no lifespan. Prefer
  `--worker-class asgi` with `pfcon.asgi:application`.
- **In development mode, pfcon describes its API** at `/docs` and `/openapi.json`: that is
  any `APPLICATION_MODE` but `production`, which serves neither.
- **pfcon logs an error that it did not expect,** with its traceback, and answers a 500.

### How storage works

pfcon manages data in a folder known as the "storeBase", a storage space visible to every
node of your compute cluster. pfcon must see it at `STOREBASE_MOUNT`.

- **Docker and Podman**, on a single machine: use a local volume, with
  `COMPUTE_VOLUME_TYPE=docker_local_volume` and `VOLUME_NAME=...`.
- **A host folder** that every node mounts at the same path, with
  `COMPUTE_VOLUME_TYPE=host` and `STOREBASE=...`. The development stack uses the checkout's
  `CHRIS_REMOTE_FS/` this way.
- **Kubernetes**: use a single PersistentVolumeClaim, with
  `COMPUTE_VOLUME_TYPE=kubernetes_pvc` and `VOLUME_NAME=...`.

### Environment variables

| Variable | Description |
|---|---|
| `APPLICATION_MODE` | `production` (the default) reads the secrets below. Any other value selects the development settings, with the fixed credentials `pfcon` / `pfcon1234`. `python -m pfcon` defaults to `dev` |
| `SECRET_KEY` | the key that signs pfcon's tokens. pfcon refuses to start with an empty one. Give it 32 bytes or more, as RFC 7518 asks for HS256 |
| `PFCON_USER` | pfcon's auth user |
| `PFCON_PASSWORD` | pfcon's auth user's password |
| `PFCON_INNETWORK` | (bool) whether pfcon is deployed "in-network": `true` for every storage mode but `zipfile`, which needs `false` (default: `false`) |
| `STORAGE_ENV` | one of: `swift`, `s3`, `fslink`, `filesystem`, `zipfile` (default: `swift` in-network, `zipfile` out-of-network) |
| `STOREBASE_MOUNT` | where pfcon sees the storeBase (default: `/var/local/storeBase`) |
| `PFCON_OP_IMAGE` | image of the op-job containers (default: `ghcr.io/fnndsc/pfconopjob`). With `swift` or `s3`, use `ghcr.io/fnndsc/pfconopjob-swift` or `-s3` |
| `CONTAINER_ENV` | one of: `docker`, `kubernetes` and `swarm`, which is unsupported; `podman` is an alias of `docker` (default: `docker`) |
| `COMPUTE_VOLUME_TYPE` | one of: `host`, `docker_local_volume`, `kubernetes_pvc` (default: `docker_local_volume` for `docker`, `kubernetes_pvc` for `kubernetes`) |
| `STOREBASE` | required with `COMPUTE_VOLUME_TYPE=host`: the host's path of the storeBase, which job containers mount. pfcon must see the same folder at `STOREBASE_MOUNT` |
| `VOLUME_NAME` | name of the storeBase volume: the PersistentVolumeClaim, required with `kubernetes_pvc`; or the local volume, optional with `docker_local_volume`, where pfcon otherwise finds it through `PFCON_SELECTOR` |
| `PFCON_SELECTOR` | label of pfcon's own container (default: `org.chrisproject.role=pfcon`). On Docker and Podman, pfcon's Swift and S3 copy and upload jobs start on the networks of the container with this label. With `docker_local_volume`, it also finds the storeBase volume there |
| `CONTAINER_USER` | job container user in the form `UID:GID`, may be a range for random values |
| `ENABLE_HOME_WORKAROUND` | if set to `yes`, set the job environment variable `HOME=/tmp` |
| `SHM_SIZE` | size of `/dev/shm` in mebibytes (Docker, Podman and Kubernetes only) |
| `JOB_LABELS` | CSV list of `key=value` pairs, labels to apply to job containers |
| `JOB_LOGS_TAIL` | (int) the number of lines of a job's logs that pfcon returns (default: 1000) |
| `IGNORE_LIMITS` | if set to `yes`, set no resource limits on job containers (Docker and Podman only) |
| `OP_JOB_CPU_LIMIT` | CPU limit of each copy, upload and delete job, in millicores (default: 1000). The plugin's limit does not apply to these jobs |
| `OP_JOB_MEMORY_LIMIT` | memory limit of each copy, upload and delete job, in mebibytes (default: 256). The plugin's limit does not apply to these jobs |
| `REMOVE_JOBS` | if set to `no`, pfcon does not delete jobs (for debugging) |

`COMPUTE_VOLUME_TYPE` must suit `CONTAINER_ENV`, or pfcon refuses to start: `docker` takes
`docker_local_volume` or `host`, `kubernetes` takes `kubernetes_pvc`, and `swarm` takes
`host`.

On Kubernetes, each copy, upload and delete job also reserves both limits: it starts only
on a node with that much CPU and memory free. Kubernetes kills a job that goes over its
memory limit, and tries it again up to 3 times. Docker and Podman do not kill it. The
default memory suits jobs of any size: with less, a copy of many small files may be
killed. On a small cluster you can lower the CPU limit. But at 500 millicores, many small
files can take 3 times as long.

In production, pfcon reads the credentials of its object storage:

| Storage | Variables |
|---|---|
| `swift` | `SWIFT_AUTH_URL`, `SWIFT_USERNAME`, `SWIFT_KEY`, `SWIFT_CONTAINER_NAME` |
| `s3` | `S3_ENDPOINT_URL`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_BUCKET_NAME`, `S3_REGION_NAME` (default: `us-east-1`) |

#### `COMPUTE_VOLUME_TYPE=host`

Set `STOREBASE` to a mount point path on the host(s).

#### `COMPUTE_VOLUME_TYPE=docker_local_volume`

For single-machine instances, use a Docker or Podman local volume as the storeBase. The
volume must exist before pfcon starts. It is identified in one of two ways:

- manually, by its name in `VOLUME_NAME`;
- automatically: pfcon inspects the container labelled with `PFCON_SELECTOR` and selects the
  source of its mount at `STOREBASE_MOUNT`.

#### `COMPUTE_VOLUME_TYPE=kubernetes_pvc`

`VOLUME_NAME` must be the name of a `PersistentVolumeClaim` configured as `ReadWriteMany`.
Where the volume is only writable by a specific UNIX user, such as a volume backed by NFS,
`CONTAINER_USER` can be used as a workaround.

### Kubernetes options

pfcon needs Kubernetes 1.28 or later, and 1.31 or later is better:

- Kubernetes starts a copy, upload or delete job again when its pod was evicted, deleted or
  killed. Before 1.28, the new pod would start while the old one still writes to the same
  folder.
- Before 1.31, the container of a failed plugin can still write for up to 30 seconds after
  pfcon reports the job as finished. pfcon does not start that plugin again before its
  container has ended. But its output may still change when it is listed or uploaded.

A deleted job stays in Kubernetes until its pods have ended, and the cluster's garbage
collector then removes it. If pfcon answers every job that is posted again with a `409`, look
at that collector, a part of `kube-controller-manager`.

Applicable when `CONTAINER_ENV=kubernetes`:

| Variable | Description |
|---|---|
| `JOB_NAMESPACE` | Kubernetes namespace for created jobs (default: `default`) |
| `NODE_SELECTOR` | pod `nodeSelector`, as a CSV list of `key=value` pairs |
| `IMAGE_PULL_SECRETS` | comma-separated names of the image pull secrets of job pods |

### Container user security

Setting an arbitrary container user, e.g. with `CONTAINER_USER=123456:123456`, increases
security but makes (unsafely written) _ChRIS_ plugins fail. In some cases,
`ENABLE_HOME_WORKAROUND=yes` gets the plugin to work without a change to its code.

A random container user, with `CONTAINER_USER=1000000000-2147483647:1000000000-2147483647`,
is possible. But pfcon's own UID never changes, so this breaks everything.

### Unsupported combinations

pfcon's configuration attempts to provide one interface across very different systems, and
some combinations of options are unsupported:

- `IGNORE_LIMITS=yes` only works with `CONTAINER_ENV=docker`.
- `JOB_LABELS=...` only works with `CONTAINER_ENV=docker` and `CONTAINER_ENV=kubernetes`.
- `COMPUTE_VOLUME_TYPE=host` is not supported for Kubernetes.
