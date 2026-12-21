"""Tests of DockerManager: how a job is created, joins its networks and starts.

Its lookup, status, logs and removal are tested too. So is the client that the threads
of a worker share. Most tests use a fake Docker client and need no daemon. The last ones
run on the engine of `just test-unit`, Docker or Podman, and skip without one.

A Swift or S3 copy or upload job must be on pfcon's networks before it starts. Started
first, its first request could go out before it joined them, and fail.
"""

import itertools
import logging
import uuid
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

import docker
import pytest
from docker.transport import UnixHTTPAdapter, unixconn

from pfcon.compute.abstractmgr import MAX_CONNECTIONS, ManagerException
from pfcon.compute import dockermgr
from pfcon.compute.dockermgr import DockerManager, EngineAdapter, shared_client

IMAGE = "localhost/fnndsc/pfconopjob-s3:dev"
COMMAND = ["python", "-m", "pfcon.copy_worker", "/share/outgoing"]
RESOURCES = {
    "number_of_workers": 1,
    "cpu_limit": 1000,
    "memory_limit": 200,
    "gpu_limit": 0,
}
MOUNTS = {
    "inputdir_source": None,
    "inputdir_target": "/share/incoming",
    "outputdir_source": "/storebase/key-jid-1",
    "outputdir_target": "/share/outgoing",
}
CONFIG = {"JOB_LABELS": {"org.chrisproject.pfcon_dev": "job"}, "IGNORE_LIMITS": False}


def schedule(client, **options):
    mgr = DockerManager(CONFIG, docker_client=client)
    return mgr.schedule_job(
        IMAGE,
        COMMAND,
        "jid-1-copy",
        RESOURCES,
        ["S3_BUCKET_NAME=users"],
        1001,
        1002,
        MOUNTS,
        extra_labels={"job_type": "copy"},
        **options,
    )


def test_job_is_created_with_its_settings_then_started():
    client = mock.MagicMock()

    job = schedule(client)

    assert job is client.containers.create.return_value
    client.containers.create.assert_called_once_with(
        IMAGE,
        command=COMMAND,
        name="jid-1-copy",
        environment=["S3_BUCKET_NAME=users"],
        restart_policy={"Name": "no", "MaximumRetryCount": 0},
        detach=True,
        labels={
            "org.chrisproject.pfcon_dev": "job",
            "org.chrisproject.job_type": "copy",
        },
        network=None,
        nano_cpus=1000000000,
        mem_reservation=200 * 1024 * 1024,
        user=1001,
        group_add=[1002],
        volumes={"/storebase/key-jid-1": {"bind": "/share/outgoing", "mode": "rw"}},
    )
    client.networks.get.assert_not_called()
    job.start.assert_called_once_with()


def test_a_job_that_could_start_again_is_not_started_again():
    """Only Kubernetes does this."""
    client = mock.MagicMock()
    schedule(client, restartable=True)
    policy = client.containers.create.call_args.kwargs["restart_policy"]
    assert policy["Name"] == "no"


@pytest.mark.parametrize(
    ("name", "fields", "expected"),
    [
        ("running", {"Running": True}, "started"),
        ("paused", {"Paused": True}, "started"),
        ("created", {}, "notStarted"),
        ("exited", {"ExitCode": 0}, "finishedSuccessfully"),
        ("exited", {"ExitCode": 1}, "finishedWithError"),
        ("exited", {"ExitCode": 0, "OOMKilled": True}, "finishedWithError"),
        ("dead", {"Dead": True}, "finishedWithError"),
        ("removing", {}, "undefined"),
    ],
)
def test_the_status_of_a_container(name, fields, expected):
    state = dict.fromkeys(("Running", "Paused", "OOMKilled", "Dead"), False)
    state |= {"Status": name, "ExitCode": 0, "StartedAt": "", "FinishedAt": ""}
    config = {"Image": "img", "Cmd": ["x"]}
    job = mock.Mock(attrs={"Config": config, "State": state | fields})

    info = DockerManager(CONFIG, docker_client=mock.Mock()).get_job_info(job)

    assert info.status.value == expected


