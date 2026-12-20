"""Shared base classes for pfcon API resources.

They hold what the steps of a plugin run have in common, from the storage modes to the
recipe of pfcon's own jobs.
"""

import functools
import inspect
import json
import logging
import os
import re
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from enum import StrEnum
from functools import cached_property
from typing import Annotated, Any, ClassVar, NoReturn, override

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel

from .compute.abstractmgr import (
    AbstractManager,
    Image,
    ManagerException,
    JobInfo,
    JobName,
    JobStatus,
    MountsDict,
    ResourcesDict,
    TimeStamp,
)
from .compute.container_user import ContainerUser
from .compute.dockermgr import DockerManager
from .compute.kubernetesmgr import KubernetesManager
from .compute.swarmmgr import SwarmManager


logger = logging.getLogger(__name__)


# not a plain def, which FastAPI would run in a thread of its own
async def _settings(request: Request) -> Mapping[str, Any]:
    """Return pfcon's settings, which ``create_app`` keeps on the application."""
    settings: Mapping[str, Any] = request.app.state.config
    return settings


#: pfcon's settings, as FastAPI hands them to a resource
Settings = Annotated[Mapping[str, Any], Depends(_settings)]


class SharedManager:
    """The one compute manager of a worker, which all its requests share.

    The first request that needs it makes it, so in the worker's own process. With
    ``--preload``, gunicorn imports the application before it makes the workers.
    """

    def __init__(self, make: Callable[[], AbstractManager[Any]]) -> None:
        self._make = make
        self._lock = threading.Lock()
        self._manager: AbstractManager[Any] | None = None
        self._failures = 0
        self._error = ""

    def get(self) -> AbstractManager[Any]:
        """Return the manager, made at its first use.

        A request that waited while another one failed to make it gets a 503. The next
        request tries again.
        """
        failures = self._failures
        # one manager, even when the worker's first requests come at once
        with self._lock:
            if self._manager is None:
                if self._failures != failures:
                    # an engine that does not answer would hold each waiter in turn
                    raise ManagerException(self._error, status_code=503)
                try:
                    self._manager = self._make()
                except Exception as e:
                    self._failures += 1
                    self._error = f"The compute environment could not be reached: {e}"
                    raise
            return self._manager

    def close(self) -> None:
        """Close the connections of the manager, if it was made."""
        with self._lock:
            if self._manager is not None:
                self._manager.close()
                self._manager = None


async def _compute(request: Request) -> SharedManager:
    """Return what holds the worker's compute manager, which ``create_app`` keeps."""
    compute: SharedManager = request.app.state.compute
    return compute


#: what holds the worker's compute manager, as FastAPI hands it to a resource
Compute = Annotated[SharedManager, Depends(_compute)]


def abort(status_code: int, message: str | None = None) -> NoReturn:
    """End the request with an error, which pfcon answers as a JSON message."""
    raise HTTPException(status_code, detail=message)


class JSON(JSONResponse):
    """JSON as pfcon has always sent it: in ASCII, and with a final newline."""

    #: the indentation of the development server, which shows its answers to people
    indent: ClassVar[int | None] = None

    @override
    def render(self, content: Any) -> bytes:
        return (json.dumps(content, indent=self.indent) + "\n").encode()


class IndentedJSON(JSON):
    """JSON for the eyes of a developer, with one value on each line."""

    indent = 4


def answer(
    request: Request,
    content: Any,
    status_code: int = 200,
    headers: Mapping[str, str] | None = None,
) -> JSON:
    """Answer in JSON, as the application that got the request writes it."""
    json_class: type[JSON] = request.app.state.json
    return json_class(content, status_code, headers)


class Message(BaseModel):
    """The JSON of an error: its text, or the text of each field that pfcon refuses."""

    message: str | dict[str, str]


#: what the API's description says of an error, in place of FastAPI's own 422
ERRORS: dict[int | str, dict[str, Any]] = {"4XX": {"model": Message}}


