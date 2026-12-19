"""Standalone worker that fetches a job's input files, inside a container.

The copy is asynchronous, for the fslink, swift and s3 storage modes.

Usage:
    python -m pfcon.copy_worker /share/outgoing

Inside the container:
    /share/incoming  -> shared filesystem root (read-only, fslink copy only)
    /share/outgoing  -> storebase key directory (read-write)

The script reads the job parameters from /share/outgoing/job_params.json, and fetches
the input files into /share/outgoing/incoming/. It first empties that folder if an
earlier copy failed or was cut short. It exits with 0 on success, with 1 on any
failure, and with 143 on a SIGTERM.
"""

import json
import os
import logging

from pfcon.storage.fslink_storage import FSLinkStorage
from pfcon.storage.managed_storage import ManagedStorage
from pfcon.storage.plain_fs import remove_tree
from pfcon.storage.worker_storage import object_storage_from_env
from pfcon.worker import run_worker


logger = logging.getLogger(__name__)

#: where an fslink copy job mounts the storeBase, read-only
STOREBASE = "/share/incoming"
#: an empty file of the key dir, there from a copy's start until it succeeds
UNFINISHED = "copy_unfinished"


def do_copy(key_dir):
    """Fetch input files into the storebase key directory."""
    params_file = os.path.join(key_dir, "job_params.json")

    with open(params_file) as f:
        params = json.load(f)

    job_id = params["jid"]
    storage_env = params["storage_env"]
    job_output_path = params["output_dir"].strip("/")

    incoming_dir = os.path.join(key_dir, "incoming")
    unfinished = os.path.join(key_dir, UNFINISHED)
    # A copy must not build on one that failed or was cut short. The expansion of links
    # would take a half-made copy of a linked folder for a whole one. A finished copy
    # stays, since a plugin may be reading it.
    if os.path.exists(unfinished) and os.path.isdir(incoming_dir):
        remove_tree(incoming_dir)
    os.makedirs(incoming_dir, exist_ok=True)
    with open(unfinished, "w"):
        pass

    logger.info(f"Starting file fetch ({storage_env}) for job {job_id}")

    storage: ManagedStorage
    if storage_env == "fslink":
        storage = FSLinkStorage({"STOREBASE_MOUNT": STOREBASE})
    else:
        storage = object_storage_from_env(storage_env)

    d_info = storage.store_data(
        job_id, incoming_dir, params["input_dirs"], job_output_path=job_output_path
    )

    if storage_env != "fslink":  # where the plugin writes what the upload job sends
        os.makedirs(os.path.join(key_dir, "outgoing"), exist_ok=True)

    os.remove(unfinished)
    logger.info(f"File fetch completed for job {job_id}: {d_info}")


def main():
    run_worker("Copy", do_copy)


if __name__ == "__main__":
    main()
