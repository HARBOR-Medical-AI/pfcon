"""Standalone worker that deletes a job's data from the storebase, in a container.

The deletion is asynchronous.

Usage:
    python -m pfcon.delete_worker /share/outgoing

Inside the container:
    /share/outgoing  -> storebase key directory (read-write)

The script reads its parameters from /share/outgoing/delete_params.json. It removes
the incoming/ and outgoing/ subdirectories and any leftover param files. It exits with
0 on success, also when nothing was left, and with 1 on any failure.
"""

import json
import os
import sys
import logging

from pfcon.storage.plain_fs import remove_tree


logging.basicConfig(
    level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(message)s"
)
logger = logging.getLogger(__name__)


def do_delete(key_dir):
    """Delete job data from the storebase key directory."""
    # Kubernetes starts a killed worker again, even one that had just emptied the folder
    if not os.listdir(key_dir):
        logger.info(f"Nothing is left in {key_dir}: an earlier try deleted it")
        return

    params_file = os.path.join(key_dir, "delete_params.json")

    with open(params_file) as f:
        params = json.load(f)

    job_id = params["jid"]

    logger.info(f"Starting data deletion for job {job_id}")

    for subdir in ("incoming", "outgoing"):
        path = os.path.join(key_dir, subdir)
        if os.path.isdir(path):
            remove_tree(path)
            logger.info(f"Removed {subdir}/ for job {job_id}")

    # Remove leftover param files, and the mark of a copy that did not succeed
    for fname in (
        "job_params.json",
        "job_params.json.consumed",
        "copy_unfinished",
        "upload_params.json",
        "delete_params.json",
    ):
        fpath = os.path.join(key_dir, fname)
        if os.path.isfile(fpath):
            os.remove(fpath)

    logger.info(f"Data deletion completed for job {job_id}")


def main():
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <key_dir>", file=sys.stderr)
        sys.exit(1)

    key_dir = sys.argv[1]  # /share/outgoing
    try:
        do_delete(key_dir)
    except Exception:
        logger.exception(f"Delete worker failed for {key_dir}")
        sys.exit(1)


if __name__ == "__main__":
    main()