class Resource:
    """Base class of pfcon's API resources.

    The ``get``, ``post`` and ``delete`` methods of a resource answer the requests of
    one URL. FastAPI makes a resource for each request, on the event loop: so no
    constructor may block. FastAPI reads the parameters of the constructor and of the
    method from the request, as their annotations say. A method that blocks is a plain
    ``def``, which FastAPI runs in a thread.
    """

    #: the status of a method's answer, when it is not 200: a subclass's replaces this
    status_codes: ClassVar[Mapping[str, int]] = {}

    @classmethod
    def add_to(cls, router: APIRouter, path: str, name: str) -> None:
        """Route the requests of a URL to the methods of this resource."""
        for method in ("get", "post", "delete"):
            handler = getattr(cls, method, None)
            if handler is None:
                continue
            # no response model: FastAPI would take a thread to check each answer
            route = functools.partial(
                router.add_api_route, path, cls._endpoint(handler), response_model=None
            )
            route(
                methods=[method],
                name=name,
                status_code=cls.status_codes.get(method, 200),
                summary=(inspect.getdoc(handler) or name).partition("\n")[0],
                responses=ERRORS,
            )
            if method == "get":  # a HEAD gets the same answer without its body
                route(methods=["head"], include_in_schema=False)

    @classmethod
    def _maker(cls) -> Callable[..., Any]:
        """Return what makes the resource of a request, on the event loop."""

        # FastAPI would call the class in a thread, which a busy worker lacks
        async def make(**arguments: Any) -> Any:
            return cls(**arguments)

        # what FastAPI reads: the parameters of the constructor
        make.__signature__ = inspect.signature(cls)  # type: ignore[attr-defined]
        return make

    @classmethod
    def _endpoint(cls, handler: Callable[..., Any]) -> Callable[..., Any]:
        """Return a method as a function that FastAPI calls with a new resource."""
        signature = inspect.signature(handler)
        this, *others = signature.parameters.values()
        keyword = inspect.Parameter.KEYWORD_ONLY
        parameters = [this.replace(default=Depends(cls._maker()), kind=keyword)]
        parameters += [parameter.replace(kind=keyword) for parameter in others]

        @functools.wraps(handler)
        def endpoint(**arguments: Any) -> Any:
            return handler(**arguments)

        # what FastAPI reads: `self` is the resource that it makes for the request
        endpoint.__signature__ = signature.replace(  # type: ignore[attr-defined]
            parameters=parameters
        )
        return endpoint


def get_compute_mgr(
    container_env: str, config: Mapping[str, Any]
) -> AbstractManager[Any]:
    if container_env in ("docker", "podman"):
        return DockerManager(config)
    elif container_env == "swarm":
        return SwarmManager(config)
    elif container_env in ("kubernetes", "openshift"):
        return KubernetesManager(config)
    # Config refuses any other CONTAINER_ENV at startup
    raise ValueError(f"Unsupported CONTAINER_ENV {container_env!r}")


class JobStep(StrEnum):
    """A step of a plugin run, each a job of its own in the cluster."""

    COPY = "copy"
    PLUGIN = "plugin"
    UPLOAD = "upload"
    DELETE = "delete"

    def job_name(self, job_id: str) -> JobName:
        """Return the job's name: <id>-<step>, or the id alone for the plugin."""
        return JobName(job_id if self is JobStep.PLUGIN else f"{job_id}-{self}")


def job_response(job_id: str, info: JobInfo, logs: str = "") -> dict[str, str]:
    """Return what pfcon answers about a job, under the id that the client gave it."""
    return {
        "jid": job_id,
        "image": info.image,
        "cmd": info.cmd,
        "status": info.status.value,
        "message": info.message,
        "timestamp": info.timestamp,
        "logs": logs,
    }


def skipped_job_response(job_id: str, step: JobStep) -> dict[str, str]:
    """Return what pfcon answers for a step that needs no job: a success."""
    info = JobInfo(
        name=step.job_name(job_id),
        image=Image(""),
        cmd="",
        timestamp=TimeStamp(""),
        message=f"{step}Skipped",
        status=JobStatus.finishedSuccessfully,
    )
    return job_response(job_id, info)


def _job_id(value: str) -> str:
    """Return the id that a client gives a run, without the slashes before it."""
    # The id names the run's jobs and its folder. With a slash, that folder could be
    # another user's. Docker, Podman and Kubernetes take no other name for a job.
    job_id = value.lstrip("/")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", job_id):
        raise ValueError(f"Invalid job id: {value}")
    return job_id


class RunForm(BaseModel):
    """What every POST takes, as form fields: the id of the run."""

    jid: Annotated[str, AfterValidator(_job_id)]


