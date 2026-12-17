"""The walk of a copy job's input and of the paths its ChRIS links lead to.

It comes after CUBE's InputWalker (plugininstances/services/assembly.py), which CUBE's
zip of a job's input runs. The op-job images run this module, so it imports only the
standard library and the modules of pfcon/storage.
"""

import logging
from collections import deque
from typing import Deque, Dict, Iterator, List

from .storagemanager import StorageManager, StorageObject, in_tree, plain_path


logger = logging.getLogger(__name__)


class InputWalker:
    """The objects of a path in storage and of the paths its link files lead to.

    They come as their listings go (``objects``). A walker reads each link file once
    (``target``). What it links is checked, then walked after the listing that met it.
    It is not walked when it is in the tree of a path walked already in the same walk.
    That also ends a loop of links. A path that the walks of several inputs lead to is
    walked in each.

    A link may not lead to the job's output folder or a folder above it, where the
    plugin writes. CUBE also refuses a path in the output, which pfcon need not: the
    output is empty when the copy runs. It refuses a path its owner may not access, and
    one in a running plugin's output. pfcon can check neither.
    """

    def __init__(self, storage: StorageManager, output: str, job_id: str) -> None:
        self._storage = storage
        # stripped as a link's target is, so that in_tree compares like with like
        self._output = output.strip("/")
        self._job_id = job_id
        # the path each link file read links, by link file
        self._linked: Dict[str, str] = {}

    def objects(self, path: str) -> Iterator[StorageObject]:
        """Yield every object of ``path`` and of the paths its link files lead to.

        An object in the trees of two link targets that overlap is met twice when the
        inner one is walked first.
        """
        walked: List[str] = []
        pending: Deque[str] = deque([path])

        while pending:
            top = pending.popleft()
            if any(in_tree(top, folder) for folder in walked):
                continue

            walked.append(top.rstrip("/"))

            for obj in self.listed(top):
                if obj.path.endswith(".chrislink"):
                    pending.append(self.target(obj.path))
                yield obj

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

    def target(self, path: str) -> str:
        """Return the plain path that a link file links, read once and checked."""
        # One that is not plain raises ValueError, as does one at the output or above it
        linked = self._linked.get(path)

        if linked is None:
            linked = self._linked[path] = self._checked(path, self.read(path))
        return linked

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
