import pytest
import docker
from docker import DockerClient

from . import engines


@pytest.fixture(scope="session")
def docker_client() -> DockerClient:
    try:
        client = docker.from_env()
        client.ping()
    except Exception as e:
        pytest.skip(f"Docker not available: {e}")
    return client


@pytest.fixture(scope="session")
def podman_client() -> DockerClient:
    return engines.podman_client()
