"""Which compute manager pfcon runs, and the one that the requests of a worker share."""

import logging
import threading
from collections.abc import Callable, Mapping
from typing import Any

from .abstractmgr import AbstractManager, ManagerException
from .dockermgr import DockerManager
from .kubernetesmgr import KubernetesManager
from .swarmmgr import SwarmManager


logger = logging.getLogger(__name__)


def get_compute_mgr(
    container_env: str, config: Mapping[str, Any]
) -> AbstractManager[Any]:
    """Return a new manager of the compute environment that the settings name."""
    if container_env in ("docker", "podman"):
        return DockerManager(config)
    elif container_env == "swarm":
        return SwarmManager(config)
    elif container_env in ("kubernetes", "openshift"):
        return KubernetesManager(config)
    # Config refuses any other CONTAINER_ENV at startup
    raise ValueError(f"Unsupported CONTAINER_ENV {container_env!r}")


class SharedManager:
    """The one compute manager of a worker, which all its requests share.

    The first request that needs it makes it, so in the worker's own process. With
    ``--preload``, gunicorn imports the application before it makes the workers.
    """

    def __init__(self, make: Callable[[], AbstractManager[Any]]) -> None:
        self._make = make
        self._lock = threading.Lock()
        self._manager: AbstractManager[Any] | None = None
        self._failures = 0
        self._error = ""

    def get(self) -> AbstractManager[Any]:
        """Return the manager, made at its first use.

        A request that finds none gets a 503: the one that failed to make it, and those
        that waited meanwhile. The next request tries again.
        """
        failures = self._failures
        # one manager, even when the worker's first requests come at once
        with self._lock:
            if self._manager is None:
                if self._failures != failures:
                    # an engine that does not answer would hold each waiter in turn
                    raise ManagerException(self._error, status_code=503)
                try:
                    self._manager = self._make()
                except Exception as e:
                    self._failures += 1
                    self._error = f"The compute environment could not be reached: {e}"
                    logger.exception("Could not make the compute manager")
                    raise ManagerException(self._error, status_code=503) from e
            return self._manager

    def close(self) -> None:
        """Close the connections of the manager, if it was made."""
        with self._lock:
            if self._manager is not None:
                self._manager.close()
                self._manager = None
