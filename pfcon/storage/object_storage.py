"""Object storage, Swift or S3, which an in-network pfcon reaches through its manager.

The op-job images run this module, so it imports only the standard library and the
modules of pfcon/storage. Each subclass imports the client of its service.
"""

import io
import json
import logging
import os
import stat
from typing import Any, Iterator, override

from .managed_storage import ManagedStorage
from .storagemanager import ObjectStorageManager


logger = logging.getLogger(__name__)


class ObjectStorage(ManagedStorage):
    """Swift or S3 storage: a job's files move between it and the storeBase.

    A copy job fetches the input into the job's incoming folder. Once the plugin has
    ended, an upload job sends its outgoing folder to the output folder that CUBE names.
    Each subclass sets ``manager`` from its settings.
    """

    manager: ObjectStorageManager

    @override
    def get_data(self, job_id: str, job_outgoing_dir: str, **kwargs: Any) -> io.BytesIO:
        """Upload the job's output, then return its file list for a remote origin."""
        self.upload_data(job_id, job_outgoing_dir, **kwargs)
        return self.get_output_metadata(job_id, job_outgoing_dir, **kwargs)

    def get_output_metadata(
        self, job_id: str, job_outgoing_dir: str, **kwargs: Any
    ) -> io.BytesIO:
        """Return the paths of the output files below job_output_path, in JSON."""
        # as they are in object storage, though no request is made
        data = {
            "job_output_path": kwargs["job_output_path"],
            "rel_file_paths": list(self._output_files(job_outgoing_dir)),
        }
        return io.BytesIO(json.dumps(data).encode())

    def upload_data(self, job_id: str, job_outgoing_dir: str, **kwargs: Any) -> None:
        """Upload the outgoing files under the folder job_output_path, several at once.

        Files that are already there are skipped, so that the upload is idempotent.
        """
        output_path = kwargs["job_output_path"]
        try:
            stored = set(self.manager.ls(output_path))
            pairs = []
            for relative in self._output_files(job_outgoing_dir):
                obj_path = os.path.join(output_path, relative)
                if obj_path not in stored:
                    pairs.append((obj_path, os.path.join(job_outgoing_dir, relative)))

            # with no file to upload, Swift would still be asked for a token
            if pairs:
                self.manager.upload_objs(pairs)
        except Exception as e:
            logger.error(
                f"Error while uploading the output of job {job_id} to "
                f"{output_path}, detail: {str(e)}"
            )
            raise

    @staticmethod
    def _output_files(job_outgoing_dir: str) -> Iterator[str]:
        """Yield the paths of the output's regular files below it, but ChRIS links."""
        # Only CUBE writes ChRIS links. A symbolic link of the plugin's points anywhere,
        # and the open of a FIFO would wait for a writer.
        for root, _, files in os.walk(job_outgoing_dir):
            for filename in files:
                local_file_path = os.path.join(root, filename)

                if stat.S_ISREG(os.lstat(local_file_path).st_mode) and not (
                    filename.endswith(".chrislink")
                ):
                    yield os.path.relpath(local_file_path, job_outgoing_dir)
