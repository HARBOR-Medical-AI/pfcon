"""The base class of the storages."""

import io
from collections.abc import Mapping
from typing import Any
import os
import abc
import shutil

from .link_expansion import LinkExpansion
from .storagemanager import tree_relative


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
    def incoming_path(obj_path: str, input_path: str) -> str:
        """Return where an input's file goes, relative to the incoming directory."""
        # An input that names a file lands at its name, a file below it at its relative
        # path. A file reached through a link keeps its whole path, as in CUBE's zip.
        if obj_path == input_path:
            return os.path.basename(obj_path)
        relative = tree_relative(obj_path, input_path)
        # An object's key may hold an empty, '.' or '..' name. Those go, as when CUBE's
        # zip is extracted, so that no file lands outside the incoming directory.
        names = (obj_path if relative is None else relative).split("/")
        return "/".join(name for name in names if name not in ("", ".", ".."))
