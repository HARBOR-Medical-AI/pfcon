"""Handle Swift-based storage.

An in-network pfcon uses it to download the data from Swift object storage directly.
"""

import logging
from collections.abc import Mapping
from typing import Any, override
import os
import json
import io

from swiftclient.exceptions import ClientException

from .managed_storage import ManagedStorage
from .swiftmanager import SwiftManager


logger = logging.getLogger(__name__)


class SwiftStorage(ManagedStorage):
    def __init__(self, config: Mapping[str, Any]) -> None:

        super().__init__(config)

        self.manager = SwiftManager(
            config["SWIFT_CONTAINER_NAME"], config["SWIFT_CONNECTION_PARAMS"]
        )

    @override
    def get_data(self, job_id: str, job_outgoing_dir: str, **kwargs: Any) -> io.BytesIO:
        """Upload the job's output, then return its file list for a remote origin."""
        self.upload_data(job_id, job_outgoing_dir, **kwargs)
        return self.get_output_metadata(job_id, job_outgoing_dir, **kwargs)

    def get_output_metadata(
        self, job_id: str, job_outgoing_dir: str, **kwargs: Any
    ) -> io.BytesIO:
        """Return the output files of the local outgoing directory, as JSON.

        The JSON holds the job_output_path and the list of the files' relative paths, as
        they are in object storage. No network I/O is performed.
        """
        swift_output_path = kwargs["job_output_path"]

        swift_rel_file_paths = []
        for root, dirs, files in os.walk(job_outgoing_dir):
            for filename in files:
                local_file_path = os.path.join(root, filename)

                if not os.path.islink(local_file_path) and not local_file_path.endswith(
                    ".chrislink"
                ):
                    rel_file_path = os.path.relpath(local_file_path, job_outgoing_dir)
                    swift_rel_file_paths.append(rel_file_path)

        data = {
            "job_output_path": swift_output_path,
            "rel_file_paths": swift_rel_file_paths,
        }
        return io.BytesIO(json.dumps(data).encode())

    def upload_data(self, job_id: str, job_outgoing_dir: str, **kwargs: Any) -> None:
        """Upload the outgoing files to Swift, under the folder job_output_path.

        Files that are already there are skipped, so that the upload is idempotent.
        """
        swift_output_path = kwargs["job_output_path"]
        try:
            files_already_in_swift = set(self.manager.ls(swift_output_path))
        except ClientException as e:
            logger.error(
                f"Error while listing swift storage files in {swift_output_path} "
                f"for job {job_id}, detail: {str(e)}"
            )
            raise

        for root, dirs, files in os.walk(job_outgoing_dir):
            for filename in files:
                local_file_path = os.path.join(root, filename)

                if not os.path.islink(local_file_path) and not local_file_path.endswith(
                    ".chrislink"
                ):
                    rel_file_path = os.path.relpath(local_file_path, job_outgoing_dir)
                    swift_file_path = os.path.join(swift_output_path, rel_file_path)

                    if swift_file_path not in files_already_in_swift:
                        try:
                            with open(local_file_path, "rb") as f:
                                self.manager.upload_obj(swift_file_path, f.read())
                        except ClientException as e:
                            logger.error(
                                f"Error while uploading file {swift_file_path} "
                                f"to swift storage for job {job_id},"
                                f" detail: {str(e)}"
                            )
                            raise
                        except Exception as e:
                            logger.error(
                                f"Failed to read file {local_file_path} for "
                                f"job {job_id}, detail: {str(e)}"
                            )
                            raise
