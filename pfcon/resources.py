import io
import os
import logging
import re
import zipfile
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any, override
import jwt

from flask import Response, request, send_file, current_app as app
from flask_restful import reqparse, abort, Resource
from werkzeug.exceptions import HTTPException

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
    StorageResource,
)


logger = logging.getLogger(__name__)

parser_auth = reqparse.RequestParser(bundle_errors=True)
parser_auth.add_argument("pfcon_user", dest="pfcon_user", required=True)
parser_auth.add_argument("pfcon_password", dest="pfcon_password", required=True)


class Auth(Resource):
    """Authorization resource."""

    def __init__(self):
        super(Auth, self).__init__()

        self.pfcon_user = app.config.get("PFCON_USER")
        self.pfcon_password = app.config.get("PFCON_PASSWORD")
        self.secret_key = app.config.get("SECRET_KEY")

    def post(self):
        args = parser_auth.parse_args()

        if not self.check_credentials(args.pfcon_user, args.pfcon_password):
            abort(400, message="Unable to log in with provided credentials.")
        return {"token": self.create_token()}

    def check_credentials(self, user, password):
        return user == self.pfcon_user and password == self.pfcon_password

    def create_token(self):
        dt = datetime.now() + timedelta(days=2)
        return jwt.encode(
            {"pfcon_user": self.pfcon_user, "exp": dt},
            self.secret_key,
            algorithm="HS256",
        )

    @staticmethod
    def check_token():
        bearer_token = request.headers.get("Authorization", "")

        if not bearer_token:
            abort(401, message="Missing authorization header.")

        if not bearer_token.startswith("Bearer "):
            abort(401, message="Invalid authorization header.")

        token = bearer_token.split(" ")[1]

        try:
            jwt.decode(token, app.config.get("SECRET_KEY"), algorithms=["HS256"])
        except jwt.ExpiredSignatureError:
            logger.info("Expired authorization token")
            abort(401, message="Expired authorization token.")
        except jwt.InvalidTokenError:
            logger.info("Invalid authorization token")
            abort(401, message="Invalid authorization token.")


class HealthCheck(Resource):
    """Health check resource."""

    def get(self):
        return {"health": "OK"}


# ---------------------------------------------------------------------------
# Parsers for client-managed job resources
# ---------------------------------------------------------------------------


def _job_id(value: str) -> str:
    """Return the id that a client gives a run, without the slashes before it."""
    # It names the run's jobs and its folder. No engine takes another name for a job,
    # and one with a slash could lead to another user's folder.
    job_id = value.lstrip("/")
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", job_id):
        raise ValueError(f"Invalid job id: {value}")
    return job_id


#: what each of the four POSTs takes: the id of the run
parser_run = reqparse.RequestParser(bundle_errors=True)
parser_run.add_argument("jid", dest="jid", type=_job_id, required=True, location="form")

parser_plugin = parser_run.copy()
parser_plugin.add_argument(
    "args", dest="args", type=str, action="append", location="form", default=[]
)
parser_plugin.add_argument(
    "args_path_flags",
    dest="args_path_flags",
    type=str,
    action="append",
    location="form",
    default=[],
)
parser_plugin.add_argument("auid", dest="auid", required=True, location="form")
parser_plugin.add_argument(
    "number_of_workers",
    dest="number_of_workers",
    type=int,
    required=True,
    location="form",
)
parser_plugin.add_argument(
    "cpu_limit", dest="cpu_limit", type=int, required=True, location="form"
)
parser_plugin.add_argument(
    "memory_limit", dest="memory_limit", type=int, required=True, location="form"
)
parser_plugin.add_argument(
    "gpu_limit", dest="gpu_limit", type=int, required=True, location="form"
)
parser_plugin.add_argument("image", dest="image", required=True, location="form")
parser_plugin.add_argument(
    "entrypoint",
    dest="entrypoint",
    type=str,
    required=True,
    action="append",
    location="form",
)
parser_plugin.add_argument(
    "type", dest="type", choices=("ds", "fs", "ts"), required=True, location="form"
)
parser_plugin.add_argument(
    "env", dest="env", type=str, action="append", location="form", default=[]
)
parser_plugin.add_argument(
    "input_dirs",
    dest="input_dirs",
    required=False,
    type=str,
    action="append",
    location="form",
)
parser_plugin.add_argument(
    "output_dir", dest="output_dir", required=False, location="form"
)
parser_plugin.add_argument(
    "data_file", dest="data_file", required=False, location="files"
)

