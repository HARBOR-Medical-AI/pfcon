import io
import os
import logging
import re
import zipfile
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal, override
from urllib.parse import quote
import jwt

from fastapi import Form, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel

from .storage.base_storage import BaseStorage
from .storage.zip_file_storage import ZipFileStorage
from .storage.object_storage import ObjectStorage
from .storage.swift_storage import SwiftStorage
from .storage.s3_storage import S3Storage
from .storage.filesystem_storage import FileSystemStorage
from .storage.fslink_storage import FSLinkStorage
from .storage.storagemanager import is_plain_path
from .compute.abstractmgr import JobStatus, ResourcesDict
from .base_resources import (
    BaseJob,
    BaseJobList,
    JobStep,
    OpJobList,
    Resource,
    RunForm,
    Settings,
    StorageResource,
    abort,
)


logger = logging.getLogger(__name__)


class Credentials(BaseModel):
    """What a client sends for a token, in JSON."""

    pfcon_user: str
    pfcon_password: str


class Auth(Resource):
    """Authorization resource."""

    def __init__(self, config: Settings) -> None:
        self.pfcon_user = config.get("PFCON_USER")
        self.pfcon_password = config.get("PFCON_PASSWORD")
        self.secret_key = config.get("SECRET_KEY")

    def post(self, args: Credentials) -> dict[str, str]:
        """Give a token to the client that knows pfcon's user and password."""
        if not self.check_credentials(args.pfcon_user, args.pfcon_password):
            abort(400, message="Unable to log in with provided credentials.")
        return {"token": self.create_token()}

    def check_credentials(self, user, password):
        return user == self.pfcon_user and password == self.pfcon_password

    def create_token(self):
        dt = datetime.now(UTC) + timedelta(days=2)
        return jwt.encode(
            {"pfcon_user": self.pfcon_user, "exp": dt},
            self.secret_key,
            algorithm="HS256",
        )

    @staticmethod
    def check_token(request: Request, config: Mapping[str, Any]) -> None:
        """Refuse a request that carries no valid token, with a 401."""
        bearer_token = request.headers.get("Authorization", "")

        if not bearer_token:
            abort(401, message="Missing authorization header.")

        if not bearer_token.startswith("Bearer "):
            abort(401, message="Invalid authorization header.")

        token = bearer_token.split(" ")[1]

        try:
            jwt.decode(token, config.get("SECRET_KEY"), algorithms=["HS256"])
        except jwt.ExpiredSignatureError:
            logger.info("Expired authorization token")
            abort(401, message="Expired authorization token.")
        except jwt.InvalidTokenError:
            logger.info("Invalid authorization token")
            abort(401, message="Invalid authorization token.")


class HealthCheck(Resource):
    """Health check resource."""

    # on the event loop: it answers while every thread of the worker waits
    async def get(self) -> dict[str, str]:
        """Tell that pfcon answers its requests."""
        return {"health": "OK"}


# ---------------------------------------------------------------------------
# Forms of the client-managed job resources
# ---------------------------------------------------------------------------


class PluginForm(RunForm):
    """The form of a plugin POST: what to run, with which limits, on which data."""

    args: list[str] = []
    args_path_flags: list[str] = []
    auid: str
    number_of_workers: int
    cpu_limit: int
    memory_limit: int
    gpu_limit: int
    image: str
    entrypoint: list[str]
    type: Literal["ds", "fs", "ts"]
    env: list[str] = []
    input_dirs: list[str] | None = None
    output_dir: str | None = None
    data_file: UploadFile | None = None


class CopyForm(RunForm):
    """The form of a copy POST: the folders to copy, and where the output will go."""

    input_dirs: list[str] = []
    output_dir: str


class UploadForm(RunForm):
    """The form of an upload POST: the folder of the storage that gets the output."""

    job_output_path: str


# ---------------------------------------------------------------------------
# CopyJobList / CopyJob
# ---------------------------------------------------------------------------


