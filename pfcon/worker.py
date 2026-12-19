"""What the copy, upload and delete workers share: their log, and how they end.

A worker is the one program of its container. The op-job images run this module, so it
imports only the standard library.
"""

import logging
import os
import signal
import sys
import threading
from collections.abc import Callable

logger = logging.getLogger(__name__)

#: the exit code of a worker that a SIGTERM ended. Kubernetes then starts the job again,
#: while a code of 1 ends it (RESTART_POLICY in kubernetesmgr.py)
TERMINATED = 128 + signal.SIGTERM


def run_worker(name: str, work: Callable[[str], None]) -> None:
    """Do a worker's work in the key dir that its command line names.

    It exits with 1 when the work fails, and with TERMINATED on a SIGTERM.
    """
    _end_on_sigterm()
    logging.basicConfig(
        level=logging.INFO, format="[%(asctime)s] [%(levelname)s] %(message)s"
    )
    if len(sys.argv) != 2:
        print(f"Usage: {sys.argv[0]} <key_dir>", file=sys.stderr)
        sys.exit(1)

    key_dir = sys.argv[1]  # /share/outgoing
    try:
        work(key_dir)
    except Exception:
        logger.exception(f"{name} worker failed for {key_dir}")
        sys.exit(1)


def _end_on_sigterm() -> None:
    """Have a SIGTERM end this process at once, whatever its threads do."""
    # Linux drops a SIGTERM to process 1 of a container, unless it handles or blocks it.
    # A Python handler can come too late: it runs in the main thread alone, which may be
    # waiting for the transfers. So this blocks the signal, and a thread waits for it
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})
    threading.Thread(target=_wait_for_sigterm, daemon=True).start()


def _wait_for_sigterm() -> None:
    """End the process on a SIGTERM, without waiting for its other threads."""
    signal.sigwait({signal.SIGTERM})
    try:
        # no logging here: another thread may hold its lock
        os.write(2, b"Ended by a SIGTERM\n")
    finally:  # also when nothing reads the log any more
        os._exit(TERMINATED)
