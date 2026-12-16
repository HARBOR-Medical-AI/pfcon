import os

import pytest
import docker
from docker import DockerClient


@pytest.fixture(scope="session")
def docker_client() -> DockerClient:
    try:
        client = docker.from_env()
        client.ping()
    except Exception as e:
        pytest.skip(f"Docker not available: {e}")
    return client


def podman_socket() -> str:
    """Return the path of Podman's socket: CONTAINER_HOST's, else the rootless one."""
    rootless = f"unix:///run/user/{os.getuid()}/podman/podman.sock"
    return (os.environ.get("CONTAINER_HOST") or rootless).removeprefix("unix://")


@pytest.fixture(scope="session")
def podman_client() -> DockerClient:
    sock = podman_socket()
    if not os.path.exists(sock):
        pytest.skip(f"{sock} not found")
    return docker.DockerClient(base_url=f"unix://{sock}")
