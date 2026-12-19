"""Shared base classes for pfcon API resources.

They hold what the steps of a plugin run have in common, from the storage modes to the
recipe of pfcon's own jobs.
"""

import json
import logging
import os
from abc import ABC, abstractmethod
from enum import StrEnum
from functools import cached_property
from typing import Any, ClassVar, override

from flask import current_app as app
from flask import request
from flask_restful import abort, Resource
from flask_restful.reqparse import RequestParser

from .compute._helpers import get_pfcon_networks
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


def get_compute_mgr(container_env: str) -> AbstractManager[Any]:
    if container_env in ("docker", "podman"):
        return DockerManager(app.config)
    elif container_env == "swarm":
        return SwarmManager(app.config)
    elif container_env in ("kubernetes", "openshift"):
        return KubernetesManager(app.config)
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


class StorageResource(Resource):
    """Base class of the resources that work on the storeBase.

    It says what the storage mode asks of a client, and where a job's folder is.
    """

    def __init__(self) -> None:
        super().__init__()

        self.storage_env: str = app.config["STORAGE_ENV"]
        self.pfcon_innetwork: bool = app.config["PFCON_INNETWORK"]
        self.storebase_mount: str = app.config["STOREBASE_MOUNT"]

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


class JobResource(StorageResource):
    """Base class of the resources that look jobs up in the compute environment.

    A subclass names the ``step`` whose jobs it handles.
    """

    step: ClassVar[JobStep]

    def __init__(self) -> None:
        super().__init__()

        self.container_env: str = app.config["CONTAINER_ENV"]
        self.job_logs_tail: int = app.config["JOB_LOGS_TAIL"]

    @cached_property
    def compute_mgr(self) -> AbstractManager[Any]:
        """The manager of the compute environment, made at its first use."""
        return get_compute_mgr(self.container_env)

    @override
    def dispatch_request(self, *args: Any, **kwargs: Any) -> Any:
        """Answer a request, or the error of the compute environment that stopped it."""
        try:
            return super().dispatch_request(*args, **kwargs)
        except ManagerException as e:
            # clients often ask for the status of a job that is not there
            asks_status = request.method in ("GET", "HEAD")
            if not (asks_status and e.status_code == 404):
                # the path of a POST does not name the job
                jid = request.form.get("jid")
                job = f" for {jid!r}" if jid else ""
                logger.warning(f"{request.method} {request.path}{job} failed: {e}")
            # not abort: flask-restful would log a 5xx again, with a long traceback
            return {"message": str(e)}, e.status_code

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

    #: whether a job can start again from its beginning at any time
    restartable: ClassVar[bool] = False

    def __init__(self) -> None:
        super().__init__()

        self.compute_volume_type: str = app.config["COMPUTE_VOLUME_TYPE"]
        self.user = ContainerUser.parse(app.config.get("CONTAINER_USER"))

        self.str_app_container_inputdir = "/share/incoming"
        self.str_app_container_outputdir = "/share/outgoing"

    def get(self) -> dict[str, Any]:
        """Return the server's info, from which a client learns the steps it needs."""
        response = {
            "server_version": app.config.get("SERVER_VERSION"),
            "pfcon_innetwork": self.pfcon_innetwork,
            "storage_env": self.storage_env,
            "requires_copy_job": self.requires_copy_job,
            "requires_upload_job": self.requires_upload_job,
            "container_env": self.container_env,
            "compute_volume_type": self.compute_volume_type,
        }
        if self.requires_upload_job:
            if self.storage_env == "swift":
                swift_params = app.config["SWIFT_CONNECTION_PARAMS"]
                response["swift_auth_url"] = swift_params["authurl"]
            else:
                s3_params = app.config["S3_CONNECTION_PARAMS"]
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
        storebase: str = app.config["STOREBASE"]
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