def test_only_a_container_that_is_not_found_is_missing():
    client = mock.Mock()
    mgr = DockerManager(CONFIG, docker_client=client)
    client.containers.get.side_effect = docker.errors.NotFound("gone")
    with pytest.raises(ManagerException) as raised:
        mgr.get_job("jid-1")
    assert raised.value.status_code == 404

    client.containers.get.side_effect = docker.errors.APIError("busy")
    with pytest.raises(docker.errors.APIError):
        mgr.get_job("jid-1")


def test_a_container_is_removed_even_while_it_runs_or_when_it_is_gone():
    mgr = DockerManager(CONFIG, docker_client=mock.Mock())
    job = mock.Mock()
    mgr.remove_job(job)
    job.remove.assert_called_once_with(force=True)
    job.remove.side_effect = docker.errors.NotFound("gone")
    mgr.remove_job(job)
    job.remove.side_effect = docker.errors.APIError("busy")
    with pytest.raises(docker.errors.APIError):
        mgr.remove_job(job)


def test_a_removed_container_is_not_waited_for():
    """A forced removal returns once the container has ended."""
    client = mock.MagicMock()
    job = client.containers.get("jid-1")
    client.reset_mock()
    DockerManager(CONFIG, docker_client=client).wait_until_removed(job)
    assert client.mock_calls == []


def test_job_logs_are_text_even_when_not_utf8():
    mgr = DockerManager(CONFIG, docker_client=mock.MagicMock())
    job = mock.MagicMock()
    job.logs.return_value = b"done \xff\n"

    assert mgr.get_job_logs(job, 100) == "done \ufffd\n"
    job.logs.assert_called_once_with(stdout=True, stderr=True, tail=100)


def test_job_joins_its_networks_before_it_starts():
    client = mock.MagicMock()

    job = schedule(client, networks=["pfcon_remote", "pfcon_local"])

    # created on the first network, joins the others, and only then starts
    assert client.containers.create.call_args.kwargs["network"] == "pfcon_remote"
    client.networks.get.assert_called_once_with("pfcon_local")
    client.networks.get.return_value.connect.assert_called_once_with(job)
    assert [name for name, _, _ in client.mock_calls] == [
        "containers.create",
        "networks.get",
        "networks.get().connect",
        "containers.create().start",
    ]


def test_no_network_found_creates_the_job_on_the_default_network():
    """`get_pfcon_networks` gives [] when no container matches PFCON_SELECTOR."""
    client = mock.MagicMock()

    job = schedule(client, networks=[])

    assert client.containers.create.call_args.kwargs["network"] is None
    client.networks.get.assert_not_called()
    job.start.assert_called_once_with()


def test_missing_image_is_pulled():
    client = mock.MagicMock()
    container = mock.MagicMock()
    client.containers.create.side_effect = [
        docker.errors.ImageNotFound("missing"),
        container,
    ]

    job = schedule(client)

    client.images.pull.assert_called_once_with(IMAGE)
    assert client.containers.create.call_count == 2
    assert job is container
    container.start.assert_called_once_with()


@pytest.mark.parametrize("failing", ["connect", "start"])
def test_job_that_cannot_join_a_network_or_start_is_removed(failing):
    """Remove a job that never started, so that it cannot block its rescheduling.

    The engine's error becomes a ManagerException, which pfcon logs and answers with.
    """
    client = mock.MagicMock()
    container = client.containers.create.return_value
    error = docker.errors.APIError("refused")
    if failing == "connect":
        client.networks.get.return_value.connect.side_effect = error
    else:
        container.start.side_effect = error

    with pytest.raises(ManagerException, match="refused") as raised:
        schedule(client, networks=["pfcon_remote", "pfcon_local"])

    assert raised.value.status_code == 500
    assert raised.value.__cause__ is error
    container.remove.assert_called_once_with(force=True)
    if failing == "connect":
        container.start.assert_not_called()


