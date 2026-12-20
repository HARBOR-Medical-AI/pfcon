import logging
import shlex
from collections.abc import Mapping, Sequence
from typing import Any, override

from docker import DockerClient
from docker.transport import UnixHTTPAdapter
from docker.types import DeviceRequest
from docker.models.containers import Container
import docker

from ._helpers import get_pfcon_networks
from .abstractmgr import (
    MAX_CONNECTIONS,
    AbstractManager,
    Image,
    JobName,
    ResourcesDict,
    MountsDict,
    JobInfo,
    TimeStamp,
    ManagerException,
    JobStatus,
)


logger = logging.getLogger(__name__)


class EngineAdapter(UnixHTTPAdapter):
    """Keep one pool of connections to the engine's socket, whatever the URL.

    docker-py's own adapter keeps a pool for each URL, and 25 pools at most. The
    requests for two jobs would then never use the same connection.
    """

    @override
    def get_connection(self, url: Any, proxies: Any = None) -> Any:
        return super().get_connection(self.socket_path, proxies)


def shared_client(environment: Mapping[str, str] | None = None) -> DockerClient:
    """Return a client of the engine for the threads of a worker to share.

    It keeps a connection for each thread. The engine is the one that the environment
    names, or the given variables.
    """
    client = docker.from_env(max_pool_size=MAX_CONNECTIONS, environment=environment)
    adapter = client.api.get_adapter(client.api.base_url)
    # docker-py keeps a pool of 10 for an engine behind TCP, whatever it is told
    if isinstance(adapter, UnixHTTPAdapter):
        socket_url = f"http+unix://{adapter.socket_path}"
        one_pool = EngineAdapter(
            socket_url, adapter.timeout, max_pool_size=MAX_CONNECTIONS
        )
        client.api.mount("http+docker://", one_pool)
        adapter.close()
    return client