parser_copy = parser_run.copy()
parser_copy.add_argument(
    "input_dirs",
    dest="input_dirs",
    required=False,
    type=str,
    action="append",
    location="form",
    default=[],
)
parser_copy.add_argument(
    "output_dir", dest="output_dir", required=True, location="form"
)

parser_upload = parser_run.copy()
parser_upload.add_argument(
    "job_output_path", dest="job_output_path", required=True, location="form"
)

parser_delete = parser_run.copy()


# ---------------------------------------------------------------------------
# CopyJobList / CopyJob
# ---------------------------------------------------------------------------


class CopyJobList(OpJobList):
    """Resource for scheduling copy jobs, for fslink, Swift and S3 storage only.

    For other storage the copy is a no-op. POST is idempotent: it returns the status of
    the copy container that is there, unless that one failed or is undefined.
    """

    step = JobStep.COPY
    parser = parser_copy
    params_file = "job_params.json"

    @override
    def _is_needed(self, job_id: str) -> bool:
        return self.requires_copy_job

    @override
    def _worker_params(self, job_id: str, args: Any) -> dict[str, Any]:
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
    that one failed or is undefined.
    """

    step = JobStep.PLUGIN

    def post(self):
        args = parser_plugin.parse_args()
        self._validate_data(args)

        job_id = args.jid
        logger.info(f"Received plugin job {job_id}")

        d_compute = self._existing_job(job_id)
        if d_compute is not None:
            return {"data": {}, "compute": d_compute}, 201

        if self.requires_copy_job:
            self._check_copy_job(job_id)
            d_info: dict[str, Any] = {}  # the copy job has staged the input
            input_dir = self._key_folder(job_id, "incoming")
            output_dir = self._make_output_dir(args, job_id)
        else:
            input_dir, output_dir, d_info = self._process_data(args, job_id)

        d_compute = self._process_compute(args, job_id, input_dir, output_dir)
        return {"data": d_info, "compute": d_compute}, 201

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

    def _make_output_dir(self, args: Any, job_id: str) -> str:
        """Return the storeBase folder in which a plugin writes its output."""
        if self.output_is_shared:
            shared_dir: str = args.output_dir  # the client has made it
            return shared_dir

        output_dir = self._key_folder(job_id, "outgoing")
        outgoing_dir = self._local_path(output_dir)
        os.makedirs(outgoing_dir, exist_ok=True)
        # the plugin runs as CONTAINER_USER, which can be any UID of a range
        os.chmod(outgoing_dir, 0o777)  # nosec B103 - the plugin writes its output here
        return output_dir

    def _process_data(self, args, job_id):
        """Stage the input of a job while its client waits: filesystem and zipfile."""
        input_dir = self._key_folder(job_id, "incoming")
        output_dir = self._key_folder(job_id, "outgoing")

        if self.pfcon_innetwork and self.storage_env == "filesystem":
            input_dir = args.input_dirs[0]
            output_dir = args.output_dir
            incoming_dir = self._local_path(input_dir)
            storage: BaseStorage = FileSystemStorage(app.config)

            try:
                d_info = storage.store_data(job_id, incoming_dir, None)
            except Exception as e:
                logger.error(
                    f"Error while accessing files from shared "
                    f"filesystem for job {job_id}, detail: {str(e)}"
                )
                abort(
                    400,
                    message="input_dirs: Error accessing files from shared filesystem",
                )
            return input_dir, output_dir, d_info

        incoming_dir = self._local_path(input_dir)
        os.makedirs(incoming_dir, exist_ok=True)

        if not self.pfcon_innetwork and self.storage_env == "zipfile":
            outgoing_dir = self._local_path(output_dir)
            os.makedirs(outgoing_dir, exist_ok=True)
            storage = ZipFileStorage(app.config)
            data_file = request.files["data_file"]

            try:
                d_info = storage.store_data(job_id, incoming_dir, data_file)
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
        return input_dir, output_dir, d_info

    def _process_compute(
        self, args: Any, job_id: str, input_dir: str, output_dir: str
    ) -> dict[str, str]:
        """Schedule the plugin's job, and return the response for it."""
        env = list(args.env)  # it can be the parser's default, which requests share
        if app.config.get("ENABLE_HOME_WORKAROUND"):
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

    def _validate_data(self, args):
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
            if request.files["data_file"] is None:
                abort(400, message="data_file: field is required")

        if self.output_is_shared:
            args.output_dir = _plain_folder("output_dir", args.output_dir)
            if not self.requires_copy_job:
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

    def get(self, job_id: str) -> Response:
        """Send a job's output: the list of its files in JSON, or the files in a zip."""
        output_path = request.args.get("job_output_path", "")

        if self.output_is_shared:
            content = self._list_shared_output(job_id, output_path)
            extension = "json"
        elif self.requires_upload_job and output_path:
            content = self._list_uploaded_output(job_id, output_path)
            extension = "json"
        else:
            content = self._zip_output(job_id)
            extension = "zip"

        logger.info(f"Successfully retrieved job {job_id} output data")

        return send_file(
            content,
            download_name=f"{job_id}.{extension}",
            as_attachment=True,
            mimetype=f"application/{extension}",
        )

    def _list_shared_output(self, job_id: str, output_path: str) -> io.BytesIO:
        """List the files that a plugin wrote into the client's own filesystem."""
        if not output_path:
            abort(400, message="job_output_path: query parameter is required")

        output_path = _plain_folder("job_output_path", output_path)
        output_dir = self._local_path(output_path)
        if not os.path.isdir(output_dir):
            abort(404)

        storage: BaseStorage
        if self.storage_env == "filesystem":
            storage = FileSystemStorage(app.config)
        else:
            storage = FSLinkStorage(app.config)

        with self._storage_errors(job_id):
            content = storage.get_data(job_id, output_dir, job_output_path=output_path)
        return content

    def _list_uploaded_output(self, job_id: str, output_path: str) -> io.BytesIO:
        """List the files of an output by the paths that its upload job gives them."""
        outgoing_dir = self._make_outgoing_dir(job_id)

        storage: ObjectStorage
        if self.storage_env == "swift":
            storage = SwiftStorage(app.config)
        else:
            storage = S3Storage(app.config)

        with self._storage_errors(job_id):
            content = storage.get_output_metadata(
                job_id, outgoing_dir, job_output_path=output_path.lstrip("/")
            )
        return content

    def _zip_output(self, job_id: str) -> io.BytesIO:
        """Zip the files of an output that is still in the job's folder."""
        if not os.path.isdir(self._local_path(self._key_folder(job_id))):
            abort(404)

        outgoing_dir = self._make_outgoing_dir(job_id)
        storage = ZipFileStorage(app.config)
        with self._storage_errors(job_id):
            content = storage.get_data(job_id, outgoing_dir)
        return content

    def _make_outgoing_dir(self, job_id: str) -> str:
        """Return the folder of a job's output, made if the plugin has left none."""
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