class StorageResource(Resource):
    """Base class of the resources that work on the storeBase.

    It says what the storage mode asks of a client, and where a job's folder is.
    """

    def __init__(self, config: Settings) -> None:
        self.config = config
        self.storage_env: str = config["STORAGE_ENV"]
        self.pfcon_innetwork: bool = config["PFCON_INNETWORK"]
        self.storebase_mount: str = config["STOREBASE_MOUNT"]

    @property
    def requires_copy_job(self) -> bool:
        """Whether a copy job must stage a plugin's input."""
        return self.pfcon_innetwork and self.storage_env in ("fslink", "swift", "s3")

    @property
    def requires_upload_job(self) -> bool:
        """Whether an upload job must send a plugin's output to Swift or S3."""
        return self.pfcon_innetwork and self.storage_env in ("swift", "s3")

    @property
    def output_is_shared(self) -> bool:
        """Whether a plugin writes its output right into the folder the client names."""
        return self.pfcon_innetwork and self.storage_env in ("filesystem", "fslink")

    @staticmethod
    def _key_folder(job_id: str, *names: str) -> str:
        """Return a job's folder, or one in it, relative to the storeBase."""
        return os.path.join("key-" + job_id, *names)

    def _local_path(self, folder: str) -> str:
        """Return the path at which pfcon itself sees a folder of the storeBase."""
        return os.path.join(self.storebase_mount, folder)


async def compute_error(request: Request, error: Exception) -> JSON:
    """Answer the error of the compute environment that stopped a request."""
    if not isinstance(error, ManagerException):
        raise error
    # clients often ask for the status of a job that is not there
    asks_status = request.method in ("GET", "HEAD")
    if not (asks_status and error.status_code == 404):
        # The path of a POST does not name the job. Its form does, and FastAPI read it:
        # to read another request's here could fail, and hide the error.
        form = await request.form() if request.method == "POST" else {}
        job = f" for {form['jid']!r}" if form.get("jid") else ""
        logger.warning(f"{request.method} {request.url.path}{job} failed: {error}")
    return answer(request, {"message": str(error)}, error.status_code)


class JobResource(StorageResource):
    """Base class of the resources that look jobs up in the compute environment.

    A subclass names the ``step`` whose jobs it handles. ``compute_error`` answers the
    errors of the compute environment that its methods let through.
    """

    step: ClassVar[JobStep]

    def __init__(self, config: Settings, compute: Compute) -> None:
        super().__init__(config)

        self._compute = compute

        self.container_env: str = config["CONTAINER_ENV"]
        self.job_logs_tail: int = config["JOB_LOGS_TAIL"]

    @cached_property
    def compute_mgr(self) -> AbstractManager[Any]:
        """The worker's compute manager, the same for the whole request."""
        return self._compute.get()

    def _find_job(self, job_name: JobName) -> Any | None:
        """Return a job of the cluster, or None when the cluster does not have it.

        Any other error ends the request with its status: the job may be there, and run.
        """
        try:
            return self.compute_mgr.get_job(job_name)
        except ManagerException as e:
            if e.status_code != 404:
                raise
            return None

    def _find_job_info(self, step: JobStep, job_id: str) -> JobInfo | None:
        """Return the info of a run's job, or None when the cluster does not have it."""
        job = self._find_job(step.job_name(job_id))
        return None if job is None else self.compute_mgr.get_job_info(job)

    def _get_job_logs(self, job: Any) -> str:
        """Return the end of a job's log, as text that a client can store."""
        logs = self.compute_mgr.get_job_logs(job, self.job_logs_tail)
        # PostgreSQL refuses a NUL: CUBE could not save the status that comes with it
        return logs.replace("\x00", "\ufffd")


