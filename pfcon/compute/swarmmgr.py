"""Swarm cluster manager module.

It schedules jobs, which are short-lived services, and manages their state in the
cluster.
"""

from collections.abc import Mapping, Sequence
from typing import Any, override

import docker
from docker.models.services import Service

from .abstractmgr import (
    AbstractManager,
    ManagerException,
    JobStatus,
    JobInfo,
    Image,
    TimeStamp,
    JobName,
    MountsDict,
    ResourcesDict,
)


class SwarmManager(AbstractManager[Service]):
    LABEL_KEYS = {"job_type": "org.chrisproject.job_type"}

    def __init__(self, config_dict: Mapping[str, Any] | None = None) -> None:
        super().__init__(config_dict or {})

        if config_dict is None:
            self.docker_client = docker.from_env()
        else:
            self.docker_client = docker.from_env(environment=config_dict)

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
    ) -> Service:
        """Schedule a new job and return the job, a Swarm service.

        ``networks`` is ignored: Swarm is unsupported, and its jobs do not join pfcon's
        network.
        """
        if resources_dict["number_of_workers"] != 1:
            raise ManagerException(
                "Compute environment only supports number_of_workers=1, "
                "got number_of_workers=" + str(resources_dict["number_of_workers"]),
                status_code=400,
            )

        restart_policy = docker.types.RestartPolicy(condition="none")

        mounts = [
            f"{mounts_dict['outputdir_source']}:{mounts_dict['outputdir_target']}:rw"
        ]
        if mounts_dict["inputdir_source"]:
            mounts.insert(
                0,
                f"{mounts_dict['inputdir_source']}:{mounts_dict['inputdir_target']}:ro",
            )

        resources = docker.types.Resources(
            cpu_limit=int(resources_dict["cpu_limit"] * 1e6),
            mem_limit=resources_dict["memory_limit"] * 1024 * 1024,
        )

        user = None
        if uid is not None:
            user = str(uid) if gid is None else f"{uid}:{gid}"

        try:
            job: Service = self.docker_client.services.create(
                image,
                command,
                name=name,
                env=env,
                mounts=mounts,
                restart_policy=restart_policy,
                resources=resources,
                user=user,
                tty=True,
            )
        except docker.errors.APIError as e:
            raise ManagerException.from_status(str(e), e.status_code)
        return job

    @override
    def get_job(self, name: JobName) -> Service:
        """Get a previously scheduled job object."""
        try:
            job: Service = self.docker_client.services.get(name)
        except docker.errors.NotFound as e:
            raise ManagerException(str(e), status_code=404)
        except docker.errors.APIError as e:
            raise ManagerException.from_status(str(e), e.status_code)
        except docker.errors.InvalidVersion as e:
            raise ManagerException(str(e), status_code=400)
        return job

    @override
    def get_job_logs(self, job: Service, tail: int) -> str:
        logs = b"".join(job.logs(stdout=True, stderr=True, tail=str(tail)))
        return logs.decode(encoding="utf-8", errors="replace")

    @override
    def get_job_info(self, job: Service) -> JobInfo:
        """Get the job's info for a previously scheduled job object."""
        task = self.get_job_task(job)
        if not task:
            return JobInfo(
                name=JobName(""),
                image=Image(""),
                cmd="",
                timestamp=TimeStamp(""),
                message="task not available yet",
                status=JobStatus.notStarted,
            )

        return JobInfo(
            name=JobName(job.name or ""),
            image=Image(task["Spec"]["ContainerSpec"]["Image"]),
            cmd=" ".join(task["Spec"]["ContainerSpec"]["Command"]),
            timestamp=TimeStamp(task["Status"]["Timestamp"]),
            message=self.__get_message_from(task),
            status=self.__state2status(task["Status"]["State"]),
        )

    @classmethod
    def __get_message_from(cls, task: dict[str, Any]) -> str:
        if cls.__was_oom_killed(task):
            return "shutdown by docker swarm (out of memory)"
        message: str = task["Status"]["Message"]
        return message

    @staticmethod
    def __was_oom_killed(task: dict[str, Any]) -> bool:
        status = task["Status"]
        return bool(
            status["State"] == "shutdown"
            and status["ContainerStatus"]["ExitCode"] == 137
        )

    @staticmethod
    def __state2status(state: str) -> JobStatus:
        """Return the job status of a Swarm task's state.

        The states are those of Docker's API:
        https://docs.docker.com/engine/api/v1.41/#tag/Task/operation/TaskList

        They are::

            "new" "allocated" "pending" "assigned" "accepted" "preparing" "ready"
            "starting" "running" "complete" "shutdown" "failed" "rejected" "remove"
            "orphaned"
        """
        if state in (
            "new",
            "allocated",
            "pending",
            "assigned",
            "accepted",
            "preparing",
            "ready",
            "starting",
        ):
            return JobStatus.notStarted
        elif state == "running":
            return JobStatus.started
        elif state in ("failed", "shutdown"):
            return JobStatus.finishedWithError
        elif state == "complete":
            return JobStatus.finishedSuccessfully
        return JobStatus.undefined

    @override
    def remove_job(self, job: Service) -> None:
        """Remove a previously scheduled job."""
        job.remove()

    @override
    def wait_until_removed(self, job: Service) -> None:
        """Return at once. The container may still run: Swarm is unsupported."""

    @override
    def close(self) -> None:
        self.docker_client.close()

    def get_job_task(self, job: Service) -> dict[str, Any] | None:
        """Get the job's task for a previously scheduled job object."""
        tasks: list[dict[str, Any]] = job.tasks()
        return tasks[0] if tasks else None
