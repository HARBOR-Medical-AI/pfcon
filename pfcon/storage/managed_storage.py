"""The storage whose files a storage manager reads: fslink, Swift and S3.

The op-job images run this module, so it imports only the standard library and the
modules of pfcon/storage.
"""

import datetime
import logging
import os
from typing import Any, Dict, Set, override

from .base_storage import BaseStorage
from .input_walker import InputWalker
from .storagemanager import StorageManager, is_plain_path, plain_path, tree_relative


logger = logging.getLogger(__name__)


class ManagedStorage(BaseStorage):
    """A storage whose copy job fetches a job's input through a storage manager.

    Each subclass sets ``manager``: fslink the storeBase's, and object storage the
    service's.
    """

    manager: StorageManager

    @override
    def store_data(
        self, job_id: str, job_incoming_dir: str, data: Any, **kwargs: Any
    ) -> dict[str, Any]:
        """Fetch the files of each input path and of the paths its links lead to.

        ``data`` lists the input paths. Each file is fetched once, at its place for the
        first input whose walk meets it (``incoming_path``). When two files land at one
        place, the last one met stays, as in CUBE's zip. Then the links are expanded.
        """
        walker = InputWalker(self.manager, kwargs["job_output_path"], job_id)
        fetched: Set[str] = set()
        objects: Dict[str, str] = {}  # the object of each local file

        for input_path in data:
            top = self._checked_input(input_path, job_id)

            for obj in walker.objects(top):
                if obj.path not in fetched:
                    fetched.add(obj.path)
                    local = self.incoming_path(obj.path, top)
                    if not local:  # a key such as x/.. under x: no name is left
                        logger.warning("Leaving %s out: it names no file", obj.path)
                        continue
                    objects[os.path.join(job_incoming_dir, local)] = obj.path

        # with no file to fetch, Swift would still be asked for a token
        if objects:
            try:
                self.manager.download_objs((obj, f) for f, obj in objects.items())
            except Exception as e:
                logger.error(
                    f"Error while fetching the input files of job {job_id}, "
                    f"detail: {str(e)}"
                )
                raise

        nfiles = len(objects)
        logger.info(f"{nfiles} files fetched for job {job_id}")

        nlinks = self.process_chrislink_files(job_incoming_dir)
        return {
            "jid": job_id,
            "nfiles": nfiles - nlinks,
            "timestamp": f"{datetime.datetime.now()}",
            "path": job_incoming_dir,
        }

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
        return "/".join(name for name in names if is_plain_path(name))

    @staticmethod
    def _checked_input(input_path: str, job_id: str) -> str:
        """Return an input path as a plain path, or raise ValueError."""
        try:
            return plain_path(input_path)
        except ValueError:
            logger.error(f"Found invalid input path {input_path!r} for job {job_id}")
            raise