class UploadJobList(OpJobList):
    """Resource for scheduling upload jobs, for Swift and S3 storage only.

    For other storage the upload is a no-op. POST is idempotent: it returns the status
    of the upload container that is there, unless that one failed or is undefined.
    """

    step = JobStep.UPLOAD
    parser = parser_upload
    params_file = "upload_params.json"

    @override
    def _is_needed(self, job_id: str) -> bool:
        return self.requires_upload_job

    @override
    def _check_order(self, job_id: str) -> None:
        """Abort with a 409 unless the plugin job has finished, well or not."""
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
    def _worker_params(self, job_id: str, args: Any) -> dict[str, Any]:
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


class DeleteJobList(OpJobList):
    """Resource for scheduling async data deletion jobs.

    POST schedules a container that removes the job's storebase data. POST is
    idempotent: it returns the status of the delete container that is there, unless
    that one failed or is undefined.
    """

    step = JobStep.DELETE
    parser = parser_delete
    params_file = "delete_params.json"
    uses_storage_service = False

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
    def _worker_params(self, job_id: str, args: Any) -> dict[str, Any]:
        return {"jid": job_id}


class DeleteJob(BaseJob):
    """Resource for checking status of and deleting a single data delete job."""

    step = JobStep.DELETE

    @override
    def get(self, job_id: str) -> dict[str, Any]:
        """Return the job's status. Its success removes the emptied key folder."""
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
    if len(args) == 0:
        return args

    if args[0] in path_flags:
        return [args[0], input_dir] + localize_path_args(
            args[2:], path_flags, input_dir
        )
    return args[0:1] + localize_path_args(args[1:], path_flags, input_dir)
