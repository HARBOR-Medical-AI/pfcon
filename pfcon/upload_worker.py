"""Standalone worker that uploads a job's output to Swift or S3, in a container.

The upload is asynchronous.

Usage:
    python -m pfcon.upload_worker /share/outgoing

Inside the container:
    /share/outgoing  -> storebase key directory (read-write)

The script reads upload parameters from /share/outgoing/upload_params.json, and
uploads output files from /share/outgoing/outgoing/ to object storage. It exits with 0
on success, with 1 on any failure, and with 143 on a SIGTERM.
"""

import json
import os
import logging

from pfcon.storage.worker_storage import object_storage_from_env
from pfcon.worker import run_worker


logger = logging.getLogger(__name__)


def do_upload(key_dir):
    """Upload the output files of the storebase key directory to object storage."""
    params_file = os.path.join(key_dir, "upload_params.json")

    with open(params_file) as f:
        params = json.load(f)

    job_id = params["jid"]
    job_output_path = params["job_output_path"]
    storage_env = params.get("storage_env", "swift")

    outgoing_dir = os.path.join(key_dir, "outgoing")

    logger.info(f"Starting {storage_env} upload for job {job_id} to {job_output_path}")

    storage = object_storage_from_env(storage_env)
    storage.upload_data(job_id, outgoing_dir, job_output_path=job_output_path)

    logger.info(f"{storage_env} upload completed for job {job_id}")


def main():
    run_worker("Upload", do_upload)


if __name__ == "__main__":
    main()
