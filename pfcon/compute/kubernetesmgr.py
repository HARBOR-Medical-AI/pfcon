"""Kubernetes cluster manager module that provides functionality to schedule jobs as well
as manage their state in the cluster.
"""

import json
from collections.abc import Mapping, Sequence
from typing import Any, override
import logging

from kubernetes import client as k_client
from kubernetes import config as k_config
from kubernetes.client import V1Pod, V1PodList
from kubernetes.client.exceptions import ApiException
from kubernetes.client.models.v1_job import V1Job
from kubernetes.client.models.v1_local_object_reference import V1LocalObjectReference

from .abstractmgr import (
    AbstractManager,
    ManagerException,
    JobInfo,
    JobStatus,
    TimeStamp,
    JobName,
    Image,
    MountsDict,
    ResourcesDict,
)


logger = logging.getLogger(__name__)


def str_to_v1_local_object_reference(image_pull_secret: str) -> V1LocalObjectReference:
    return V1LocalObjectReference(name=image_pull_secret)


def name_of(resource: V1Job | V1Pod) -> str:
    """Return the name of a job or pod that the API server sent."""
    if resource.metadata is None or resource.metadata.name is None:
        raise ManagerException("The API server sent a job or pod without a name")
    return resource.metadata.name


class KubernetesManager(AbstractManager[V1Job]):
    LABEL_KEYS = {"job_type": "chrisproject.org/job-type"}

    def __init__(self, config_dict: Mapping[str, Any]) -> None:
        super().__init__(config_dict)

        # Config's own default, for a manager made from a dict without it
        self.job_namespace: str = config_dict.get("JOB_NAMESPACE") or "default"
        k_config.load_incluster_config()
        self.kube_client = k_client.CoreV1Api()
        self.kube_v1_batch_client = k_client.BatchV1Api()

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
    ) -> V1Job:
        """Schedule a new job and return the job object. ``networks`` is ignored: the
        job's pod shares the cluster's network.
        """
        job_instance = self.create_job(
            image,
            command,
            name,
            resources_dict,
            env,
            uid,
            gid,
            mounts_dict,
            extra_labels=extra_labels,
        )
        job = self.submit_job(job_instance)
        return job

    @override
    def get_job(self, name: JobName) -> V1Job:
        """Get a previously scheduled job object."""
        try:
            job: V1Job = self.kube_v1_batch_client.read_namespaced_job(
                name, self.job_namespace
            )
        except ApiException as e:
            raise ManagerException.from_status(str(e), e.status)
        return job

    @override
    def get_job_logs(self, job: V1Job, tail: int) -> str:
        # TODO: Think of a better way to abstract out logs in case of multiple pods running parallelly

        logs = ""
        pods = self.get_job_pods(name_of(job))
        for pod_item in pods.items:
            logs += self.get_pod_log(name_of(pod_item), tail)

            # Bad: if job dies to OOMKilled, add the reason of death to the logs,
            # and return immediately.
            term_reason = self.__get_termination_reason(pod_item)
            if term_reason is not None:
                if term_reason != "Completed":
                    logs += f"\n{term_reason}"
                return logs
        return logs

    @staticmethod
    def __get_termination_reason(pod: V1Pod) -> str | None:
        statuses = pod.status.container_statuses if pod.status else None
        if not statuses or statuses[0].state is None:
            return None
        termination = statuses[0].state.terminated
        if termination is None:
            return None
        return termination.reason

    @override
    def get_job_info(self, job: V1Job) -> JobInfo:
        """Get the job's info dictionary for a previously scheduled job object."""
        status = JobStatus.notStarted
        message = "task not available yet"
        # a job without a status reads as one whose fields are all None
        job_status = job.status or k_client.V1JobStatus()
        conditions = job_status.conditions
        failed = job_status.failed
        succeeded = job_status.succeeded
        completion_time = job_status.completion_time

        if not (conditions is None and failed is None and succeeded is None):
            if conditions:
                for condition in conditions:
                    if condition.type == "Failed" and condition.status == "True":
                        message = condition.message or ""
                        status = JobStatus.finishedWithError
                        break
        if status == JobStatus.notStarted:
            if completion_time and succeeded:
                message = "finished"
                status = JobStatus.finishedSuccessfully
            elif job_status.active:
                message = "running"
                status = JobStatus.started
            else:
                if job_status.active is None and failed is None and succeeded is None:
                    # job status is being polled while pod is finishing up, or idk. just a strange bug.
                    # https://github.com/FNNDSC/pman/issues/225
                    logger.warning(f"job status is all None: {job.to_dict()}")
                    message = "job is finishing, job.status is None"
                    status = JobStatus.started
                else:
                    message = "inactive"
                    status = JobStatus.undefined
                    logger.warning(
                        f"cannot figure out info: job={job.to_dict()}, status={job_status.to_dict()}"
                    )

        pod_spec = job.spec.template.spec if job.spec else None
        if pod_spec is None:
            raise ManagerException(f"The job {name_of(job)} has no pod spec")
        container = pod_spec.containers[0]
        return JobInfo(
            name=JobName(name_of(job)),
            image=Image(container.image or ""),
            cmd=" ".join(container.command or []),
            timestamp=TimeStamp(
                completion_time.isoformat() if completion_time is not None else ""
            ),
            message=message,
            status=status,
        )

    @override
    def remove_job(self, job: V1Job) -> None:
        """Remove a previously scheduled job."""
        body = k_client.V1DeleteOptions(propagation_policy="Background")
        self.kube_v1_batch_client.delete_namespaced_job(
            name_of(job), body=body, namespace=self.job_namespace
        )

    def create_job(
        self,
        image: Image,
        command: list[str],
        name: JobName,
        resources_dict: ResourcesDict,
        env_l: list[str],
        uid: int | None,
        gid: int | None,
        mounts_dict: MountsDict,
        extra_labels: Mapping[str, str] | None = None,
    ) -> V1Job:
        """Create and return a new job instance."""
        number_of_workers = resources_dict["number_of_workers"]
        cpu_limit = str(resources_dict["cpu_limit"]) + "m"
        memory_limit = str(resources_dict["memory_limit"]) + "Mi"
        gpu_limit = resources_dict["gpu_limit"]

        # About requests and limits:
        # https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/
        #
        # > Note: If a container specifies its own memory limit, but does not specify a memory
        # > request, Kubernetes automatically assigns a memory request that matches the limit.

        limits = {"memory": memory_limit, "cpu": cpu_limit}

        env = []
        for s in env_l:
            key, val = s.split("=", 1)
            env.append(k_client.V1EnvVar(name=key, value=val))

        if gpu_limit > 0:
            # a string: kubernetes 37's typed models refuse an int in limits
            limits["nvidia.com/gpu"] = str(gpu_limit)

        # a uid or gid of None is left out of the request, as an absent one
        security_context = k_client.V1SecurityContext(
            allow_privilege_escalation=False,
            capabilities=k_client.V1Capabilities(drop=["ALL"]),
            run_as_user=uid,
            run_as_group=gid,
        )

        volume_name = self.config.get("VOLUME_NAME")
        if not volume_name:
            raise ManagerException(
                "VOLUME_NAME names no PersistentVolumeClaim for jobs"
            )
        pvc = k_client.V1PersistentVolumeClaimVolumeSource(claim_name=volume_name)
        volume = k_client.V1Volume(
            name="storebase",
            persistent_volume_claim=pvc,
        )
        # A falsy outputdir_source would mount the entire PVC root over
        # /share/outgoing, exposing every job's data to this op container
        # and making op workers fail to find their per-job params files.
        if not mounts_dict["outputdir_source"]:
            raise ManagerException(
                f"outputdir_source must be a non-empty PVC sub_path "
                f"(got {mounts_dict['outputdir_source']!r}); refusing to "
                f"mount the storebase root at "
                f"{mounts_dict['outputdir_target']!r}",
                status_code=500,
            )
        volume_mount_outputdir = k_client.V1VolumeMount(
            mount_path=mounts_dict["outputdir_target"],
            name="storebase",
            sub_path=mounts_dict["outputdir_source"],
            read_only=False,
        )

        volume_mount_inputdir = None
        if mounts_dict["inputdir_source"] is not None:
            # empty string sub_path => mount the whole PVC root
            sub_path = mounts_dict["inputdir_source"] or None
            volume_mount_inputdir = k_client.V1VolumeMount(
                mount_path=mounts_dict["inputdir_target"],
                name="storebase",
                sub_path=sub_path,
                read_only=True,
            )

        dshm_volume: list[k_client.V1Volume] = []
        dshm_mount: list[k_client.V1VolumeMount] = []
        if (shm_size := self.config.get("SHM_SIZE")) is not None:
            dshm_volume.append(
                k_client.V1Volume(
                    name="dshm",
                    empty_dir=k_client.V1EmptyDirVolumeSource(
                        medium="Memory", size_limit=shm_size.as_mib()
                    ),
                )
            )
            dshm_mount.append(
                k_client.V1VolumeMount(
                    mount_path="/dev/shm",  # nosec B108 - shared memory, no temporary file
                    name="dshm",
                )
            )

        container = k_client.V1Container(
            name=name,
            image=image,
            env=env,
            command=command,
            security_context=security_context,
            resources=k_client.V1ResourceRequirements(limits=limits),
            volume_mounts=([volume_mount_inputdir] if volume_mount_inputdir else [])
            + [volume_mount_outputdir, *dshm_mount],
        )

        pod_template_metadata = None
        labels_config = dict(self.config.get("JOB_LABELS") or {})
        labels_config.update(self.translate_labels(extra_labels))
        if labels_config:
            pod_template_metadata = k_client.V1ObjectMeta(labels=labels_config)

        # an empty selector or list is left out of the request, as None is
        image_pull_secrets = self.config.get("IMAGE_PULL_SECRETS") or []
        pod_spec = k_client.V1PodSpec(
            restart_policy="Never",
            containers=[container],
            volumes=[volume, *dshm_volume],
            node_selector=self.config.get("NODE_SELECTOR") or None,
            image_pull_secrets=[
                str_to_v1_local_object_reference(secret)
                for secret in image_pull_secrets
            ]
            or None,
        )

        template = k_client.V1PodTemplateSpec(
            metadata=pod_template_metadata,
            spec=pod_spec,
        )
        # configure job's spec
        spec = k_client.V1JobSpec(
            parallelism=number_of_workers,
            completions=number_of_workers,
            backoff_limit=0,
            ttl_seconds_after_finished=86400,  # 24h
            active_deadline_seconds=604800,  # 1 week
            template=template,
        )
        # instantiate the job object
        job = k_client.V1Job(
            api_version="batch/v1",
            kind="Job",
            metadata=k_client.V1ObjectMeta(name=name),
            spec=spec,
        )
        return job

    def submit_job(self, job: V1Job) -> V1Job:
        """Submit a new job and return the job object."""
        try:
            created: V1Job = self.kube_v1_batch_client.create_namespaced_job(
                body=job, namespace=self.job_namespace
            )
        except ApiException as e:
            raise ManagerException.from_status(str(e), e.status)
        return created

    def get_job_pods(self, name: str) -> V1PodList:
        """Returns all the pods created as part of job."""
        pods: V1PodList = self.kube_client.list_namespaced_pod(
            self.job_namespace, label_selector="job-name=" + name
        )
        return pods

    def get_pod_log(self, pod_name: str, tail: int) -> str:
        try:
            log: str = self.kube_client.read_namespaced_pod_log(
                name=pod_name, namespace=self.job_namespace, tail_lines=tail
            )
        except ApiException as e:
            message = self.__container_creating_message(e)
            if message is not None:
                return message
            log = "Error: check pfcon logs."
            logger.error('Exception getting logs for pod="%s": %s', pod_name, str(e))
        return log

    @staticmethod
    def __container_creating_message(e: ApiException) -> str | None:
        """Return the API server's message while the pod's container is created."""
        body = e.body
        if body is None or "message" not in body or "ContainerCreating" not in body:
            return None
        message: str = json.loads(body)["message"]
        return message

    def get_pod_status(self, name: str) -> V1Pod:
        """Get a pod's status"""
        status: V1Pod = self.kube_client.read_namespaced_pod_status(
            name=name, namespace=self.job_namespace
        )
        return status
