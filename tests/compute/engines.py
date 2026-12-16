"""The container engines that the tests of tests/compute reach: Docker and Podman."""

import os

import docker
import pytest
from docker import DockerClient


def podman_socket() -> str:
    """Return the path of Podman's socket: CONTAINER_HOST's, else the rootless one."""
    rootless = f"unix:///run/user/{os.getuid()}/podman/podman.sock"
    return (os.environ.get("CONTAINER_HOST") or rootless).removeprefix("unix://")


def podman_client() -> DockerClient:
    """Return a client of Podman's socket, or skip the test when there is none.

    A socket that CONTAINER_HOST names must be there. `just test-unit` sets it under
    Podman, whose tests must then run rather than skip.
    """
    sock = podman_socket()
    if os.path.exists(sock):
        return docker.DockerClient(base_url=f"unix://{sock}")
    if os.environ.get("CONTAINER_HOST"):
        pytest.fail(f"CONTAINER_HOST names {sock}, which does not exist")
    pytest.skip(f"{sock} not found")
