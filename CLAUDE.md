# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What is pfcon

`pfcon` is a Flask / flask-restful REST API that acts as the "compute resource" service for a ChRIS backend ([CUBE](https://github.com/HARBOR-Medical-AI/ChRIS_ultron_backEnd)). It schedules ChRIS plugin containers (and auxiliary data-operation containers) on Docker/Podman, Swarm or Kubernetes, and stages job data in a shared "storeBase". The typical production setup is Kubernetes + in-network `fslink` storage. The full HTTP request/response sequence for each storage mode is documented in `req_resp_flow.md`.

## Commands

Development runs through **just** 1.29 or above (`justfile`), which wraps `docker compose` / `podman compose` and `kubectl`. Dependencies are managed with **uv**: `pyproject.toml` holds lower bounds and `uv.lock` the exact versions. The images install the lock (`uv sync --locked`), so a stale lock fails their build. `just lock`, `just lock-upgrade <package>` and `just lock-check` run uv in a throwaway container. `uv sync` gives a `.venv` for editors, on macOS too, but the tests run in containers.

Three settings choose the stack, on the command line (`just storage=swift up`) or kept in a file:
- `storage`: `fslink` (default), `swift`, `s3`, `zipfile` or `filesystem`. `just set-storage` keeps it in `.storage`.
- `compute`: `docker` (default; it means the engine, Docker or Podman) or `kubernetes`. `just set-compute` keeps it in `.compute`.
- the engine: Podman if installed, else Docker. `just prefer docker|podman` keeps it in `.preference`.

```bash
just check                                       # CI's Checks: format-check, lint, typecheck, scripts-test
just format; just lint-fix                       # apply Ruff's style; apply Ruff's fixes for what lint reports
just test-unit                                   # every test but the integration suites, no stack
just storage=fslink up test-integration nuke     # start the stack, run its integration suite, remove everything (no nuke if a test fails)
just storage=swift up                            # start pfcon (+ Swift); pfcon answers at localhost:30006
just test tests/test_resources_mocked.py::TestCopyJobList::test_get_returns_server_info   # pytest in the running pfcon
just logs -f; just bash; just exec <command>     # the running pfcon
just dev-run <command>                           # a command in the dev image, as you, checkout at /app
just docker-compose <args>                       # compose on the stack, e.g. `just storage=swift docker-compose logs swift_service`
just down; just nuke                             # stop; stop and remove jobs, volumes and the storeBase

# Kubernetes: a kind cluster of the recipes' own (pfcon-k8s, registry localhost:30500), Docker only
just kind-create
just compute=kubernetes storage=fslink up test-integration nuke
just kind-delete                                 # the Docker stack needs port 30006 back
```

- `pfcon/` and `tests/` are bind-mounted into the running pfcon (a `hostPath` on kind), so edits to pfcon's server and to the tests need no rebuild. The op-job images copy `pfcon/worker.py`, `pfcon/*_worker.py` and `pfcon/storage/`: after an edit there, or to a Dockerfile, `pyproject.toml` or `uv.lock`, run `just up`, which rebuilds the images and, on kind, deploys them again. `just test-unit` rebuilds the development image itself.
- `tests/compute/test_kubernetesmgr_responses.py` feeds the real kubernetes client canned API responses, written in the API server's JSON shape, most of them through a fake HTTP layer. Extend it when pfcon reads a new field of a Job or a pod.
- Local images are `localhost/fnndsc/pfcon:dev` and `localhost/fnndsc/pfconopjob[-swift|-s3]:dev`. On Kubernetes, `just build` pushes them to the kind registry and the deployment names them by digest.
- Every `kubectl` call of the recipes that reaches a cluster passes `--context kind-pfcon-k8s`: never use the current context, which may be another cluster. The recipes refuse a kind cluster made from another checkout.
- The dev stack labels its jobs `org.chrisproject.pfcon_dev=job` (`JOB_LABELS`), and `just nuke` removes only those. Never reap by `org.chrisproject.job_type`: every pfcon puts it on every job, CUBE's included.
- The dev pfcon container carries the label `org.chrisproject.role=pfcon-dev`, which its `PFCON_SELECTOR` names, so its Swift and S3 jobs join its own network. CUBE's pfcon is `org.chrisproject.role=pfcon`. So CUBE's stack can run on the same engine.
- The dev pfcon container and `just test-unit` run with `label=disable`, so that they can use the engine's socket on an SELinux host. No CI job runs on such a host.
- The kind recipes tell a stopped cluster (after a reboot) from a missing one: `down`, `nuke` and `reap-jobs` fail on a stopped one, and `just kind-create` starts it.
- Under rootless Podman, `dev-run` and `uv` run as root, which rootless Podman maps to your user. Podman's service must run (`systemctl --user start podman.service`); `just` refuses otherwise, and refuses Kubernetes. It refuses rootless Docker, which has no socket at `/var/run/docker.sock`, where pfcon and `tests/compute` look for Docker's.
- pfcon still accepts `CONTAINER_ENV=swarm`, but it is unsupported: no recipe or CI job runs it.
- The checks (`scripts/lint.py`, `comments.py`, `edit_hook.py`) started as CUBE's. pfcon changes them, and its checkers' versions, as its own needs require. Format and lint read every Python file git lists; mypy checks `pfcon` and `scripts`, not the tests. `just check` builds the dev image first. `just code-setup` turns on `.githooks/pre-push`, which runs `just check`. `.claude/settings.json` runs `scripts/edit_hook.py` on each Python file you edit: fix what it reports at once.
- Bandit's findings outside the tests are fixed, or marked `# nosec <ID> - <reason>` (dodgy's with `# noqa` too). Never silence the comment rules: rewrite the text, or fix a rule that misfires in `scripts/comments.py`.

Test suites:
- `tests/test_resources_mocked.py` uses a mocked compute manager and a temporary storeBase. It needs no Docker daemon and is the place for most API/resource unit tests.
- `tests/test_job_steps.py`, on the base class of those tests (`NewResourcesTestBase`), checks in every storage mode the whole job that each step schedules, the server info against the steps that pfcon skips, and the output of a plugin job. It also tests the paths and job ids that pfcon refuses, and what it logs.
- `tests/test_resources_{fslink,swift,s3,zipfile}.py` are integration tests. They schedule real containers through the running stack's compute; each builds its app with its own `STORAGE_ENV`, except zipfile's server-info test, which checks the stack's own settings. `just test-integration` picks the suite of the stack's storage mode. `filesystem` has none: it runs fslink's, which tests fslink storage. Each suite carries the pytest mark `integration` (`pytestmark`, registered in `tests/conftest.py`). `just test-unit` runs every test without it, so a new test file runs there unless it is marked. A marked suite's stack-free classes, such as fslink's output-sanitization tests, run with their suite only, as before. The fslink, Swift and S3 suites share the copy-job tests of `tests/linked_copy_jobs.py` (`LinkedFolderCopyJobs`), a mixin that each test case completes with its storage's `put_file` and `remove_tree`. Its base, `CopyJobs`, holds the helpers of any copy-job test: to post one, wait for it and see its files. Its jobs include a cycle of links and a link path with a `..` name, which must fail with their error in the job's logs. fslink's suite also runs its symbolic-link cases as copy jobs: a symbolic link to another user's file in an input, and an output folder replaced by one. On kind, it also shows that Kubernetes starts a killed job again, and not one that failed (`TestRestartedJobs`). `TestInterruptedCopyJobs` ends a running copy with a SIGTERM, on kind by deleting its pod, or deletes the job and posts it again: each time, every file must be whole. Only the tests delete a pod: the role `pfcon-tests` of `kubernetes/pfcon.yaml` gives that right to the dev pfcon's service account, which they share. Swift and S3 take `ObjectCopyJobs`, which adds an input with folder markers and a sibling whose name starts alike. The Swift and S3 suites also run the managers' path and transfer contracts (`tests/path_contract.py`, `tests/transfer_contract.py`) on the stack's Swift and MinIO.
- `tests/compute/` holds compute-manager unit tests. The `docker_client` and `podman_client` fixtures skip when no daemon or socket is available. `podman_client` takes the socket of `CONTAINER_HOST`, else the rootless one: `just test-unit` sets it under Podman, so the Podman tests run there and skip on Docker.
- `tests/storage/` holds unit tests of the storage managers: their listings, retries and transfers. CUBE's path contract (`tests/path_contract.py`) and pfcon's transfer contract (`tests/transfer_contract.py`) run there on an object store kept in memory (`memory_storage.py`, CUBE's `MemoryStorage`), and on in-memory Swift and S3 clients. A real botocore client on a `Stubber` checks S3's requests against botocore's model. The manager tests that come from CUBE keep its class and test names, so that a test ports as a diff. Only CUBE's tests of `walk` became tests of `tree`, and those of copies tests of the transfers. pfcon's own tests sit in classes and functions of their own. `tests/storage/` also holds:
  - the tests of CUBE's path helpers and `each_at_once`, and of pfcon's `plain_path` and `in_a_tree`;
  - `test_plain_fs.py`: `FilesystemManager` on a temporary folder, with CUBE's path contract, and symbolic links in a tree, at a path or above it, put in place during a walk or after it. Also FIFOs, unreadable folders, file modes, chunked copies, open descriptors, folders of several pages, and `remove_tree`;
  - `test_input_links.py`: how fslink, Swift, S3 and zipfile stage a job's input, on a temporary storeBase and the in-memory store. That covers its files, sibling paths, folder markers, the folders its ChRIS links lead to, symbolic links, paths that are not plain, cycles of links and keys with `..` names;
  - `test_object_storage.py`: how Swift and S3 upload a job's output;
  - `test_zip_file_storage.py`: how zipfile zips a job's output.
- `tests/test_workers.py` runs the copy, upload and delete workers in the test's process. The tests of how a worker ends, by itself or on a SIGTERM, run it in a process of its own. The file also tests the settings that `worker_storage.py` reads from their environment.
- To run one unit test without a stack: `just dev-run python -m pytest tests/test_resources_mocked.py -k <name>`.

CI (`.github/workflows/ci.yml`):
- `Lockfiles are current` runs `uv lock --check`.
- `Checks` runs the four checks of `just check`, each even when one before failed, on pull requests and pushes to master. The `Audit` workflow (`audit.yml`) runs `just audit` daily and on lockfile changes; it never blocks a merge.
- One test job covers Docker and Podman with fslink, swift and s3, and kind with zipfile, fslink, swift and s3. Each runs `just up test-integration`, then `just nuke`; Docker's and Podman's fslink jobs run `just test-unit` too. On Docker and Podman, a container labelled like another stack's job must survive `just nuke`, and the storeBase must not.
- `tests (CUBE)` runs CUBE's integration tests against images of `Dockerfile` and `opjob.Dockerfile`.
- Only after the lockfile and test jobs pass does `build` make the four images for linux/amd64, linux/arm64 and linux/ppc64le, pushing them on a push to master or a tag. A tag's version goes into `pfcon/__version__.py`.

## Comments and docstrings

- Comment why, not what. Code that explains itself gets no comment.
- Docstrings follow PEP 257: a one-line imperative summary on the line of the opening quotes.
- A function of 5 code lines or fewer gets a one-line docstring, if any. It says what the function is for, without repeating names from its own code.
- Sentences: aim for 20 words and one comma; the checks refuse more than 25 words or 2 commas.
  Comment blocks: 3 lines at most. Docstring and comment lines: 88 columns at most.
- A method that overrides one of a base class carries `@override` (`typing`). mypy requires
  it where it sees the base, as for the compute managers and the storage classes. Tests go
  without it. Its docstring says what the method does, not that it overrides.
- Run `just check` before reporting work as done.

## Architecture

### Client-managed job lifecycle

The client (CUBE) orchestrates each plugin run as up to four separate containers, each with its own REST resource (`pfcon/resources.py`, on the base classes of `pfcon/base_resources.py`):

| Step | Route | Container name | Runs |
|---|---|---|---|
| copy | `/api/v1/copyjobs/` | `<jid>-copy` | `python -m pfcon.copy_worker` in `PFCON_OP_IMAGE` |
| plugin | `/api/v1/pluginjobs/` (+ `/<jid>/file/` for output) | `<jid>` | the plugin image |
| upload | `/api/v1/uploadjobs/` | `<jid>-upload` | `python -m pfcon.upload_worker` (swift/s3 only) |
| delete | `/api/v1/deletejobs/` | `<jid>-delete` | `python -m pfcon.delete_worker` |

The base classes hold what the steps share, so that each rule is written once:
- `StorageResource` reads the storage settings. Only it knows which modes need a copy job or an upload job (`requires_copy_job` and `requires_upload_job`, which the server info reports too), and in which the plugin writes into the client's own folder (`output_is_shared`). `_key_folder` names a job's folder, relative to the storeBase.
- `JobResource` holds the compute manager and the job lookup. Each subclass names its `JobStep`, from which the job's name, its label, its worker module and the message of a skipped step follow.
- `BaseJob` answers the `get` and `delete` of one job. `BaseJobList` gives the server info, builds the mounts, finds a job that is already there, and schedules a new one. `job_response` builds every answer about a job.
- `OpJobList.post` is the one recipe of the copy, upload and delete POSTs. A subclass says when its step is needed (`_is_needed`), what must come before it (`_check_order`), and what its worker gets.

Invariants enforced in the resources (keep them when changing anything):
- **Ordering guards (HTTP 409).** A plugin POST requires a successful copy job (in-network fslink/swift/s3). An upload POST requires a finished plugin job. A delete POST requires that no copy, plugin or upload sibling is still active.
- **Idempotent POSTs.** Re-POSTing returns the existing container's status (`BaseJobList._existing_job`). One that failed, is undefined or was removed is replaced, by a single POST.
- **One try at a time.** Two tries of a job would write to one folder (#196). So a new job starts only once the containers of the one before have ended. On Docker and Podman, a removal ends the container first. On Kubernetes, the container of a removed plugin can run for 30 s more, unless the plugin handles a SIGTERM. So `KubernetesManager` removes a job in the foreground: the Job stays until its pods have ended, and its `JobInfo` says `removing`. Meanwhile:
  - **A POST** of that job waits for its end (`wait_until_removed`), for 10 s at most, since it holds one of pfcon's server processes. Then it answers 409. It never answers `started`: no finished status would follow, and CUBE would wait for ever.
  - **A POST that finds a new job** in its place answers 409 too, and leaves the folder alone. Two POSTs at the same moment can still both write to the folder, on every engine, before the second one's job is refused. For a copy, upload or delete job that is harmless: both write the same parameters, and a worker that reads them half written fails. With zipfile, a plugin may read an input file that the second POST is writing again.
  - **A GET** of that job is a 404, as on Docker.
  - **The ordering guards** still see that job. It reads as `started` until it is gone, unless it had succeeded. So no upload or delete job starts while a removed plugin may write.
- **Unknown is not missing.** Only a 404 of the cluster means that a job is not there (`JobResource._find_job`), for every POST and DELETE. Any other error ends the request, since the job may run. `JobResource.dispatch_request` answers a `ManagerException` with its status and logs it once, with the job's id. That covers a job that the cluster refuses. It does not log a missing job whose status a client asks for. Anything else is a 500. On Kubernetes, a lookup or a removal that the API server fails to answer is first tried again 3 times, with 3 s of pauses (`TRY_AGAIN`). Three things are not tried again. A 504 took a minute to come, and more tries would hold pfcon's workers. A creation that may have reached the server may have made the job. A failed TLS handshake is final for every request, since urllib3 would send a creation again too.
- **Finished means ended.** Once a job's status is finished, none of its containers writes any more. The ordering guards, the idempotent POSTs and fslink's output cleanup rely on it. So `KubernetesManager` answers `started` until a Job has its terminal condition (`Failed` or `Complete`), and never `undefined` (#185). While it only has an interim one (`FailureTarget` or `SuccessCriteriaMet`), a container may still run. There are two exceptions. Before Kubernetes 1.31, a plugin's Job can get `Failed` while its container still runs: posting it again is safe, but its output may still change. On any version, a pod deleted by force may still run. Kubernetes does that itself when a node that was cut off is removed.
- **Restarts.** On Kubernetes, copy, upload and delete jobs are `restartable`: their `podFailurePolicy` tells what follows when a pod ends. An evicted pod is always replaced. A pod that was deleted, or killed for its memory, is replaced up to 3 times (`RESTARTS`). A worker exits with 1 on any error of its own, which ends the job. It exits with 143 on a SIGTERM (`TERMINATED`), and its job starts again. A worker must be able to start again from the beginning at any time, even after it had finished. Kubernetes never starts a plugin job again: its output folder may hold half of the files. Kubernetes 1.28 is the minimum: before it, the new pod would start beside the old one.
- **SIGTERM.** Linux drops a SIGTERM to process 1 of a container, unless the process handles or blocks it. So `run_worker` (`pfcon/worker.py`) blocks the signal, and a thread waits for it. That thread ends the process at once (`os._exit`), without waiting for the transfers. Do not use a Python signal handler: it runs in the main thread alone, and can come too late when that thread starts to wait for the transfers. A signal in a worker's first 0.2 s, while Python starts, is lost. pfcon then still waits for the container's end.
- **Plain paths.** With fslink and filesystem, `output_dir` and `job_output_path` name folders of the client in the storeBase itself, as `input_dirs` does with filesystem. pfcon answers 400 unless they are plain (`_plain_folder`): no empty, `.` or `..` name. Only the plugin POST and the output route check this. A copy job's worker refuses an input that is not plain. `FSLinkStorage.get_data` deletes the links of the folder it lists, and a plugin may write to the one it mounts: with `/` or a `..` name, that would be the whole storeBase, or a folder outside it. A plain path can still name a folder that is not the job's, such as `home`. pfcon cannot tell, and relies on its client for that.
- **Job ids.** A `jid` names the run's folder and its jobs, so a POST takes only what can name a job (`_job_id`, the type of each parser's `jid`). With a slash, as in `x/../home/ann`, pfcon would write to another user's folder. The routes of one job need no check, since Flask's `string` converter matches no slash.
- **No secret in the log.** A job's environment holds the user's CUBE token or the storage key, and a plugin's arguments can hold a password. So pfcon logs a job's name, status and message only: never a whole Job, its environment, its command or a `JobInfo`. It does not log a client's token either.
- **No-ops are not errors.** In modes that don't need a step (copy outside fslink/swift/s3, upload outside swift/s3, delete with no key dir), the step returns `finishedSuccessfully` with a `*Skipped` message. `GET` on any list route returns server info, including `requires_copy_job` and `requires_upload_job`, which clients use to discover this.
- **Parameter passing.** pfcon passes parameters to op jobs as JSON files in the key dir (`job_params.json`, `upload_params.json`, `delete_params.json`), not on the command line.
- **Run-as user.** Op-job containers run as pfcon's own uid/gid (`OpJobList.__init__`). Plugin containers run as `CONTAINER_USER`.
- **Op-job resources.** Every op job runs with `OP_JOB_CPU_LIMIT` and `OP_JOB_MEMORY_LIMIT` (`OpJobList._op_job_resources`, defaults 1000 millicores and 256 MiB), never with the plugin's limits. pfcon ignores a `cpu_limit` or `memory_limit` sent with an op job, whatever its value (#173). Never refuse them: CUBE sends both with its copy and upload jobs. The suites' lifecycle tests send a tiny plugin's limits (`tests/plugin_limits.py`), with which Kubernetes kills a copy or upload job. The memory of an op job does not grow with the size or the number of its files (**Bounded memory**, below).
- **Job-type labels.** Every container gets a `job_type` label, translated per backend via `AbstractManager.LABEL_KEYS`.
- **Networks.** On Docker and Podman, Swift and S3 copy and upload jobs are created on pfcon's networks (found by `PFCON_SELECTOR`) and start only once they are on all of them: started first, a job's first request can fail before it joins them. Plugin and delete jobs never join them, and a delete job does not get the storage's key (`moves_files`).

Only `zipfile` and `filesystem` storage handle data synchronously inside the plugin POST (`PluginJobList._unzip_input` and `_count_shared_input`).

### Op-job image constraint

`opjob.Dockerfile` is a bare `python:3.13-alpine` image that contains only `pfcon/__init__.py`, `pfcon/worker.py`, the three `*_worker.py` modules and `pfcon/storage/`. The `-swift` and `-s3` variants add `python-swiftclient` / `boto3` at the versions of `uv.lock`: the `swift` and `s3` dependency groups of `pyproject.toml` name them, with `urllib3`, whose errors the Swift manager catches. Therefore:
- the worker modules and everything under `pfcon/storage/` must not import Flask, environs, docker, kubernetes, or `pfcon.config` / `pfcon.compute`;
- swift/s3 imports must stay lazy (inside the branch that needs them; a type annotation imports them under `TYPE_CHECKING`);
- a new module that a worker needs outside `pfcon/storage/` must be added to `opjob.Dockerfile`, which copies `pfcon/storage/` whole;
- a third-party package a worker needs goes in the `swift` or `s3` dependency group. The fslink image installs no package at all.

### Storage (`STORAGE_ENV`) × compute (`CONTAINER_ENV`)

- Storage backends (`pfcon/storage/*_storage.py`, but `worker_storage.py`) subclass `BaseStorage`. fslink, Swift and S3 subclass `ManagedStorage` (`managed_storage.py`), whose `store_data` fetches a job's input through a storage manager, in one walk for the three. Swift and S3 subclass `ObjectStorage` (`object_storage.py`), which uploads a job's output: `SwiftStorage` and `S3Storage` only make their manager from their settings. Object storage and zipfile read a plugin's output through `BaseStorage._output_files`: its regular files, without ChRIS links. Symbolic links are left out silently. A FIFO, whose open would block, is left out with a warning. So is a subfolder that pfcon may not read, but the outgoing folder itself raises.
  - `SwiftManager` and `S3Manager` are CUBE's `ObjectStorageManager`s (`storagemanager.py`), with CUBE's names, signatures and docstrings for the operations pfcon keeps. fslink's `FilesystemManager` (`plain_fs.py`) is pfcon's, after CUBE's: it keeps CUBE's method names, but reads through file descriptors.
  - A listing keeps to a path's folder (`_tree`) and reads a page at a time: Swift by marker, S3 by continuation token. A truncated S3 page without a token raises. `tree` leaves folder markers out.
  - The walk is `InputWalker` (`input_walker.py`), after CUBE's: breadth-first over a manager's `tree`, each link file read once, a path skipped when it is in the tree of one walked (`in_a_tree`). A link file over 64 KiB is refused. Input and link paths lose their white space and outer slashes, and must then be plain (`plain_path`); a link may not lead to the output or a folder above it. Each file is fetched once, for the first input that meets it. When two land at one place, the last one stays, as in CUBE's zip: `download_objs` transfers pairs with the same file one after the other. The files are fetched as the walk meets them, so a copy that fails on a bad link may leave files in the key dir, as one whose download fails does. `ManagedStorage.incoming_path` gives each file its path in the job's incoming dir: its path under the input, its whole path when a link reached it, or its name when the input names it. Empty, `.` and `..` names of an object's key go, as when a zip is extracted.
  - The transfers are pfcon's own: `download_objs` on every manager, and `upload_objs` on object storage only. They move 8 files at once (`each_at_once`). On object storage each thread has its client (`_clients`): a Swift connection of its own, or the one boto3 client. A download writes 1 MiB at a time, and one that fails leaves no file. fslink's copy keeps a file's rwx bits, as `shutil.copy` does, but not setuid, setgid or sticky. An upload sends the open file, which the client reads a block at a time.
  - Each request and transfer of Swift and S3 but `create_container`'s goes through a `Retry` (`pfcon/storage/retry.py`): 5 attempts, 0.4 s apart, each error logged. A transfer is tried again whole, from its file's start. Besides the client's error of a response (`ClientException`, `ClientError`), a body cut short is tried again. For Swift that is urllib3's errors, once swiftclient stops resuming the body. For S3 it is botocore's `ResponseStreamingError` and `IncompleteReadError`, and a body read that times out, for transfers and link files alike. A request's own network errors are not tried again: the clients did already, and more tries would only delay the failure. An error that the manager's `is_missing` accepts, a missing object's, goes to the caller at once.
  - The workers build their Swift or S3 storage from their environment in `worker_storage.py`, where Swift connections get a 60 s timeout. `copy_worker` takes the key dir alone. The three workers share their `main`, `run_worker` (`pfcon/worker.py`): it logs a failure with its traceback and exits 1, and ends on a SIGTERM.
  - `zipfile` is the only out-of-network mode (`PFCON_INNETWORK=false`).
  - The in-network modes are `swift`, `s3`, `fslink` and `filesystem`; `filesystem` has no ChRIS-link support and no multiple input dirs.
  - ChRIS link (`.chrislink`) expansion is `LinkExpansion` (`link_expansion.py`), which `BaseStorage.process_chrislink_files` runs. It reads through no symbolic link, and refuses a link path that is not plain or a cycle of links (zipfile answers 400 to both).
  - Storage paths are compared as folders, never as strings: `in_tree` and `tree_relative` (`pfcon/storage/storagemanager.py`) are CUBE's helpers, with CUBE's names, signatures and docstrings, so that a fix ports as a diff.
- **fslink follows no symbolic link.** A plugin that may still run can write one in its output, pointing at another user's files. That output can be another job's input. `FilesystemManager` opens each folder above a walked path relative to the one above it, with `O_PATH | O_NOFOLLOW` (search permission is enough), opens each folder of a tree it walks with `O_NOFOLLOW` too, and a file with `O_NOFOLLOW | O_NONBLOCK`. A symbolic link, a FIFO or the like is left out with a warning, and so is a folder below the walked path that it may not read. An input or link target that it may not read fails the copy, and so does any other error of a folder, such as a disk's. Do not weaken this.
- **Bounded memory.** An op job holds no list of its files, so that one memory limit fits every job (#173). `InputWalker` remembers the paths it walked, not the objects it met. `download_objs` and `upload_objs` read their pairs from a generator, with 16 transfers submitted at most. A folder's names are read 10,000 at a time (`plain_fs.PAGE_SIZE`), and a listing a page at a time. An upload job tried again asks storage whether each file is there, rather than list those stored. A downloaded file waits for the disk every 4 MiB, and at its end, however small it is (`NewFile`, in `new_file.py`). Data that is not on the disk yet counts in a container's memory, and the kernel kills a container whose memory is full. So write a job's file through `NewFile` only. The kernel's records of new files, about 1 KiB each, count too, and it can free them too late under a small limit. That is why the default is 256 MiB, though a job itself uses 20 to 65. The link expansion runs only when the walk met a link. It takes a folder's links and subfolders in name order, a page at a time, since what it gives depends on the order. Only the distinct link targets, and the folders it may not read, still count. Keep it so: no `list`, `set` or `sorted` over a job's files in a worker. Tests measure the copy, the upload and the delete with `tracemalloc`.
- **Security invariant.** `FSLinkStorage.get_data` deletes any `.chrislink` file or symlink that a plugin wrote into its output, and raises if it cannot. Only CUBE may author ChRIS links. Do not weaken this.
- Compute backends (`pfcon/compute/{docker,swarm,kubernetes}mgr.py`) implement `AbstractManager` and are selected by `get_compute_mgr()`. `podman` is an alias for `docker`, and `openshift` uses `KubernetesManager`, with the same `JOB_NAMESPACE`, `NODE_SELECTOR` and `IMAGE_PULL_SECRETS`. Every manager returns a job's logs as text. `JobResource._get_job_logs` replaces the NUL bytes, which PostgreSQL refuses. `KubernetesManager` reads the logs of a job's newest pods, since a replaced pod can still be listed: one pod per worker, up to the first that has ended. Each status request waits for them, and a node that is down never sends its log. So pfcon asks once, gives up after 5 s without data, and then asks no other pod. The Kubernetes and Swarm managers turn the API errors of a job's creation and lookup into a `ManagerException` with `ManagerException.from_status`: a backend's 500 is pfcon's 503. `KubernetesManager` does so for a job's removal too, and gives a 503 when the API server does not answer at all (`api_server_errors`). It names the Job to remove by its UID, so that it never removes a newer one of the same name. `DockerManager` gives a missing job a 404 and a job that cannot start a 500; its other errors propagate. `swarmmgr.py` is unsupported: no recipe or CI job runs Swarm. Its copy and upload jobs do not join pfcon's network, so they cannot reach a Swift or S3 service that only that network resolves. There is no SLURM/`cromwell` support: config validation rejects it.
- `Config.__init__` validates `CONTAINER_ENV` against `COMPUTE_VOLUME_TYPE` and fails fast:
  - docker: `docker_local_volume` or `host`
  - swarm: `host`
  - kubernetes/openshift: `kubernetes_pvc`, which also requires `VOLUME_NAME`
- `BaseJobList._build_mounts` turns folders of the storeBase into mount sources, for every job. For `host` / `docker_local_volume` these are absolute paths under `STOREBASE`. For `kubernetes_pvc` they are PVC sub-paths, where `''` means the PVC root (used for the fslink copy input).

### storeBase layout

pfcon itself sees the storeBase at `STOREBASE_MOUNT` (default `/var/local/storeBase`). Compute backends see it through `STOREBASE` (a host path), a Docker volume, or a PVC. Per job:
- `key-<jid>/incoming/` receives the copied input. Plugins always see it at `/share/incoming`.
- `key-<jid>/outgoing/` holds the output for swift/s3/zipfile, seen at `/share/outgoing`. For fslink and filesystem the output is written directly to the client-supplied `output_dir` path in the shared FS.
- `key-<jid>/copy_unfinished` is there from a copy's start until it succeeds. A copy job that finds it empties `incoming/` first. A finished copy is never emptied: a plugin may be reading it.
- Op-job containers mount the key dir itself at `/share/outgoing`. The fslink copy job also gets the storeBase root, read-only, at `/share/incoming`.

### Configuration

- All configuration comes from environment variables (`pfcon/config.py`, using `environs`).
- Any `APPLICATION_MODE` other than `production` selects `DevConfig`. `python -m pfcon` defaults it to `dev`; the dev compose file and k8s manifest set `development`. The production image runs `gunicorn ... pfcon.wsgi:application`, which defaults it to `production`.
- `SERVER_VERSION` comes from `pfcon/__version__.py`, a placeholder that CI overwrites from the git tag. pfcon is not installed as a package: it lives in `/app` in the image, which `PYTHONPATH` names.
- `DevConfig` hardcodes the credentials `pfcon` / `pfcon1234` and the dev Swift/MinIO credentials, and creates the Swift container or S3 bucket at startup.
- `ProdConfig` reads `SECRET_KEY`, `PFCON_USER`, `PFCON_PASSWORD` and the storage credentials from the environment. It refuses an empty `SECRET_KEY` at startup: PyJWT 2.15 refuses an empty key on every request.
- `create_app(config_dict)` applies overrides after the env-based config. Tests use this to switch `STORAGE_ENV` / `PFCON_INNETWORK`.
- Every route except `/auth-token/` and `/health/` requires a JWT `Bearer` token (`Auth.check_token`).
