"""Handle filesystem-based storage that follows ChRIS links.

An in-network pfcon uses it to access the data of a ChRIS shared filesystem directly.
It only assumes that the plugin container mounts the output directory of the shared
storage, read-write. Unlike the 'filesystem' storage, it supports ChRIS links.
"""

import logging
from collections.abc import Mapping
from typing import Any, override
import os
import json
import io


from .managed_storage import ManagedStorage
from .plain_fs import FilesystemManager


logger = logging.getLogger(__name__)


class FSLinkStorage(ManagedStorage):
    def __init__(self, config: Mapping[str, Any]) -> None:

        super().__init__(config)

        self.fs_mount_base_dir: str = config["STOREBASE_MOUNT"]
        # A copy job reads the storeBase through no symbolic link. A plugin that may
        # still run can put one in its output, pointing at another user's files.
        self.manager = FilesystemManager(self.fs_mount_base_dir)

    @override
    def get_data(self, job_id: str, job_outgoing_dir: str, **kwargs: Any) -> io.BytesIO:
        """List the output files of a job, as a JSON object.

        The folder is the job_output_path keyword argument, relative to the filesystem's
        base directory: the storebase mount directory. The JSON holds the
        job_output_path prefix and the list of the files' relative paths.

        Any .chrislink file found in the outgoing directory is removed: only upstream
        CUBE may author ChRIS links, never plugin output. Any symlink found there is
        removed too.
        """
        fs_rel_file_paths = []
        job_output_path = kwargs["job_output_path"]
        abs_path = os.path.join(self.fs_mount_base_dir, job_output_path)

        for root, dirs, files in os.walk(abs_path):
            rel_path = os.path.relpath(root, abs_path)
            if rel_path == ".":
                rel_path = ""

            # os.walk puts a symlink to a directory in dirs, since is_dir follows it.
            # The files pass alone would miss it. So dirs is cleaned first, in place,
            # and os.walk then skips what was removed.
            kept_dirs = []
            for dirname in dirs:
                dir_path = os.path.join(root, dirname)
                if os.path.islink(dir_path):
                    self._unlink_or_fail(
                        dir_path, job_id, entity="symlink", policy_plural="symlinks"
                    )
                    continue
                kept_dirs.append(dirname)
            dirs[:] = kept_dirs

            for filename in files:
                local_file_path = os.path.join(root, filename)

                if filename.endswith(".chrislink"):
                    self._unlink_or_fail(
                        local_file_path,
                        job_id,
                        entity=".chrislink file",
                        policy_plural="ChRIS links",
                    )
                    continue

                if os.path.islink(local_file_path):
                    self._unlink_or_fail(
                        local_file_path,
                        job_id,
                        entity="symlink",
                        policy_plural="symlinks",
                    )
                    continue

                fs_rel_file_paths.append(os.path.join(rel_path, filename))

        data = {"job_output_path": job_output_path, "rel_file_paths": fs_rel_file_paths}
        return io.BytesIO(json.dumps(data).encode())

    @staticmethod
    def _unlink_or_fail(path, job_id, *, entity, policy_plural):
        """Unlink an entry that a plugin may not write, re-raising OSError on failure.

        An attacker's entry that cannot be deleted, left in an output dir, is a
        security-relevant state. So a failed removal is fatal: the caller must let the
        exception propagate. The job then fails, rather than report success with a
        tainted output dir.

        `entity` is the singular noun of the log messages, such as '.chrislink file' or
        'symlink'. `policy_plural` is the noun of the policy statement, such as 'ChRIS
        links' or 'symlinks'.
        """
        logger.warning(
            f"Removing unauthorized {entity} {path} from job "
            f"{job_id} output; plugins are not allowed to "
            f"create {policy_plural}"
        )
        try:
            os.remove(path)
        except OSError:
            logger.exception(
                f"Failed to remove unauthorized {entity} {path} for job {job_id}"
            )
            raise