class OpJobList(BaseJobList, ABC):
    """Base class of the lists of pfcon's own jobs: copy, upload and delete.

    They share one recipe, ``post``. A subclass says when its step is needed, what must
    come before it, and what its worker gets. The worker is ``pfcon.<step>_worker``.
    """

    restartable = True
    #: the parser of the step's POST
    parser: ClassVar[RequestParser]
    #: the name of the file, in the job's folder, that holds the worker's parameters
    params_file: ClassVar[str]
    #: whether the worker moves files between the storage and the job's folder
    moves_files: ClassVar[bool] = True

    def __init__(self) -> None:
        super().__init__()

        # an op job runs as pfcon itself, the owner of the job's folder
        self.user = ContainerUser(os.getuid(), os.getgid())

    def post(self) -> tuple[dict[str, Any], int]:
        """Schedule the step's job, unless the step needs none or its job is there."""
        args = self.parser.parse_args()
        job_id: str = args.jid
        logger.info(f"Received {self.step} job request for {job_id}")

        if not self._is_needed(job_id):
            return {"compute": skipped_job_response(job_id, self.step)}, 201

        self._check_order(job_id)

        d_compute = self._existing_job(job_id)
        if d_compute is None:
            self._write_params(job_id, self._worker_params(job_id, args))
            d_compute = self._schedule_worker(job_id)
        return {"compute": d_compute}, 201

    @abstractmethod
    def _is_needed(self, job_id: str) -> bool:
        """Tell whether the step has anything to do for this job."""
        ...

    def _check_order(self, job_id: str) -> None:
        """Abort with a 409 when the step comes too early."""

    @abstractmethod
    def _worker_params(self, job_id: str, args: Any) -> dict[str, Any]:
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
            networks = self._storage_service_networks()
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
        swift_params = app.config["SWIFT_CONNECTION_PARAMS"]
        swift_container = app.config["SWIFT_CONTAINER_NAME"]
        return [
            f"SWIFT_AUTH_URL={swift_params['authurl']}",
            f"SWIFT_USERNAME={swift_params['user']}",
            f"SWIFT_KEY={swift_params['key']}",
            f"SWIFT_CONTAINER_NAME={swift_container}",
        ]

    def _build_s3_env(self) -> list[str]:
        """Return env var list with S3 credentials for op containers."""
        s3_params = app.config["S3_CONNECTION_PARAMS"]
        s3_bucket = app.config["S3_BUCKET_NAME"]
        return [
            f"S3_ENDPOINT_URL={s3_params['endpoint_url']}",
            f"S3_ACCESS_KEY={s3_params['access_key']}",
            f"S3_SECRET_KEY={s3_params['secret_key']}",
            f"S3_REGION_NAME={s3_params['region_name']}",
            f"S3_BUCKET_NAME={s3_bucket}",
        ]

    def _storage_service_networks(self) -> list[str] | None:
        """Return pfcon's networks, on which a worker reaches Swift or S3."""
        # on Docker and Podman only: a Kubernetes pod shares the cluster's network
        if self.container_env == "docker":
            return get_pfcon_networks(app.config["PFCON_SELECTOR"])
        return None

    def _op_job_resources(self) -> ResourcesDict:
        """Return the resources of a copy, upload or delete job: pfcon's settings."""
        # the plugin's limits can be too small for such a job, or far too large (#173)
        return {
            "number_of_workers": 1,
            "cpu_limit": app.config["OP_JOB_CPU_LIMIT"],
            "memory_limit": app.config["OP_JOB_MEMORY_LIMIT"],
            "gpu_limit": 0,
        }

    def _get_op_image(self) -> str:
        """Get the PFCON_OP_IMAGE, aborting with 500 if not configured."""
        op_image: str = app.config.get("PFCON_OP_IMAGE", "")
        if not op_image:
            abort(
                500,
                message="PFCON_OP_IMAGE must be configured for async operation jobs",
            )
        return op_image


class BaseJob(JobResource):
    """Base class of the resources of one job: GET its status, or DELETE the job."""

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

    def delete(self, job_id: str) -> tuple[str, int]:
        """Remove the step's job from the cluster, if it is there."""
        job_name = self.step.job_name(job_id)
        if not app.config.get("REMOVE_JOBS"):
            logger.info(
                f"Not deleting job {job_name} from "
                f"{self.container_env} because "
                f"config.REMOVE_JOBS=no"
            )
            return "", 204

        job = self._find_job(job_name)
        if job is not None:
            self.compute_mgr.remove_job(job)
            logger.info(f"Successfully removed job {job_name} from remote compute")
        return "", 204
