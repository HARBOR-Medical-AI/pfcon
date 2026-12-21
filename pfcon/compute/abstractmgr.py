import logging
import threading
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from typing import Any, ClassVar, Generic, TypeVar, NewType, TypedDict
from dataclasses import dataclass
from enum import Enum


logger = logging.getLogger(__name__)


#: how many connections each client of a manager keeps behind a socket: one for each
#: thread of a worker that answers a request. AnyIO runs 40 at most for FastAPI
MAX_CONNECTIONS = 40


class ManagerException(Exception):
    """An error of the compute environment, with the HTTP status that pfcon answers."""

    def __init__(self, msg: str, status_code: int = 500) -> None:
        self.status_code = status_code
        super().__init__(msg)

    @classmethod
    def from_status(cls, msg: str, status: int | None) -> "ManagerException":
        """Wrap a failed request to the backend: its 500 is a 503, no status a 500."""
        return cls(msg, 503 if status == 500 else (status or 500))


class JobStatus(Enum):
    """The status of a job. Once it is finished, no container of it writes any more.

    There are two exceptions, both on Kubernetes. Before 1.31, a failed job's pod may
    still be ending. On any version, a pod deleted by force may still run, as when its
    node is cut off and then removed.
    """

    notStarted = "notStarted"
    started = "started"
    finishedSuccessfully = "finishedSuccessfully"
    finishedWithError = "finishedWithError"
    undefined = "undefined"


JobName = NewType("JobName", str)
"""A string that names a submitted job, by which ``pfcon`` can retrieve it."""
Image = NewType("Image", str)
"""An OCI container image tag, e.g. ``docker.io/fnndsc/pl-simpledsapp:2.0.1``"""
TimeStamp = NewType("TimeStamp", str)
"""A time and date in ISO format."""

J = TypeVar("J")
"""
``J`` is an object representing a job. Its real type depends
on what is returned by the client library for the specific backend.

Jobs must at least be identifiable by name from the engine.
"""


@dataclass(frozen=True)
class JobInfo:
    name: JobName
    """A name which ``pfcon`` can be queried for to retrieve this job."""
    image: Image
    cmd: str
    timestamp: TimeStamp
    """Time of completion."""
    message: str
    status: JobStatus
    removing: bool = False
    """Whether the job was removed, and stays only until its containers have ended."""


class ResourcesDict(TypedDict):
    number_of_workers: int
    """
    Number of workers for multi-node parallelism.
    """
    cpu_limit: int
    """
    CPU resource in millicores.
    
    For example, 1000 represents "1000m" or 1.0 CPU cores.
    
    https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/#meaning-of-cpu
    """
    memory_limit: int
    """
    Memory requirement in mebibytes.
    
    For example, 1000 represents "1000Mi" = "1049M" = 1.049e+9 bytes
    """
    gpu_limit: int
    """
    GPU requirement in number of GPUs.
    """


class MountsDict(TypedDict):
    inputdir_source: str | None
    """
    Source input directory for the input mount.

    - ``None``: no input mount.
    - ``''`` (empty string): mount the whole volume root (Kubernetes PVC);
      not valid for host/volume-based Docker bind mounts.
    - non-empty string: absolute path (host/docker) or sub-path (k8s PVC).
    """
    inputdir_target: str
    """
    Absolute path to the target input directory (within the container).
    """
    outputdir_source: str
    """
    Absolute path to the source output directory or otherwise a volume name.
    """
    outputdir_target: str
    """
    Absolute path to the target output directory (within the container).
    """


class AbstractManager(ABC, Generic[J]):
    """An API to a service that schedules and runs *ChRIS* plugin instances.

    The service keeps what it knows of the plugin instances it scheduled before.

    The requests of a worker share one manager, in up to ``MAX_CONNECTIONS`` threads.
    So a manager holds nothing of a request: only its ``__init__`` sets its attributes.

    ``LABEL_KEYS`` maps the name of a semantic label, as pfcon's resources emit it, to
    the label key of this backend. Each subclass sets the key format of its engine:
    reverse-DNS for Docker, prefix/name for Kubernetes.
    """

    LABEL_KEYS: ClassVar[dict[str, str]] = {}

    def __init__(self, config_dict: Mapping[str, Any]) -> None:
        super().__init__()

        self.config = config_dict

    def translate_labels(self, labels: Mapping[str, str] | None) -> dict[str, str]:
        """Give semantic labels, e.g. ``{'job_type': 'plugin'}``, the backend's keys."""
        # an unknown key passes through unchanged
        if not labels:
            return {}
        return {self.LABEL_KEYS.get(k, k): v for k, v in labels.items()}

    @abstractmethod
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
    ) -> J:
        """Schedule a new job and return the job object.

        :param networks: names of the networks the job joins before it starts, so that
                         its first request can reach the services on them. Docker and
                         Podman use them. Kubernetes pods share the cluster's network.
                         Swarm, which is unsupported, ignores them.
        :param restartable: whether the job can start again from its beginning at any
                            time. Kubernetes then replaces a pod that was evicted,
                            deleted or killed, once it has ended. Docker, Podman and
                            Swarm ignore it.
        """
        ...

    @abstractmethod
    def get_job(self, name: JobName) -> J:
        """Get a previously scheduled job object."""
        ...

    @abstractmethod
    def get_job_logs(self, job: J, tail: int) -> str:
        """Return the end of a job's combined stdout and stderr, as text.

        :param job: the job whose logs to get
        :param tail: how many lines to read from the end of the logs.
        """
        ...

    @abstractmethod
    def get_job_info(self, job: J) -> JobInfo:
        """Get the job's info dictionary for a previously scheduled job object."""
        ...

    @abstractmethod
    def remove_job(self, job: J) -> None:
        """Remove a previously scheduled job. One that is gone already is no error.

        The job may stay until its containers have ended. Its info then says that it is
        ``removing``, and ``wait_until_removed`` waits for its end.
        """
        ...

    @abstractmethod
    def wait_until_removed(self, job: J) -> None:
        """Return once a removed job is gone, so that a new one can take its place.

        :raises ManagerException: with a 409 when its containers still run after some
                                  seconds, or when a new job has taken its name.
        """
        ...

    def service_networks(self) -> list[str] | None:
        """Return the networks that a job joins to reach Swift or S3, if any."""
        return None

    @abstractmethod
    def close(self) -> None:
        """Close the connections to the service."""
        ...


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

        When it cannot be made, the request that tried and those that waited meanwhile
        get a 503. The next request tries again.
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
                    self._error = f"The compute environment is not available: {e}"
                    logger.exception("Could not make the compute manager")
                    raise ManagerException(self._error, status_code=503) from e
            return self._manager

    def close(self) -> None:
        """Close the manager, if it was made: the next request makes another one."""
        with self._lock:
            if self._manager is not None:
                self._manager.close()
                self._manager = None
