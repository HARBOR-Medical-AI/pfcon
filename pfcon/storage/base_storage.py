"""The base class of the storages."""

import io
import logging
import stat
from collections.abc import Mapping
from typing import Any, Iterator, override
import abc
import shutil

from .link_expansion import LinkExpansion
from .plain_fs import FilesystemManager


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
        # A FIFO, whose open would wait for a writer, is left out with a warning. So is
        # a subfolder that may not be read, but the outgoing folder itself raises.
        try:
            for obj in OutputFolder(job_outgoing_dir).files():
                if not obj.path.endswith(".chrislink"):
                    yield obj.path
        except FileNotFoundError as e:
            logger.warning("Leaving %s out: %s", job_outgoing_dir, e.strerror)


class OutputFolder(FilesystemManager):
    """The files of a plugin's output, whose symbolic links go without a warning."""

    @override
    def _leave_out(self, path: str, mode: int) -> None:
        if not stat.S_ISLNK(mode):  # a plugin may write any number of links
            super()._leave_out(path, mode)
