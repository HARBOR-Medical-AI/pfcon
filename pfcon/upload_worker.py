"""Standalone worker that uploads a job's output to Swift or S3, in a container.

The upload is asynchronous.

Usage:
    python -m pfcon.upload_worker /share/outgoing

Inside the container:
    /share/outgoing  -> storebase key directory (read-write)

The script reads upload parameters from /share/outgoing/upload_params.json, and
uploads output files from /share/outgoing/outgoing/ to object storage. It exits with 0
on success, and with 1 on any failure.
"""

import json
import os
import sys
import logging

from pfcon.storage.worker_storage import object_storage_from_env


logging.basicConfig(
    level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(message)s"
)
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
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <key_dir>", file=sys.stderr)
        sys.exit(1)

    key_dir = sys.argv[1]  # /share/outgoing
    try:
        do_upload(key_dir)
    except Exception:
        logger.exception(f"Upload worker failed for {key_dir}")
        sys.exit(1)


if __name__ == "__main__":
    main()