class DockerManager(AbstractManager[Container]):
    """Interface between pfcon and Docker Engine or Podman API."""

    LABEL_KEYS = {"job_type": "org.chrisproject.job_type"}

    def __init__(
        self, config_dict: Mapping[str, Any], docker_client: DockerClient | None = None
    ) -> None:
        super().__init__(config_dict)

        # these should be part of the AbstractManager.schedule_job signature,
        # but I'm putting it here to keep the PR diff small
        self.job_labels: dict[str, str] = config_dict.get("JOB_LABELS") or {}
        self.ignore_limits = bool(config_dict.get("IGNORE_LIMITS"))

        self.__docker = shared_client() if docker_client is None else docker_client

    @override
    def schedule_job(
        self,
        image: Image,
        command: list[str],
        name: JobName,
        resources_dict: ResourcesDict,
        env: list[str],
        uid: int | None,
        gid: int | None,
        mounts_dict: MountsDict,
        extra_labels: Mapping[str, str] | None = None,
        networks: Sequence[str] | None = None,
        restartable: bool = False,
    ) -> Container:

        if resources_dict["number_of_workers"] != 1:
            raise ManagerException(
                "Compute environment only supports number_of_workers=1, "
                "got number_of_workers=" + str(resources_dict["number_of_workers"]),
                status_code=400,
            )

        vol = {
            mounts_dict["outputdir_source"]: {
                "bind": mounts_dict["outputdir_target"],
                "mode": "rw",
            },
        }
        if mounts_dict["inputdir_source"]:  # None or '' => no input mount
            vol[mounts_dict["inputdir_source"]] = {
                "bind": mounts_dict["inputdir_target"],
                "mode": "ro",
            }
        volumes = {"volumes": vol}

        limits: dict[str, Any] = {}
        if not self.ignore_limits:
            limits["nano_cpus"] = int(resources_dict["cpu_limit"] * 1e6)
            limits["mem_reservation"] = resources_dict["memory_limit"] * 1024 * 1024

        if resources_dict["gpu_limit"] > 0:
            limits["device_requests"] = [
                DeviceRequest(count=resources_dict["gpu_limit"], capabilities=[["gpu"]])
            ]

        user_spec: dict[str, Any] = {}
        if uid is not None:
            user_spec["user"] = uid
        if gid is not None:
            user_spec["group_add"] = [gid]

        shm_size: dict[str, str] = {}
        if (s := self.config.get("SHM_SIZE")) is not None:
            shm_size["shm_size"] = s.as_mb()

        labels = {**self.job_labels, **self.translate_labels(extra_labels)}

        # The job starts only once it is on all its networks: started first, it could
        # make its first request before it joined them, and fail.
        first_network = networks[0] if networks else None
        job = self._create_container(
            image=image,
            command=command,
            name=name,
            environment=env,
            restart_policy={"Name": "no", "MaximumRetryCount": 0},
            detach=True,
            labels=labels,
            network=first_network,
            **limits,
            **user_spec,
            **shm_size,
            **volumes,
        )
        try:
            for network in (networks or [])[1:]:
                self.__docker.networks.get(network).connect(job)
            job.start()
        except docker.errors.APIError as e:
            self._remove_unstarted(job)
            raise ManagerException(
                f"Could not start job {name}: {e}", status_code=500
            ) from e
        except Exception:
            self._remove_unstarted(job)
            raise
        return job

    @staticmethod
    def _remove_unstarted(job: Container) -> None:
        """Remove a job that could not start, so that it cannot block its rescheduling.

        A failure here is logged, so that it does not hide the cause.
        """
        try:
            job.remove(force=True)
        except docker.errors.APIError as e:
            logger.warning(
                "Could not remove job %s, which did not start: %s", job.name, e
            )

    def _create_container(self, image: Image, **kwargs: Any) -> Container:
        """Create a container, and pull its image if missing, as `run` does."""
        try:
            return self.__docker.containers.create(image, **kwargs)
        except docker.errors.ImageNotFound:
            self.__docker.images.pull(image)
            return self.__docker.containers.create(image, **kwargs)

    @override
    def get_job(self, name: JobName) -> Container:
        try:
            return self.__docker.containers.get(name)
        except docker.errors.NotFound as e:
            raise ManagerException(str(e), status_code=404)

    @override
    def get_job_logs(self, job: Container, tail: int) -> str:
        logs: bytes = job.logs(stdout=True, stderr=True, tail=tail)
        return logs.decode(encoding="utf-8", errors="replace")

    @override
    def get_job_info(self, job: Container) -> JobInfo:
        return JobInfo(
            name=JobName(job.name or ""),
            image=Image(job.attrs["Config"]["Image"]),
            cmd=shlex.join(job.attrs["Config"]["Cmd"]),
            timestamp=_get_timestamp_from(job),
            message=job.attrs["State"]["Status"],
            status=_get_status_from(job),
        )

    @override
    def remove_job(self, job: Container) -> None:
        """Remove a container, unless it is gone already."""
        try:
            job.remove(force=True)
        except docker.errors.NotFound:
            pass

    @override
    def wait_until_removed(self, job: Container) -> None:
        """Return at once: a forced removal ends the container before it returns."""

    @override
    def service_networks(self) -> list[str]:
        """Return the networks of pfcon's own container, which reach Swift or S3."""
        return get_pfcon_networks(self.__docker, self.config["PFCON_SELECTOR"])

    @override
    def close(self) -> None:
        self.__docker.close()


def _get_timestamp_from(c: Container) -> TimeStamp:
    state = c.attrs["State"]
    if state["FinishedAt"] != "0001-01-01T00:00:00Z":
        return TimeStamp(state["FinishedAt"])
    return TimeStamp(state["StartedAt"])


def _get_status_from(c: Container) -> JobStatus:
    # see https://docs.docker.com/engine/api/v1.42/#tag/Container/operation/ContainerInspect
    state = c.attrs["State"]
    if state["Running"] or state["Paused"]:
        return JobStatus.started
    if state["Status"] == "created":
        return JobStatus.notStarted
    if state["OOMKilled"] or state["Dead"]:
        return JobStatus.finishedWithError
    if state["Status"] == "exited":
        if state["ExitCode"] == 0:
            return JobStatus.finishedSuccessfully
        return JobStatus.finishedWithError
    return JobStatus.undefined
