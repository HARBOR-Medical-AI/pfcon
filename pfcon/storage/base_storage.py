"""Module containining the base abstract class for handling data storage."""

import io
import logging
from collections.abc import Mapping
from typing import Any
import os
import abc
import shutil, errno

from .storagemanager import in_tree, tree_relative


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
        """Expand the ChRIS link files of the job's incoming directory tree.

        Each link file gives way to a folder named after the source dir it points to,
        with a copy of that source. Return the number of links.
        """
        self.job_incoming_dir = job_incoming_dir
        self._linked_paths: set[str] = set()
        self._nlinks = 0
        self._already_copied_src_set: set[str] = set()

        self._process_chrislink_files(job_incoming_dir)

        linked_path_top_folders = set()
        for path in self._linked_paths:
            linked_path_top_folders.add(path.split("/", 1)[0])

        for folder in linked_path_top_folders:
            if folder not in self._linked_paths:
                try:
                    self.deletesrc(os.path.join(job_incoming_dir, folder))
                except FileNotFoundError:
                    pass
        return self._nlinks

    def _process_chrislink_files(self, directory):
        """Expand ChRIS link files into the folders they point to, and remove them.

        This recurses into the directory tree. os.scandir snapshots a directory before
        the expansion. So the outer loop skips the directories that copysrc creates:
        only the explicit recursive call on dst_path walks them. os.walk walked them
        twice.
        """
        try:
            with os.scandir(directory) as it:
                entries = list(it)
        except (FileNotFoundError, NotADirectoryError):
            return

        subdirs = []
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                subdirs.append(entry.path)
                continue

            if not (
                entry.is_file(follow_symlinks=False)
                and entry.name.endswith(".chrislink")
            ):
                continue

            link_file_path = entry.path

            if not any(
                in_tree(link_file_path, p) for p in self._already_copied_src_set
            ):  # only expand a link once
                with open(link_file_path, "rb") as f:
                    rel_path = f.read().decode().strip()
                    abs_path = os.path.join(self.job_incoming_dir, rel_path)

                    if os.path.isfile(abs_path):
                        rel_path = os.path.dirname(rel_path)
                        abs_path = os.path.dirname(abs_path)

                    source_trace_dir = rel_path.replace("/", "_")
                    dst_path = os.path.join(directory, source_trace_dir)

                    if not os.path.isdir(dst_path):  # only copy once to a dest path
                        try:
                            self.copysrc(abs_path, dst_path)
                        except FileNotFoundError:
                            pass
                        self._already_copied_src_set.add(abs_path)
                        self._process_chrislink_files(dst_path)  # recursive call

                    self._linked_paths.add(rel_path)

                os.remove(link_file_path)
                self._nlinks += 1

        for subdir in subdirs:
            self._process_chrislink_files(subdir)

    @staticmethod
    def incoming_path(obj_path: str, input_path: str) -> str:
        """Return where an input's file goes, relative to the incoming directory."""
        # An input that names a file lands at its name, a file below it at its relative
        # path. A file reached through a link keeps its whole path, as in CUBE's zip.
        if obj_path == input_path:
            return os.path.basename(obj_path)
        relative = tree_relative(obj_path, input_path)
        # an object's key may hold a double slash, which must not make the path absolute
        return (obj_path if relative is None else relative).lstrip("/")

    @staticmethod
    def _link_or_copy(src, dst):
        """Hard-link src to dst, or copy its data if a link is cross-device or fails."""
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy(src, dst)

    @staticmethod
    def copysrc(src, dst):
        """Copy src (file or directory tree) to dst.

        Prefers hard links over data copies: both source and destination are always
        inside job_incoming_dir (same POSIX filesystem), so os.link is O(1) instead
        of O(bytes).  Falls back to a regular copy on any OSError (e.g. EXDEV).
        """
        try:
            shutil.copytree(src, dst, copy_function=BaseStorage._link_or_copy)
        except OSError as e:
            if e.errno in (errno.ENOTDIR, errno.EINVAL):
                BaseStorage._link_or_copy(src, dst)
            else:
                raise

    @staticmethod
    def deletesrc(src):
        try:
            shutil.rmtree(src)
        except OSError as e:
            if e.errno in (errno.ENOTDIR, errno.EINVAL):
                os.remove(src)
            else:
                raise