def test_failed_cleanup_does_not_hide_why_the_job_did_not_start(caplog):
    client = mock.MagicMock()
    container = client.containers.create.return_value
    container.start.side_effect = docker.errors.APIError("refused")
    container.remove.side_effect = docker.errors.APIError("gone away")

    with pytest.raises(ManagerException, match="refused"):
        schedule(client)

    assert "gone away" in caplog.text


def test_a_manager_finds_pfcon_networks_with_its_own_client():
    client = mock.MagicMock()
    networks = {"NetworkSettings": {"Networks": {"remote": {}, "local": {}}}}
    client.containers.list.return_value = [mock.Mock(attrs=networks)]
    config = {**CONFIG, "PFCON_SELECTOR": "org.chrisproject.role=pfcon"}

    assert DockerManager(config, docker_client=client).service_networks() == [
        "remote",
        "local",
    ]
    client.containers.list.assert_called_once_with(
        filters={"label": "org.chrisproject.role=pfcon"}
    )


def test_no_pfcon_container_gives_no_network(caplog):
    client = mock.MagicMock()
    client.containers.list.return_value = []
    config = {**CONFIG, "PFCON_SELECTOR": "org.chrisproject.role=pfcon"}

    assert DockerManager(config, docker_client=client).service_networks() == []
    assert "no pfcon container found" in caplog.text


def test_close_closes_its_client():
    client = mock.MagicMock()
    DockerManager(CONFIG, docker_client=client).close()
    client.close.assert_called_once_with()


def test_the_engine_adapter_keeps_one_pool_for_every_url():
    """docker-py's own keeps one for each URL: two jobs would share no connection."""
    adapter = EngineAdapter("http+unix:///var/run/docker.sock", max_pool_size=40)

    first = adapter.get_connection("http+docker://localhost/v1.45/containers/a/json")
    second = adapter.get_connection("http+docker://localhost/v1.45/containers/b/logs")

    assert first is second
    assert first.pool.maxsize == 40


def test_a_shared_client_keeps_one_pool_for_the_socket(monkeypatch):
    """docker-py's own adapter goes, with the connection of the version request."""
    monkeypatch.setenv("DOCKER_HOST", "unix:///nowhere/docker.sock")
    from_env = docker.from_env

    def without_a_request(**kwargs):
        return from_env(version="1.45", **kwargs)  # asks the engine nothing

    monkeypatch.setattr(docker, "from_env", without_a_request)
    closed = []
    monkeypatch.setattr(UnixHTTPAdapter, "close", lambda self: closed.append(self))

    client = shared_client()

    adapter = client.api.get_adapter("http+docker://localhost/v1.45/containers/json")
    assert isinstance(adapter, EngineAdapter)
    assert adapter.max_pool_size == MAX_CONNECTIONS
    assert [type(old) for old in closed] == [UnixHTTPAdapter]


def test_a_manager_without_a_client_makes_the_shared_one(monkeypatch):
    made = mock.Mock()
    monkeypatch.setattr(dockermgr, "shared_client", made)

    DockerManager(CONFIG).close()

    made.assert_called_once_with()
    made.return_value.close.assert_called_once_with()


@pytest.fixture(params=["docker_client", "podman_client"])
def engine(request, monkeypatch):
    """Return a client of the test's engine, Docker or Podman, which pfcon will use."""
    client = request.getfixturevalue(request.param)
    adapter = client.api.get_adapter(client.api.base_url)
    if not isinstance(adapter, UnixHTTPAdapter):
        pytest.skip("the engine is not behind a socket")
    # DockerManager's client reads it: so it reaches this engine
    monkeypatch.setenv("DOCKER_HOST", f"unix://{adapter.socket_path}")
    return client


