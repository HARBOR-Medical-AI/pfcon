import logging

import docker
from docker import DockerClient


logger = logging.getLogger(__name__)


def get_storebase_from_docker(
    storebase_mount: str,
    pfcon_selector: str,
    volume_id: str | None,
) -> str:
    """Ask Docker or Podman for the local storeBase volume: named, or else pfcon's."""
    d = docker.from_env()

    if volume_id is not None:
        return get_local_volume_by_id(d, volume_id)

    return get_volume_from_pfcon(d, storebase_mount, pfcon_selector)


def get_local_volume_by_id(d: DockerClient, volume_id: str) -> str:
    a = d.volumes.get(volume_id).attrs
    if a["Driver"] != "local":
        raise ValueError(f'Volume "{a["Name"]}" uses unsupported driver: {a["Driver"]}')
    mountpoint: str = a["Mountpoint"]
    return mountpoint


def get_volume_from_pfcon(
    d: DockerClient, storebase_mount: str, pfcon_selector: str
) -> str:
    containers = d.containers.list(filters={"label": pfcon_selector})
    if not containers:
        raise ValueError(f"No container found with label {pfcon_selector}")

    container = containers[0]
    mounts = container.attrs["Mounts"]
    mountpoints = (v["Source"] for v in mounts if v["Destination"] == storebase_mount)
    mountpoint: str | None = next(mountpoints, None)
    if mountpoint is None:
        raise ValueError(
            f"Container {container.id} does not have a mount to {storebase_mount}"
        )
    return mountpoint


def get_pfcon_networks(pfcon_selector: str) -> list[str]:
    """Get the names of the networks of the running pfcon container.

    Copy and upload containers join them to reach services only accessible within
    pfcon's Docker network (e.g. swift_service for Swift storage).
    """
    d = docker.from_env()
    pfcon_containers = d.containers.list(filters={"label": pfcon_selector})
    if not pfcon_containers:
        logger.warning(
            "get_pfcon_networks: no pfcon container found with selector %s",
            pfcon_selector,
        )
        return []
    return list(pfcon_containers[0].attrs["NetworkSettings"]["Networks"])


def get_image_from_pfcon(pfcon_selector: str) -> str:
    """Return the image of the running pfcon container, found by its label selector."""
    d = docker.from_env()
    containers = d.containers.list(filters={"label": pfcon_selector})
    if not containers:
        raise ValueError(f"No container found with label {pfcon_selector}")

    container = containers[0]
    image: str = container.attrs["Config"]["Image"]
    return image