class BaseJobList(JobResource):
    """Base class of the job lists: GET gives the server's info, and POST a new job."""

    status_codes = {"post": 201}
    #: whether a job can start again from its beginning at any time
    restartable: ClassVar[bool] = False

    def __init__(self, config: Settings, compute: Compute) -> None:
        super().__init__(config, compute)

        self.compute_volume_type: str = config["COMPUTE_VOLUME_TYPE"]
        self.user = ContainerUser.parse(config.get("CONTAINER_USER"))

        self.str_app_container_inputdir = "/share/incoming"
        self.str_app_container_outputdir = "/share/outgoing"

    def get(self) -> dict[str, Any]:
        """Return the server's info, from which a client learns the steps it needs."""
        response = {
            "server_version": self.config.get("SERVER_VERSION"),
            "pfcon_innetwork": self.pfcon_innetwork,
            "storage_env": self.storage_env,
            "requires_copy_job": self.requires_copy_job,
            "requires_upload_job": self.requires_upload_job,
            "container_env": self.container_env,
            "compute_volume_type": self.compute_volume_type,
        }
        if self.requires_upload_job:
            if self.storage_env == "swift":
                swift_params = self.config["SWIFT_CONNECTION_PARAMS"]
                response["swift_auth_url"] = swift_params["authurl"]
            else:
                s3_params = self.config["S3_CONNECTION_PARAMS"]
                response["s3_endpoint_url"] = s3_params["endpoint_url"]
        return response

    def _build_mounts(self, input_dir: str | None, output_dir: str) -> MountsDict:
        """Build a container's mounts from folders relative to the storeBase.

        An input_dir of None mounts no input, and an empty one the whole storeBase.
        """
        return {
            "inputdir_source": None
            if input_dir is None
            else self._mount_source(input_dir),
            "inputdir_target": self.str_app_container_inputdir,
            "outputdir_source": self._mount_source(output_dir),
            "outputdir_target": self.str_app_container_outputdir,
        }

    def _mount_source(self, folder: str) -> str:
        """Return the source of a folder's mount: a path of the host, or of the PVC."""
        if self.compute_volume_type == "kubernetes_pvc":
            return folder
        storebase: str = self.config["STOREBASE"]
        return os.path.join(storebase, folder) if folder else storebase

    def _existing_job(self, job_id: str) -> dict[str, str] | None:
        """Return the response for the job of an earlier POST, if it is to be kept.

        A failed or undefined job is removed, so that this POST schedules a new one. The
        new one would write to the same folder. So the request ends with a 409 when the
        containers of the old one do not end in time.
        """
        job_name = self.step.job_name(job_id)
        job = self._find_job(job_name)
        if job is None:
            return None

        job_info = self.compute_mgr.get_job_info(job)
        if not job_info.removing:
            status = job_info.status
            if status not in (JobStatus.finishedWithError, JobStatus.undefined):
                logger.info(f"Job {job_name} already exists (status: {status.value})")
                return job_response(job_id, job_info, self._get_job_logs(job))

            self.compute_mgr.remove_job(job)
            logger.info(f"Removed failed job {job_name}")
        self.compute_mgr.wait_until_removed(job)
        return None

    def _schedule_job(
        self,
        job_id: str,
        image: str,
        cmd: list[str],
        resources_dict: ResourcesDict,
        env: list[str],
        mounts_dict: MountsDict,
        networks: list[str] | None = None,
    ) -> dict[str, str]:
        """Schedule the step's job on the cluster, and return the response for it.

        The container joins the given networks before it starts.
        """
        job_name = self.step.job_name(job_id)
        logger.info(f"Scheduling job {job_name} on the {self.container_env} cluster")

        job = self.compute_mgr.schedule_job(
            Image(image),
            cmd,
            job_name,
            resources_dict,
            env,
            self.user.get_uid(),
            self.user.get_gid(),
            mounts_dict,
            extra_labels={"job_type": self.step.value},
            networks=networks,
            restartable=self.restartable,
        )
        job_info = self.compute_mgr.get_job_info(job)

        logger.info(
            f"Successful job {job_name} schedule response from "
            f"{self.container_env}: {job_info.status.value} ({job_info.message})"
        )
        return job_response(job_id, job_info)