class CopyJobList(OpJobList[CopyForm]):
    """Resource for scheduling copy jobs, for fslink, Swift and S3 storage only.

    For other storage the copy is a no-op. POST is idempotent: it returns the status of
    the copy container that is there, unless that one failed, is undefined or was
    removed.
    """

    step = JobStep.COPY
    params_file = "job_params.json"

    def post(self, args: Annotated[CopyForm, Form()]) -> dict[str, Any]:
        """Schedule the job that copies a plugin's input from the storage."""
        return self.schedule(args)

    @override
    def _is_needed(self, job_id: str) -> bool:
        return self.requires_copy_job

    @override
    def _worker_params(self, job_id: str, args: CopyForm) -> dict[str, Any]:
        return {
            "jid": job_id,
            "storage_env": self.storage_env,
            "input_dirs": args.input_dirs,
            "output_dir": args.output_dir,
        }

    @override
    def _worker_input_dir(self) -> str | None:
        """Return the whole storeBase for fslink: the others read from a service."""
        return "" if self.storage_env == "fslink" else None

    @override
    def _write_params(self, job_id: str, params: dict[str, Any]) -> None:
        """Make the job's folder first: a copy is the first step of a run."""
        incoming_dir = self._local_path(self._key_folder(job_id, "incoming"))
        os.makedirs(incoming_dir, exist_ok=True)
        super()._write_params(job_id, params)


class CopyJob(BaseJob):
    """Resource for checking status of and deleting a single data copy job."""

    step = JobStep.COPY


# ---------------------------------------------------------------------------
# PluginJobList / PluginJob / PluginJobFile
# ---------------------------------------------------------------------------


