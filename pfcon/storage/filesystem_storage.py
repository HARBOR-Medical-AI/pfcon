"""Handle filesystem-based storage.

An in-network pfcon uses it to access the data of a ChRIS shared filesystem directly.
It assumes that the plugin container mounts both directories of the shared storage. The
input directory is read-only, and the output one read-write.
"""

import logging
from collections.abc import Mapping
from typing import Any, override
import datetime
import os
import json
import io


from .base_storage import BaseStorage


logger = logging.getLogger(__name__)


class FileSystemStorage(BaseStorage):
    def __init__(self, config: Mapping[str, Any]) -> None:

        super().__init__(config)

        self.fs_mount_base_dir: str = config["STOREBASE_MOUNT"]

    @override
    def store_data(
        self, job_id: str, job_incoming_dir: str, data: Any, **kwargs: Any
    ) -> dict[str, Any]:
        """Count the number of files in the specified job incoming directory."""
        nfiles = 0
        for root, dirs, files in os.walk(job_incoming_dir):
            nfiles += len(files)

        logger.info(f"{nfiles} files found in file system for job {job_id}")
        return {
            "jid": job_id,
            "nfiles": nfiles,
            "timestamp": f"{datetime.datetime.now()}",
            "path": job_incoming_dir,
        }

    @override
    def get_data(self, job_id: str, job_outgoing_dir: str, **kwargs: Any) -> io.BytesIO:
        """List the output files of a job, as JSON ready to send to a remote origin.

        The folder is the job_output_path keyword argument, relative to the filesystem's
        base directory: the storebase mount directory. The JSON holds the
        job_output_path prefix and the list of the files' relative paths.
        """
        fs_rel_file_paths = []
        job_output_path = kwargs["job_output_path"]
        abs_path = os.path.join(self.fs_mount_base_dir, job_output_path)

        for root, dirs, files in os.walk(abs_path):
            rel_path = os.path.relpath(root, abs_path)
            if rel_path == ".":
                rel_path = ""

            for filename in files:
                local_file_path = os.path.join(root, filename)
                if not os.path.islink(local_file_path):
                    fs_rel_file_paths.append(os.path.join(rel_path, filename))

        data = {
            "job_output_path": kwargs["job_output_path"],
            "rel_file_paths": fs_rel_file_paths,
        }
        return io.BytesIO(json.dumps(data).encode())

    @override
    def delete_data(self, job_dir: str) -> None:
        """Delete job data from the local storage."""
        pass
