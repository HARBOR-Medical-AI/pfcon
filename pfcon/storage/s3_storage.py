"""Handle S3-based storage.

An in-network pfcon uses it to download the data from S3 object storage directly.
"""

import logging
from collections.abc import Mapping
from typing import Any, override
import os
import json
import io

from botocore.exceptions import ClientError

from .managed_storage import ManagedStorage
from .s3manager import S3Manager


logger = logging.getLogger(__name__)


class S3Storage(ManagedStorage):
    def __init__(self, config: Mapping[str, Any]) -> None:

        super().__init__(config)

        self.manager = S3Manager(
            config["S3_BUCKET_NAME"], config["S3_CONNECTION_PARAMS"]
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
        s3_output_path = kwargs["job_output_path"]

        s3_rel_file_paths = []
        for root, dirs, files in os.walk(job_outgoing_dir):
            for filename in files:
                local_file_path = os.path.join(root, filename)

                if not os.path.islink(local_file_path) and not local_file_path.endswith(
                    ".chrislink"
                ):
                    rel_file_path = os.path.relpath(local_file_path, job_outgoing_dir)
                    s3_rel_file_paths.append(rel_file_path)

        data = {"job_output_path": s3_output_path, "rel_file_paths": s3_rel_file_paths}
        return io.BytesIO(json.dumps(data).encode())

    def upload_data(self, job_id: str, job_outgoing_dir: str, **kwargs: Any) -> None:
        """Upload the outgoing files to S3, under the folder job_output_path.

        Files that are already there are skipped, so that the upload is idempotent.
        """
        s3_output_path = kwargs["job_output_path"]
        try:
            files_already_in_s3 = set(self.manager.ls(s3_output_path))
        except ClientError as e:
            logger.error(
                f"Error while listing s3 storage files in {s3_output_path} "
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
                    s3_file_path = os.path.join(s3_output_path, rel_file_path)

                    if s3_file_path not in files_already_in_s3:
                        try:
                            with open(local_file_path, "rb") as f:
                                self.manager.upload_obj(s3_file_path, f.read())
                        except ClientError as e:
                            logger.error(
                                f"Error while uploading file {s3_file_path} "
                                f"to s3 storage for job {job_id},"
                                f" detail: {str(e)}"
                            )
                            raise
                        except Exception as e:
                            logger.error(
                                f"Failed to read file {local_file_path} for "
                                f"job {job_id}, detail: {str(e)}"
                            )
                            raise