class PluginJobList(BaseJobList):
    """Resource for scheduling plugin container jobs.

    The client schedules the copy, upload and delete jobs separately. POST is
    idempotent: it returns the status of the plugin container that is there, unless
    that one failed, is undefined or was removed.
    """

    step = JobStep.PLUGIN

    def post(
        self, args: Annotated[PluginForm, Form(media_type="multipart/form-data")]
    ) -> dict[str, Any]:
        """Schedule a plugin's job, once its input is in place."""
        self._validate_data(args)

        job_id = args.jid
        logger.info(f"Received plugin job {job_id}")

        d_compute = self._existing_job(job_id)
        if d_compute is not None:
            return {"data": {}, "compute": d_compute}

        input_dir = self._key_folder(job_id, "incoming")
        if self.requires_copy_job:
            self._check_copy_job(job_id)
            d_info: dict[str, Any] = {}  # the copy job has staged the input
        elif self.output_is_shared and args.input_dirs:
            input_dir = args.input_dirs[0]
            d_info = self._count_shared_input(job_id, input_dir)
        else:
            d_info = self._unzip_input(job_id, input_dir, args.data_file)
        output_dir = self._make_output_dir(args, job_id)

        d_compute = self._process_compute(args, job_id, input_dir, output_dir)
        return {"data": d_info, "compute": d_compute}

    def _check_copy_job(self, job_id: str) -> None:
        """Abort with a 409 unless the job's copy job has succeeded."""
        copy_info = self._find_job_info(JobStep.COPY, job_id)
        if copy_info is None:
            abort(
                409,
                message="No copy job found. A copy job must "
                "complete successfully before scheduling "
                "a plugin job.",
            )
        elif copy_info.status != JobStatus.finishedSuccessfully:
            abort(
                409,
                message=f"Copy job has not completed "
                f"successfully (status: "
                f"{copy_info.status.value}). Run the "
                f"copy job first.",
            )

    def _make_output_dir(self, args: PluginForm, job_id: str) -> str:
        """Return the folder of a plugin's output, made here unless it is shared."""
        if self.output_is_shared:
            return args.output_dir or ""

        output_dir = self._key_folder(job_id, "outgoing")
        outgoing_dir = self._local_path(output_dir)
        os.makedirs(outgoing_dir, exist_ok=True)
        if self.requires_upload_job:
            # the plugin runs as CONTAINER_USER, which can be any UID of a range
            os.chmod(outgoing_dir, 0o777)  # nosec B103 - the plugin writes its output
        return output_dir

    def _count_shared_input(self, job_id: str, input_dir: str) -> dict[str, Any]:
        """Count the files of an input that the plugin reads from its shared folder."""
        storage = FileSystemStorage(self.config)
        try:
            d_info = storage.store_data(job_id, self._local_path(input_dir), None)
        except Exception as e:
            logger.error(
                f"Error while accessing files from shared "
                f"filesystem for job {job_id}, detail: {str(e)}"
            )
            abort(
                400,
                message="input_dirs: Error accessing files from shared filesystem",
            )
        return d_info

    def _unzip_input(
        self, job_id: str, input_dir: str, data_file: UploadFile | None
    ) -> dict[str, Any]:
        """Unpack the input that came with the request into the job's folder."""
        if data_file is None:
            abort(400, message="data_file: field is required")
        incoming_dir = self._local_path(input_dir)
        os.makedirs(incoming_dir, exist_ok=True)

        storage = ZipFileStorage(self.config)
        try:
            d_info = storage.store_data(job_id, incoming_dir, data_file.file)
        except zipfile.BadZipFile as e:
            logger.error(
                f"Error while decompressing and storing "
                f"job {job_id} data, detail: {str(e)}"
            )
            abort(400, message="data_file: Bad zip file")
        except ValueError as e:  # a bad ChRIS link, or a cycle of links
            logger.error(
                f"Error while expanding the ChRIS links of job {job_id}, "
                f"detail: {str(e)}"
            )
            abort(400, message=f"data_file: {e}")

        logger.info(f"Successfully stored job {job_id} input data")
        return d_info

    def _process_compute(
        self, args: PluginForm, job_id: str, input_dir: str, output_dir: str
    ) -> dict[str, str]:
        """Schedule the plugin's job, and return the response for it."""
        env = list(args.env)
        if self.config.get("ENABLE_HOME_WORKAROUND"):
            env.append("HOME=/tmp")

        cmd = _build_app_cmd(
            args.args,
            args.args_path_flags,
            args.entrypoint,
            args.type,
            self.str_app_container_inputdir,
            self.str_app_container_outputdir,
        )
        resources_dict: ResourcesDict = {
            "number_of_workers": args.number_of_workers,
            "cpu_limit": args.cpu_limit,
            "memory_limit": args.memory_limit,
            "gpu_limit": args.gpu_limit,
        }
        mounts_dict = self._build_mounts(input_dir, output_dir)
        return self._schedule_job(
            job_id, args.image, cmd, resources_dict, env, mounts_dict
        )

    def _validate_data(self, args: PluginForm) -> None:
        """Abort with a 400 unless the request has what the storage mode needs.

        With fslink, swift or s3, the plugin POST never reads input_dirs: the copy
        worker already staged the data in key-<jid>/incoming/. Filesystem storage uses
        args.input_dirs[0] directly, so it must be there and not empty.

        The plugin's container mounts the folders that the client shares with pfcon. So
        their paths must be plain, and lose their outer slashes here.
        """
        if self.pfcon_innetwork:
            if not self.requires_copy_job and not args.input_dirs:
                abort(400, message="input_dirs: field is required")
            if args.output_dir is None:
                abort(400, message="output_dir: field is required")
        else:
            if args.data_file is None:
                abort(400, message="data_file: field is required")

        if self.output_is_shared:
            args.output_dir = _plain_folder("output_dir", args.output_dir or "")
            if not self.requires_copy_job and args.input_dirs:
                args.input_dirs[0] = _plain_folder("input_dirs", args.input_dirs[0])

        if len(args.entrypoint) == 0:
            abort(400, message="entrypoint: cannot be empty")

        for s in args.env:
            if len(s.split("=", 1)) != 2:
                abort(400, message='env: must be a list of "key=value" strings')


class PluginJob(BaseJob):
    """Resource for checking status of and deleting a single plugin job."""

    step = JobStep.PLUGIN