@pytest.fixture
def make_jobs(engine):
    """Return what makes jobs that never ran on the engine. They go after the test."""
    jobs, suffix = [], uuid.uuid4().hex[:8]

    def make(count):
        try:
            engine.images.get("alpine")
        except docker.errors.ImageNotFound:
            engine.images.pull("alpine")
        for _ in range(count):
            name = f"pfcon-test-pool-{suffix}-{len(jobs)}"
            labels = {"org.chrisproject.pfcon_dev": "job"}
            jobs.append(
                engine.containers.create("alpine", ["true"], name=name, labels=labels)
            )
        return jobs

    yield make
    for job in jobs:
        job.remove(force=True)


def lookup(mgr, name):
    """Ask what a status request asks: the job, its info and its log."""
    job = mgr.get_job(name)
    mgr.get_job_info(job)
    mgr.get_job_logs(job, 10)


def test_threads_share_one_pool_of_connections(make_jobs, monkeypatch, caplog):
    """40 threads look up 30 jobs over one manager, as the threads of a worker do.

    They open 40 connections at most, and never one more than the pool holds.
    """
    jobs = make_jobs(30)
    mgr = DockerManager(CONFIG)
    connections = itertools.count()
    connect = unixconn.UnixHTTPConnection.connect

    def counted(self):
        next(connections)
        connect(self)

    caplog.set_level(logging.WARNING, logger="urllib3.connectionpool")
    try:
        with monkeypatch.context() as patched:
            patched.setattr(unixconn.UnixHTTPConnection, "connect", counted)
            with ThreadPoolExecutor(MAX_CONNECTIONS) as pool:
                list(pool.map(lambda i: lookup(mgr, jobs[i % 30].name), range(400)))
    finally:
        mgr.close()

    assert 0 < next(connections) <= MAX_CONNECTIONS
    assert "pool is full" not in caplog.text


def test_a_status_lookup_sends_three_requests(make_jobs, monkeypatch):
    """The client asked the engine its version when it was made, and does not again."""
    (job,) = make_jobs(1)
    mgr = DockerManager(CONFIG)
    sent = []
    request = unixconn.UnixHTTPConnection.request

    def counted(self, method, url, *args, **kwargs):
        sent.append(f"{method} {url.partition('?')[0]}")
        return request(self, method, url, *args, **kwargs)

    monkeypatch.setattr(unixconn.UnixHTTPConnection, "request", counted)
    try:
        for _ in range(2):
            sent.clear()
            lookup(mgr, job.name)
            assert len(sent) == 3, sent
    finally:
        mgr.close()


def test_job_resolves_a_service_of_its_second_network_from_its_start(docker_client):
    """Resolve a service of the job's second network, on the real engine.

    The job's first command resolves a service that only its second network knows: the
    job joined both networks before it started.
    """
    suffix = uuid.uuid4().hex[:8]
    labels = {"org.chrisproject.pfcon_dev": "job"}
    volume = f"pfcon-test-{suffix}"
    first = docker_client.networks.create(f"pfcon-test-first-{suffix}")
    second = docker_client.networks.create(f"pfcon-test-second-{suffix}")
    service = job = None
    try:
        service = docker_client.containers.run(
            "alpine",
            ["sleep", "120"],
            name=f"pfcon-test-service-{suffix}",
            labels=labels,
            network=second.name,
            detach=True,
        )
        mgr = DockerManager(
            {"JOB_LABELS": labels, "IGNORE_LIMITS": True}, docker_client=docker_client
        )
        mounts = {**MOUNTS, "outputdir_source": volume}
        job = mgr.schedule_job(
            "alpine",
            ["getent", "hosts", service.name],
            f"pfcon-test-job-{suffix}",
            RESOURCES,
            [],
            None,
            None,
            mounts,
            networks=[first.name, second.name],
        )

        status = job.wait(timeout=60)["StatusCode"]

        assert status == 0, job.logs().decode()
        job.reload()
        assert sorted(job.attrs["NetworkSettings"]["Networks"]) == sorted(
            [first.name, second.name]
        )
    finally:
        for container in (job, service):
            if container is not None:
                container.remove(force=True)
        first.remove()
        second.remove()
        try:
            docker_client.volumes.get(volume).remove()
        except docker.errors.NotFound:
            pass
