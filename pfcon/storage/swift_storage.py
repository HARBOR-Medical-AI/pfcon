"""Handle Swift-based storage.

An in-network pfcon uses it to download the data from Swift object storage directly.
"""

import logging
from collections.abc import Mapping
from typing import Any, override
import datetime
import os
import json
import io

from swiftclient.exceptions import ClientException

from .base_storage import BaseStorage
from .storagemanager import in_tree
from .swiftmanager import SwiftManager


logger = logging.getLogger(__name__)


class SwiftStorage(BaseStorage):
    def __init__(self, config: Mapping[str, Any]) -> None:

        super().__init__(config)

        self.swift_manager = SwiftManager(
            config["SWIFT_CONTAINER_NAME"], config["SWIFT_CONNECTION_PARAMS"]
        )

    @override
    def store_data(
        self, job_id: str, job_incoming_dir: str, data: Any, **kwargs: Any
    ) -> dict[str, Any]:
        """Fetch the files under each prefix of the data into the incoming directory."""
        self.job_id = job_id
        self.job_output_path = kwargs["job_output_path"]

        all_obj_paths = set()

        for swift_path in data:
            swift_path = swift_path.strip("/")
            obj_paths: set[str] = set()
            visited_paths: set[str] = set()

            self._find_all_storage_object_paths(swift_path, obj_paths, visited_paths)

            for obj_path in obj_paths:
                if obj_path not in all_obj_paths:  # download a given file only once
                    try:
                        contents = self.swift_manager.download_obj(obj_path)
                    except ClientException as e:
                        logger.error(
                            f"Error while downloading file {obj_path} from swift "
                            f"storage for job {job_id}, detail: {str(e)}"
                        )
                        raise

                    rel_file_path = self.incoming_path(obj_path, swift_path)
                    local_file_path = os.path.join(job_incoming_dir, rel_file_path)

                    try:
                        with open(local_file_path, "wb") as f:
                            f.write(contents)
                    except FileNotFoundError:
                        os.makedirs(os.path.dirname(local_file_path))
                        with open(local_file_path, "wb") as f:
                            f.write(contents)

                    all_obj_paths.add(obj_path)

        nfiles = len(all_obj_paths)
        logger.info(f"{nfiles} files fetched from swift storage for job {job_id}")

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
        """Upload the job's output, then return its file list for a remote origin."""
        self.upload_data(job_id, job_outgoing_dir, **kwargs)
        return self.get_output_metadata(job_id, job_outgoing_dir, **kwargs)

    def get_output_metadata(
        self, job_id: str, job_outgoing_dir: str, **kwargs: Any
    ) -> io.BytesIO:
        """Return the output files of the local outgoing directory, as JSON.

        The JSON holds the job_output_path and the list of the files' relative paths, as
        they are in object storage. No network I/O is performed.
        """
        swift_output_path = kwargs["job_output_path"]

        swift_rel_file_paths = []
        for root, dirs, files in os.walk(job_outgoing_dir):
            for filename in files:
                local_file_path = os.path.join(root, filename)

                if not os.path.islink(local_file_path) and not local_file_path.endswith(
                    ".chrislink"
                ):
                    rel_file_path = os.path.relpath(local_file_path, job_outgoing_dir)
                    swift_rel_file_paths.append(rel_file_path)

        data = {
            "job_output_path": swift_output_path,
            "rel_file_paths": swift_rel_file_paths,
        }
        return io.BytesIO(json.dumps(data).encode())

    def upload_data(self, job_id: str, job_outgoing_dir: str, **kwargs: Any) -> None:
        """Upload the outgoing files to Swift, under the prefix job_output_path.

        Files that are already there are skipped, so that the upload is idempotent.
        """
        swift_output_path = kwargs["job_output_path"]
        try:
            files_already_in_swift = set(self.swift_manager.ls(swift_output_path))
        except ClientException as e:
            logger.error(
                f"Error while listing swift storage files in {swift_output_path} "
                f"for job {job_id}, detail: {str(e)}"
            )
            raise

        for root, dirs, files in os.walk(job_outgoing_dir):
            for filename in files:
                local_file_path = os.path.join(root, filename)

                if not os.path.islink(local_file_path) and not local_file_path.endswith(
                    ".chrislink"
                ):
                    rel_file_path = os.path.relpath(local_file_path, job_outgoing_dir)
                    swift_file_path = os.path.join(swift_output_path, rel_file_path)

                    if swift_file_path not in files_already_in_swift:
                        try:
                            with open(local_file_path, "rb") as f:
                                self.swift_manager.upload_obj(swift_file_path, f.read())
                        except ClientException as e:
                            logger.error(
                                f"Error while uploading file {swift_file_path} "
                                f"to swift storage for job {job_id},"
                                f" detail: {str(e)}"
                            )
                            raise
                        except Exception as e:
                            logger.error(
                                f"Failed to read file {local_file_path} for "
                                f"job {job_id}, detail: {str(e)}"
                            )
                            raise

    def _find_all_storage_object_paths(self, storage_path, obj_paths, visited_paths):
        """Find all object paths under a storage path (prefix), following ChRIS links.

        The obj_paths set argument collects them.
        """
        if not any(
            in_tree(storage_path, p) for p in visited_paths
        ):  # avoid infinite loops
            visited_paths.add(storage_path)
            job_id = self.job_id
            job_output_path = self.job_output_path

            try:
                l_ls = self.swift_manager.ls(storage_path)
            except Exception as e:
                logger.error(
                    f"Error while listing swift storage files in {storage_path} "
                    f"for job {job_id}, detail: {str(e)}"
                )
                raise

            # The listing by prefix also holds siblings that start alike: x2 for x.
            # A folder marker, an empty object whose name ends in /, is not a file.
            l_ls = [p for p in l_ls if in_tree(p, storage_path) and not p.endswith("/")]

            for obj_path in l_ls:
                if obj_path.endswith(".chrislink"):
                    try:
                        linked_path = (
                            self.swift_manager.download_obj(obj_path).decode().strip()
                        )
                    except Exception as e:
                        logger.error(
                            f"Error while downloading file {obj_path} from "
                            f"swift storage for job {job_id}, detail: {str(e)}"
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

                    self._find_all_storage_object_paths(
                        linked_path, obj_paths, visited_paths
                    )  # recursive call
                obj_paths.add(obj_path)