class PluginJobFile(StorageResource):
    """Resource for retrieving plugin job output data.

    It does NOT schedule upload containers: the client schedules them.
    """

    def get(self, job_id: str, job_output_path: str = "") -> Response:
        """Send a job's output: the list of its files in JSON, or the files in a zip."""
        if self.output_is_shared:
            content = self._list_shared_output(job_id, job_output_path)
            extension = "json"
        elif self.requires_upload_job and job_output_path:
            content = self._list_staged_output(job_id, job_output_path)
            extension = "json"
        else:
            content = self._zip_output(job_id)
            extension = "zip"

        logger.info(f"Successfully retrieved job {job_id} output data")

        return Response(
            content.getvalue(),
            media_type=f"application/{extension}",
            headers={
                "Content-Disposition": _attachment(f"{job_id}.{extension}"),
                "Cache-Control": "no-cache",
            },
        )

    def _list_shared_output(self, job_id: str, output_path: str) -> io.BytesIO:
        """List the output in the client's folder, where fslink deletes every link."""
        if not output_path:
            abort(400, message="job_output_path: query parameter is required")

        output_path = _plain_folder("job_output_path", output_path)
        output_dir = self._local_path(output_path)
        if not os.path.isdir(output_dir):
            abort(404)

        storage: BaseStorage
        if self.storage_env == "filesystem":
            storage = FileSystemStorage(self.config)
        else:
            storage = FSLinkStorage(self.config)

        with self._storage_errors(job_id):
            content = storage.get_data(job_id, output_dir, job_output_path=output_path)
        return content

    def _list_staged_output(self, job_id: str, output_path: str) -> io.BytesIO:
        """List the output in the job's folder, for an upload job to send."""
        outgoing_dir = self._make_outgoing_dir(job_id)

        storage: ObjectStorage
        if self.storage_env == "swift":
            storage = SwiftStorage(self.config)
        else:
            storage = S3Storage(self.config)

        with self._storage_errors(job_id):
            content = storage.get_output_metadata(
                job_id, outgoing_dir, job_output_path=output_path.lstrip("/")
            )
        return content

    def _zip_output(self, job_id: str) -> io.BytesIO:
        """Zip the files of an output that is still in the job's folder."""
        outgoing_dir = self._make_outgoing_dir(job_id)
        storage = ZipFileStorage(self.config)
        with self._storage_errors(job_id):
            content = storage.get_data(job_id, outgoing_dir)
        return content

    def _make_outgoing_dir(self, job_id: str) -> str:
        """Return the folder of a job's output, made if the plugin has left none."""
        if not os.path.isdir(self._local_path(self._key_folder(job_id))):
            abort(404)  # a delete job has removed it, or the job never was

        outgoing_dir = self._local_path(self._key_folder(job_id, "outgoing"))
        if not os.path.exists(outgoing_dir):
            os.mkdir(outgoing_dir)
        return outgoing_dir

    @staticmethod
    @contextmanager
    def _storage_errors(job_id: str) -> Iterator[None]:
        """Answer a storage's error with a 500, but let its HTTPException through."""
        try:
            yield
        except HTTPException:
            raise
        except Exception as e:
            logger.exception(f"Error fetching job {job_id} output data")
            abort(500, message=str(e))


# ---------------------------------------------------------------------------
# UploadJobList / UploadJob
# ---------------------------------------------------------------------------


class UploadJobList(OpJobList[UploadForm]):
    """Resource for scheduling upload jobs, for Swift and S3 storage only.

    For other storage the upload is a no-op. POST is idempotent: it returns the status
    of the upload container that is there, unless that one failed, is undefined or was
    removed.
    """

    step = JobStep.UPLOAD
    params_file = "upload_params.json"

    def post(self, args: Annotated[UploadForm, Form()]) -> dict[str, Any]:
        """Schedule the job that sends a plugin's output to the storage."""
        return self.schedule(args)

    @override
    def _is_needed(self, job_id: str) -> bool:
        return self.requires_upload_job

    @override
    def _check_order(self, job_id: str) -> None:
        """Abort with a 409 unless the plugin job has finished, even with an error."""
        plugin_info = self._find_job_info(JobStep.PLUGIN, job_id)
        if plugin_info is None:
            abort(
                409,
                message="No plugin job found. A plugin job must "
                "complete before scheduling an upload job.",
            )
        elif plugin_info.status not in (
            JobStatus.finishedSuccessfully,
            JobStatus.finishedWithError,
        ):
            abort(
                409,
                message=f"Plugin job has not completed yet (status: "
                f"{plugin_info.status.value}). The plugin "
                f"job must finish before uploading.",
            )

    @override
    def _worker_params(self, job_id: str, args: UploadForm) -> dict[str, Any]:
        return {
            "jid": job_id,
            "job_output_path": args.job_output_path.lstrip("/"),
            "storage_env": self.storage_env,
        }


