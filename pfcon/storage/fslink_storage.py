"""Handle filesystem-based storage that follows ChRIS links.

An in-network pfcon uses it to access the data of a ChRIS shared filesystem directly.
It only assumes that the plugin container mounts the output directory of the shared
storage, read-write. Unlike the 'filesystem' storage, it supports ChRIS links.
"""

import logging
from collections.abc import Mapping
from typing import Any, override
import datetime
import os
import shutil
import json
import io


from .base_storage import BaseStorage
from .storagemanager import in_tree


logger = logging.getLogger(__name__)


class FSLinkStorage(BaseStorage):
    def __init__(self, config: Mapping[str, Any]) -> None:

        super().__init__(config)

        self.fs_mount_base_dir: str = config["STOREBASE_MOUNT"]

    @override
    def store_data(
        self, job_id: str, job_incoming_dir: str, data: Any, **kwargs: Any
    ) -> dict[str, Any]:
        """Copy the file tree of each input folder into the job's incoming directory.

        The data is the list of input folders: storage prefixes of the filesystem.
        """
        self.job_id = job_id
        self.job_output_path = kwargs["job_output_path"]

        all_file_paths = set()

        for storage_path in data:
            storage_path = storage_path.strip("/")
            file_paths: set[str] = set()
            visited_paths: set[str] = set()

            self._find_all_file_paths(storage_path, file_paths, visited_paths)

            for f_path in file_paths:
                if f_path not in all_file_paths:  # copy a given file only once
                    fs_file_path = os.path.join(self.fs_mount_base_dir, f_path)

                    rel_file_path = f_path.replace(storage_path, "", 1).lstrip("/")
                    local_file_path = os.path.join(job_incoming_dir, rel_file_path)

                    try:
                        shutil.copy(fs_file_path, local_file_path)
                    except FileNotFoundError:
                        os.makedirs(os.path.dirname(local_file_path))
                        shutil.copy(fs_file_path, local_file_path)

                    all_file_paths.add(f_path)

        nfiles = len(all_file_paths)
        logger.info(f"{nfiles} files fetched from the filesystem for job {job_id}")

        nlinks = self.process_chrislink_files(job_incoming_dir)
        nfiles -= nlinks

        return {
            "jid": job_id,
            "nfiles": nfiles,
            "timestamp": f"{datetime.datetime.now()}",
            "path": job_incoming_dir,
        }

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

    @override
    def delete_data(self, job_dir: str) -> None:
        """Delete job data from the local storage."""
        shutil.rmtree(job_dir)

    def _find_all_file_paths(self, storage_path, file_paths, visited_paths):
        """Find all file paths under a storage path (prefix), following ChRIS links.

        The file_paths set argument collects them.
        """
        if not any(
            in_tree(storage_path, p) for p in visited_paths
        ):  # avoid infinite loops
            visited_paths.add(storage_path)
            job_id = self.job_id
            job_output_path = self.job_output_path
            fs_abs_path = os.path.join(self.fs_mount_base_dir, storage_path)

            l_ls = []
            if os.path.isfile(fs_abs_path):
                l_ls.append(fs_abs_path)
            else:
                for root, dirs, files in os.walk(fs_abs_path):
                    for filename in files:
                        l_ls.append(os.path.join(root, filename))

            for abs_file_path in l_ls:
                if abs_file_path.endswith(".chrislink"):
                    try:
                        with open(abs_file_path, "rb") as f:
                            linked_path = f.read().decode().strip()
                    except Exception as e:
                        logger.error(
                            f"Failed to read file {abs_file_path} for "
                            f"job {job_id}, detail: {str(e)}"
                        )
                        raise

                    if f"{job_output_path}/".startswith(linked_path.rstrip("/") + "/"):
                        # link files are not allowed to point to the job output dir or
                        # any of its ancestors
                        logger.error(
                            f"Found invalid input path {linked_path} for job "
                            f"{job_id} pointing to an ancestor of the job "
                            f"output dir: {job_output_path}"
                        )
                        raise ValueError(f"Invalid input path: {linked_path}")

                    self._find_all_file_paths(
                        linked_path, file_paths, visited_paths
                    )  # recursive call
                file_paths.add(
                    abs_file_path.replace(self.fs_mount_base_dir, "", 1).lstrip("/")
                )
