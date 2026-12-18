"""The walk of a copy job's input and of the paths its ChRIS links lead to.

It comes after CUBE's InputWalker (plugininstances/services/assembly.py), which CUBE's
zip of a job's input runs. The op-job images run this module, so it imports only the
standard library and the modules of pfcon/storage.
"""

import logging
from collections import deque
from typing import Deque, Iterator, Set

from .storagemanager import StorageManager, StorageObject, in_tree, plain_path


logger = logging.getLogger(__name__)


class InputWalker:
    """The objects of a job's inputs and of the paths their link files lead to.

    ``objects`` yields them as storage lists them. Each one comes once, even when
    several inputs or links lead to it. A link file is read and its target checked at
    once. The target is walked after the listing that held the link, unless a walk
    listed it already, by itself or with a folder above it. That also ends a loop of
    links.

    A walker remembers the paths it walked, not the objects it met. An object under one
    of those paths was met already, unless it is in a folder that the walk left out. So
    its memory does not grow with the number of files.

    A link may not lead to the job's output folder or a folder above it, where the
    plugin writes. CUBE also refuses a path in the output, which pfcon need not: the
    output is empty when the copy runs. It refuses a path its owner may not access, and
    one in a running plugin's output. pfcon can check neither.
    """

    #: the most bytes of a link file, which holds one path: a larger one is refused
    LINK_SIZE = 2**16

    def __init__(self, storage: StorageManager, output: str, job_id: str) -> None:
        self._storage = storage
        # stripped as a link's target is, so that in_tree compares like with like
        self._output = output.strip("/")
        self._job_id = job_id
        # the inputs and the link targets whose trees were listed whole
        self._walked: Set[str] = set()
        #: how many link files the walks met
        self.links = 0

    def objects(self, path: str) -> Iterator[StorageObject]:
        """Yield every object of an input, and of what its link files lead to.

        ``path`` is plain. An object that an earlier walk met is left out.
        """
        pending: Deque[str] = deque([path])
        queued = {path}

        while pending:
            top = pending.popleft()
            if self._met(top):
                continue

            for obj in self.listed(top):
                if self._met(obj.path):
                    continue
                if obj.path.endswith(".chrislink"):
                    self.links += 1
                    target = self.target(obj)
                    if target not in queued:
                        queued.add(target)
                        pending.append(target)
                yield obj
            self._walked.add(top)

    def _met(self, path: str) -> bool:
        """Return whether a walk of this walker listed what is at a path."""
        # The nearest folder above the path that was walked or left out decides. A walk
        # listed what is under a path it walked, but nothing in a folder it left out.
        while path and path not in self._walked:
            if path in self._storage.left_out:
                return False
            path = path.rpartition("/")[0]
        return bool(path)

    def listed(self, path: str) -> Iterator[StorageObject]:
        """Yield what ``StorageManager.tree`` lists at ``path``, logging a failure."""
        try:
            yield from self._storage.tree(path)
        except Exception as e:
            logger.error(
                f"Error while listing storage files in {path} for job "
                f"{self._job_id}, detail: {str(e)}"
            )
            raise

    def read(self, path: str) -> bytes:
        """Return the contents of the object at ``path``, logging a failure."""
        try:
            return self._storage.download_obj(path)
        except Exception as e:
            logger.error(
                f"Error while downloading file {path} from storage for job "
                f"{self._job_id}, detail: {str(e)}"
            )
            raise

    def target(self, link: StorageObject) -> str:
        """Return the plain path that a link file links, or raise ValueError."""
        # One that is not plain is refused, as is one at the output or above it
        if link.size > self.LINK_SIZE:
            logger.error(
                f"Found invalid link file {link.path} for job {self._job_id}, "
                f"of {link.size} bytes"
            )
            raise ValueError(f"Too large for a link file: {link.path}")
        return self._checked(link.path, self.read(link.path))

    def _checked(self, path: str, contents: bytes) -> str:
        """Return the target that a link file holds, or raise ValueError."""
        try:
            target = plain_path(contents.decode())
        except ValueError as e:  # UnicodeDecodeError too
            logger.error(
                f"Found invalid input path in link file {path} for job "
                f"{self._job_id}, detail: {str(e)}"
            )
            raise

        if in_tree(self._output, target):
            logger.error(
                f"Found invalid input path {target} for job {self._job_id} pointing "
                f"to an ancestor of the job output dir: {self._output}"
            )
            raise ValueError(f"Invalid input path: {target}")
        return target