class UploadJob(BaseJob):
    """Resource for checking status of and deleting a single data upload job."""

    step = JobStep.UPLOAD


# ---------------------------------------------------------------------------
# DeleteJobList / DeleteJob
# ---------------------------------------------------------------------------


class DeleteJobList(OpJobList[RunForm]):
    """Resource for scheduling async data deletion jobs.

    POST schedules a container that removes the job's storebase data. POST is
    idempotent: it returns the status of the delete container that is there, unless
    that one failed, is undefined or was removed.
    """

    step = JobStep.DELETE
    params_file = "delete_params.json"
    moves_files = False

    def post(self, args: Annotated[RunForm, Form()]) -> dict[str, Any]:
        """Schedule the job that removes a run's folder."""
        return self.schedule(args)

    @override
    def _is_needed(self, job_id: str) -> bool:
        return os.path.isdir(self._local_path(self._key_folder(job_id)))

    @override
    def _check_order(self, job_id: str) -> None:
        """Abort with a 409 while another job of the run is active."""
        for step in (JobStep.COPY, JobStep.PLUGIN, JobStep.UPLOAD):
            info = self._find_job_info(step, job_id)
            if info and info.status in (JobStatus.started, JobStatus.notStarted):
                abort(
                    409,
                    message=f"The {step} job is still active "
                    f"(status: {info.status.value}). "
                    f"All jobs must finish before scheduling "
                    f"a delete job.",
                )

    @override
    def _worker_params(self, job_id: str, args: RunForm) -> dict[str, Any]:
        return {"jid": job_id}


class DeleteJob(BaseJob):
    """Resource for checking status of and deleting a single data delete job."""

    step = JobStep.DELETE

    @override
    def get(self, job_id: str) -> dict[str, Any]:
        """Return the job's status. Once it has succeeded, remove its empty folder."""
        response = super().get(job_id)
        if response["compute"]["status"] == JobStatus.finishedSuccessfully.value:
            key_dir = self._local_path(self._key_folder(job_id))
            try:
                os.rmdir(key_dir)
            except FileNotFoundError:
                pass
            except OSError:
                logger.warning(
                    f"Could not remove key directory {key_dir}; it may not be empty"
                )
        return response


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _plain_folder(field: str, path: str) -> str:
    """Return the storeBase folder that a client names, or abort if it is not plain."""
    # An fslink listing deletes the links in this folder, and a plugin may write to it.
    # So it is never the whole storeBase, nor outside it.
    folder = path.strip("/")
    if not is_plain_path(folder):
        abort(400, message=f"{field}: Invalid path: {path}")
    return folder


def _attachment(name: str) -> str:
    """Return the Content-Disposition header that makes a download of an answer."""
    if re.fullmatch(r"[a-zA-Z0-9_.-]+", name):  # what a job id is made of
        return f"attachment; filename={name}"
    # the name of a folder that no POST made, in the encoding of RFC 5987
    return f"attachment; filename*=UTF-8''{quote(name, safe='')}"


def _build_app_cmd(args, args_path_flags, entrypoint, plugin_type, inputdir, outputdir):
    """Build the full command for a plugin container."""
    cmd = list(entrypoint) + localize_path_args(args, args_path_flags, inputdir)
    if plugin_type == "ds":
        cmd.append(inputdir)
    cmd.append(outputdir)
    return cmd


def localize_path_args(
    args: list[str], path_flags: Collection[str], input_dir: str
) -> list[str]:
    """Replace the strings following path flags with the input directory.

    https://github.com/FNNDSC/CHRIS_docs/blob/7ac85e9ae1070947e6e2cda62747b427028229b0/SPEC.adoc#path-arguments
    """
    flags = frozenset(path_flags)
    localized = []
    remaining = iter(args)
    for arg in remaining:
        localized.append(arg)
        if arg in flags:
            next(remaining, None)  # its value, even one that looks like a flag
            localized.append(input_dir)
    return localized