class OpJobList[StepForm: RunForm](BaseJobList, ABC):
    """Base class of the lists of pfcon's own jobs: copy, upload and delete.

    They share one recipe, ``schedule``. The ``post`` of a subclass calls it with its
    form, a ``StepForm``. A subclass also says when its step is needed, what must come
    before it, and what its worker gets. The worker is ``pfcon.<step>_worker``.
    """

    restartable = True
    #: the name of the file, in the job's folder, that holds the worker's parameters
    params_file: ClassVar[str]
    #: whether the worker moves files between the storage and the job's folder
    moves_files: ClassVar[bool] = True

    def __init__(self, config: Settings, compute: Compute) -> None:
        super().__init__(config, compute)

        # an op job runs as pfcon itself, the owner of the job's folder
        self.user = ContainerUser(os.getuid(), os.getgid())

    def schedule(self, args: StepForm) -> dict[str, Any]:
        """Schedule the step's job, unless the step needs none or its job is there."""
        job_id = args.jid
        logger.info(f"Received {self.step} job request for {job_id}")

        if not self._is_needed(job_id):
            return {"compute": skipped_job_response(job_id, self.step)}

        self._check_order(job_id)

        d_compute = self._existing_job(job_id)
        if d_compute is None:
            self._write_params(job_id, self._worker_params(job_id, args))
            d_compute = self._schedule_worker(job_id)
        return {"compute": d_compute}

    @abstractmethod
    def _is_needed(self, job_id: str) -> bool:
        """Tell whether the step has anything to do for this job."""
        ...

    def _check_order(self, job_id: str) -> None:
        """Abort with a 409 when the step comes too early."""

    @abstractmethod
    def _worker_params(self, job_id: str, args: StepForm) -> dict[str, Any]:
        """Return the worker's parameters, from the arguments of the request."""
        ...

    def _worker_input_dir(self) -> str | None:
        """Return the storeBase folder to mount as the worker's input, if any."""
        return None

    def _write_params(self, job_id: str, params: dict[str, Any]) -> None:
        """Write the worker's parameters to the job's folder, which it mounts."""
        path = self._local_path(self._key_folder(job_id, self.params_file))
        with open(path, "w") as f:
            json.dump(params, f)

    def _schedule_worker(self, job_id: str) -> dict[str, str]:
        """Schedule the step's worker, and return the response for its job."""
        image = self._get_op_image()
        worker = f"pfcon.{self.step}_worker"
        env: list[str] = []
        networks = None
        # the modes that need an upload job are Swift and S3: the worker calls a service
        if self.moves_files and self.requires_upload_job:
            env = self._storage_service_env()
            networks = self.compute_mgr.service_networks()
        return self._schedule_job(
            job_id,
            image,
            ["python", "-m", worker, self.str_app_container_outputdir],
            self._op_job_resources(),
            env,
            self._build_mounts(self._worker_input_dir(), self._key_folder(job_id)),
            networks,
        )

    def _storage_service_env(self) -> list[str]:
        """Return the settings with which a worker reaches Swift or S3."""
        if self.storage_env == "swift":
            return self._build_swift_env()
        return self._build_s3_env()

    def _build_swift_env(self) -> list[str]:
        """Return env var list with Swift credentials for op containers."""
        swift_params = self.config["SWIFT_CONNECTION_PARAMS"]
        swift_container = self.config["SWIFT_CONTAINER_NAME"]
        return [
            f"SWIFT_AUTH_URL={swift_params['authurl']}",
            f"SWIFT_USERNAME={swift_params['user']}",
            f"SWIFT_KEY={swift_params['key']}",
            f"SWIFT_CONTAINER_NAME={swift_container}",
        ]

    def _build_s3_env(self) -> list[str]:
        """Return env var list with S3 credentials for op containers."""
        s3_params = self.config["S3_CONNECTION_PARAMS"]
        s3_bucket = self.config["S3_BUCKET_NAME"]
        return [
            f"S3_ENDPOINT_URL={s3_params['endpoint_url']}",
            f"S3_ACCESS_KEY={s3_params['access_key']}",
            f"S3_SECRET_KEY={s3_params['secret_key']}",
            f"S3_REGION_NAME={s3_params['region_name']}",
            f"S3_BUCKET_NAME={s3_bucket}",
        ]

    def _op_job_resources(self) -> ResourcesDict:
        """Return the resources of a copy, upload or delete job: pfcon's settings."""
        # the plugin's limits can be too small for such a job, or far too large (#173)
        return {
            "number_of_workers": 1,
            "cpu_limit": self.config["OP_JOB_CPU_LIMIT"],
            "memory_limit": self.config["OP_JOB_MEMORY_LIMIT"],
            "gpu_limit": 0,
        }

    def _get_op_image(self) -> str:
        """Get the PFCON_OP_IMAGE, aborting with 500 if not configured."""
        op_image: str = self.config.get("PFCON_OP_IMAGE", "")
        if not op_image:
            abort(
                500,
                message="PFCON_OP_IMAGE must be configured for async operation jobs",
            )
        return op_image


class BaseJob(JobResource):
    """Base class of the resources of one job: GET its status, or DELETE the job."""

    status_codes = {"delete": 204}

    def get(self, job_id: str) -> dict[str, Any]:
        """Return the status of the step's job."""
        job_name = self.step.job_name(job_id)
        logger.info(
            f"Getting job {job_name} status from the {self.container_env} cluster"
        )
        job = self.compute_mgr.get_job(job_name)
        job_info = self.compute_mgr.get_job_info(job)
        if job_info.removing:
            # Docker forgets a removed job at once. And a client that waits for this one
            # would never see it finish
            raise ManagerException(f"Job {job_name} was removed", status_code=404)

        logger.info(
            f"Successful job {job_name} status response from "
            f"{self.container_env}: {job_info.status.value} ({job_info.message})"
        )
        return {"compute": job_response(job_id, job_info, self._get_job_logs(job))}

    def delete(self, job_id: str) -> None:
        """Remove the step's job from the cluster, if it is there."""
        job_name = self.step.job_name(job_id)
        if not self.config.get("REMOVE_JOBS"):
            logger.info(
                f"Not deleting job {job_name} from "
                f"{self.container_env} because "
                f"config.REMOVE_JOBS=no"
            )
            return

        job = self._find_job(job_name)
        if job is not None:
            self.compute_mgr.remove_job(job)
            logger.info(f"Successfully removed job {job_name} from remote compute")
