"""Which compute manager pfcon runs, as its settings name it."""

from collections.abc import Mapping
from typing import Any

from .abstractmgr import AbstractManager
from .dockermgr import DockerManager
from .kubernetesmgr import KubernetesManager
from .swarmmgr import SwarmManager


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
