"""The base class of the storages."""

import io
import logging
import stat
from collections.abc import Mapping
from typing import Any, Iterator
import os
import abc
import shutil

from .link_expansion import LinkExpansion


logger = logging.getLogger(__name__)


class BaseStorage(abc.ABC):
    def __init__(self, config: Mapping[str, Any]) -> None:

        self.config = config

    @abc.abstractmethod
    def store_data(
        self, job_id: str, job_incoming_dir: str, data: Any, **kwargs: Any
    ) -> dict[str, Any]:
        """Store the files and directories of the input data in the incoming directory.

        What the data is, and how it is read, depends on the concrete storage subclass.
        """
        ...

    @abc.abstractmethod
    def get_data(self, job_id: str, job_outgoing_dir: str, **kwargs: Any) -> io.BytesIO:
        """Return the data of the local outgoing directory.

        What the data is depends on the concrete storage subclass.
        """
        ...

    def delete_data(self, job_dir: str) -> None:
        """Delete job data from the local storage."""
        shutil.rmtree(job_dir)

    def process_chrislink_files(self, job_incoming_dir: str) -> int:
        """Expand the ChRIS link files of a job's incoming folder, and count them."""
        return LinkExpansion(job_incoming_dir).run()

    @staticmethod
    def _output_files(job_outgoing_dir: str) -> Iterator[str]:
        """Yield the paths of the output's regular files, without ChRIS links."""
        # Only CUBE writes ChRIS links, and a plugin's symbolic link points anywhere.
        # The open of a FIFO would wait for a writer: it goes, as does an unreadable
        # folder, with a warning.
        for root, _, files in os.walk(
            job_outgoing_dir,
            onerror=lambda e: logger.warning(
                "Leaving %s out: %s", e.filename, e.strerror
            ),
        ):
            for filename in files:
                local_file_path = os.path.join(root, filename)
                mode = os.lstat(local_file_path).st_mode

                if stat.S_ISREG(mode) and not filename.endswith(".chrislink"):
                    yield os.path.relpath(local_file_path, job_outgoing_dir)
                elif not stat.S_ISREG(mode) and not stat.S_ISLNK(mode):
                    logger.warning(
                        "Leaving %s out: it is neither a file nor a folder",
                        local_file_path,
                    )
