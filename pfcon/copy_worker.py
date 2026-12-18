"""Standalone worker that fetches a job's input files, inside a container.

The copy is asynchronous, for the fslink, swift and s3 storage modes.

Usage:
    python -m pfcon.copy_worker /share/outgoing

Inside the container:
    /share/incoming  -> shared filesystem root (read-only, fslink copy only)
    /share/outgoing  -> storebase key directory (read-write)

The script reads the job parameters from /share/outgoing/job_params.json, and fetches
the input files into /share/outgoing/incoming/. It exits with 0 on success, and with 1
on any failure.
"""

import json
import os
import sys
import logging

from pfcon.storage.fslink_storage import FSLinkStorage
from pfcon.storage.managed_storage import ManagedStorage
from pfcon.storage.worker_storage import object_storage_from_env


logging.basicConfig(
    level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(message)s"
)
logger = logging.getLogger(__name__)

#: where an fslink copy job mounts the storeBase, read-only
STOREBASE = "/share/incoming"


def do_copy(key_dir):
    """Fetch input files into the storebase key directory."""
    params_file = os.path.join(key_dir, "job_params.json")

    with open(params_file) as f:
        params = json.load(f)

    job_id = params["jid"]
    storage_env = params["storage_env"]
    job_output_path = params["output_dir"].strip("/")

    incoming_dir = os.path.join(key_dir, "incoming")
    os.makedirs(incoming_dir, exist_ok=True)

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

    logger.info(f"File fetch completed for job {job_id}: {d_info}")


def main():
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <key_dir>", file=sys.stderr)
        sys.exit(1)

    key_dir = sys.argv[1]  # /share/outgoing
    try:
        do_copy(key_dir)
    except Exception:
        logger.exception(f"Copy worker failed for {key_dir}")
        sys.exit(1)


if __name__ == "__main__":
    main()
