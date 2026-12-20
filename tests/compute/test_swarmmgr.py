"""Tests of SwarmManager, which no recipe or CI job runs: its errors and its logs."""

from unittest import mock

import docker
import pytest

from pfcon.compute.abstractmgr import ManagerException
from pfcon.compute.swarmmgr import SwarmManager


@pytest.fixture
def client():
    with mock.patch("pfcon.compute.swarmmgr.docker.from_env") as from_env:
        yield from_env.return_value


def test_an_error_without_a_response_is_a_500(client):
    client.services.get.side_effect = docker.errors.APIError("no daemon")

    with pytest.raises(ManagerException) as e:
        SwarmManager({}).get_job("jid-1")
    assert e.value.status_code == 500


def test_a_server_error_of_docker_is_a_503(client):
    response = mock.Mock(status_code=500)
    client.services.get.side_effect = docker.errors.APIError("down", response=response)

    with pytest.raises(ManagerException) as e:
        SwarmManager({}).get_job("jid-1")
    assert e.value.status_code == 503


def test_a_missing_service_is_a_404(client):
    response = mock.Mock(status_code=404)
    client.services.get.side_effect = docker.errors.NotFound("gone", response=response)

    with pytest.raises(ManagerException) as e:
        SwarmManager({}).get_job("jid-1")
    assert e.value.status_code == 404


def test_job_logs_are_text(client):
    service = mock.Mock()
    service.logs.return_value = iter([b"one\n", b"two \xff\n"])

    assert SwarmManager({}).get_job_logs(service, 100) == "one\ntwo �\n"
    service.logs.assert_called_once_with(stdout=True, stderr=True, tail="100")


def test_close_closes_its_client(client):
    SwarmManager({}).close()
    client.close.assert_called_once_with()
