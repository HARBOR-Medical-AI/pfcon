"""Kubernetes cluster manager module.

It schedules jobs and manages their state in the cluster.
"""

import copy
import json
import time
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from datetime import datetime
from typing import Any, override
import logging

from kubernetes import client as k_client
from kubernetes import config as k_config
from kubernetes.client import V1Pod, V1PodList
from kubernetes.client.exceptions import ApiException
from kubernetes.client.models.v1_job import V1Job
from kubernetes.client.models.v1_local_object_reference import V1LocalObjectReference
from urllib3.exceptions import HTTPError
from urllib3.util import Retry

from .abstractmgr import (
    MAX_CONNECTIONS,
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

#: how a lookup or a removal is tried again when the API server fails: 3 times, with 3
#: seconds of pauses. A 504 is final, as it took a minute to come. A creation is tried
#: again only when it never reached the server: otherwise it may have made the job
TRY_AGAIN = Retry(
    total=3,
    other=0,  # a failed TLS handshake is final, as it could be a creation's
    backoff_factor=0.5,
    status_forcelist=(429, 500, 502, 503),
    respect_retry_after_header=False,
    allowed_methods=("GET", "DELETE"),
    raise_on_status=False,
)

#: how many seconds pfcon waits for a pod's log, and then for each next part of it. The
#: API server reads the log from the pod's node, which may be down
LOG_TIMEOUT = 5
#: what a client gets in place of a log that the API server does not give
NO_LOG = "Error: check pfcon logs."

#: how many seconds pfcon waits for a removed job to be gone. One that has ended takes
#: 0.2, and a running op job 1 to 3. A plugin can take 30: a POST, which holds one of
#: the threads that answer pfcon's requests meanwhile, gives up before that
REMOVAL_TIMEOUT = 10
#: how many seconds pass between two looks at a removed job
REMOVAL_POLL = 0.25

#: how many pods of a restartable job Kubernetes replaces because they were deleted or
#: killed, for their memory for example
RESTARTS = 3
#: the two ends of a pod that RESTARTS does not count. An evicted pod is always
#: replaced. A worker that failed, with exit code 1, ends the job at once
RESTART_POLICY = k_client.V1PodFailurePolicy(
    rules=[
        k_client.V1PodFailurePolicyRule(
            action="Ignore",
            on_pod_conditions=[
                k_client.V1PodFailurePolicyOnPodConditionsPattern(
                    type="DisruptionTarget", status="True"
                )
            ],
        ),
        k_client.V1PodFailurePolicyRule(
            action="FailJob",
            on_exit_codes=k_client.V1PodFailurePolicyOnExitCodesRequirement(
                operator="In", values=[1]
            ),
        ),
    ]
)


def str_to_v1_local_object_reference(image_pull_secret: str) -> V1LocalObjectReference:
    return V1LocalObjectReference(name=image_pull_secret)


def name_of(resource: V1Job | V1Pod) -> str:
    """Return the name of a job or pod that the API server sent."""
    if resource.metadata is None or resource.metadata.name is None:
        raise ManagerException("The API server sent a job or pod without a name")
    return resource.metadata.name


@contextmanager
def api_server_errors() -> Iterator[None]:
    """Turn an error of the API server, or no answer, into a ManagerException."""
    try:
        yield
    except ApiException as e:
        raise ManagerException.from_status(str(e), e.status)
    except HTTPError as e:
        raise ManagerException(str(e), status_code=503)


def creation_of(pod: V1Pod) -> datetime:
    """Return when a pod that the API server sent was created."""
    if pod.metadata is None or pod.metadata.creation_timestamp is None:
        raise ManagerException("The API server sent a pod without its creation time")
    return pod.metadata.creation_timestamp


class KubernetesManager(AbstractManager[V1Job]):
    LABEL_KEYS = {"job_type": "chrisproject.org/job-type"}

    def __init__(self, config_dict: Mapping[str, Any]) -> None:
        super().__init__(config_dict)

        # Config's own default, for a manager made from a dict without it
        self.job_namespace: str = config_dict.get("JOB_NAMESPACE") or "default"
        # pfcon's own settings: a default of the client's class would be shared state
        cluster = k_client.Configuration()
        k_config.load_incluster_config(cluster)
        api_client = self.__api_client(cluster, TRY_AGAIN)
        self.kube_client = k_client.CoreV1Api(api_client)
        self.kube_v1_batch_client = k_client.BatchV1Api(api_client)
        # A node that is down sends no log, and a status request waits for the log: so
        # this client asks once
        self.kube_log_client = k_client.CoreV1Api(self.__api_client(cluster, 0))

    @staticmethod
    def __api_client(
        cluster: k_client.Configuration, retries: Retry | int
    ) -> k_client.ApiClient:
        """Return a client of the cluster that tries a request again by these rules."""
        # The copy keeps the hook that reads the service account's token again after a
        # minute. Keepalive finds a kept connection that a load balancer dropped without
        # a word: a lookup has no timeout. The pool holds one for each thread.
        config = copy.deepcopy(cluster)
        config.retries = retries
        config.connection_pool_maxsize = MAX_CONNECTIONS
        config.keep_alive = True
        return k_client.ApiClient(config)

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
    ) -> V1Job:
        """Schedule a new job and return the job object.

        ``networks`` is ignored: the job's pod shares the cluster's network.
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
            restartable=restartable,
        )
        job = self.submit_job(job_instance)
        return job

    @override
    def get_job(self, name: JobName) -> V1Job:
        """Get a previously scheduled job object."""
        with api_server_errors():
            job: V1Job = self.kube_v1_batch_client.read_namespaced_job(
                name, self.job_namespace
            )
        return job

    @override
    def get_job_logs(self, job: V1Job, tail: int) -> str:
        # TODO: think of a better way to abstract out the logs of pods that run in
        # parallel

        workers = (job.spec.parallelism if job.spec else None) or 1
        logs = ""
        try:
            # the newest pods: one that was replaced can still be listed
            pods = sorted(
                self.get_job_pods(name_of(job)).items, key=creation_of, reverse=True
            )
            for pod_item in pods[:workers]:
                logs += self.get_pod_log(name_of(pod_item), tail)

                # Bad: if job dies to OOMKilled, add the reason of death to the logs,
                # and return immediately.
                term_reason = self.__get_termination_reason(pod_item)
                if term_reason is not None:
                    if term_reason != "Completed":
                        logs += f"\n{term_reason}"
                    return logs
        except (ApiException, HTTPError, ManagerException) as e:
            # no list of pods, or a node that does not answer: the other pods are not
            # asked, so that a status request waits only once
            logger.error('Exception getting logs for job="%s": %s', name_of(job), e)
            logs += NO_LOG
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
        status, message = _get_status_from(job)
        completion_time = job.status.completion_time if job.status else None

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
            removing=_is_removed(job),
        )

    @override
    def remove_job(self, job: V1Job) -> None:
        """Remove a previously scheduled job, unless it is gone already."""
        body = k_client.V1DeleteOptions(
            # Kubernetes keeps the job until its pods have ended: they may still write
            propagation_policy="Foreground",
            # its UID: another request may have put a new job of this name in its place
            preconditions=k_client.V1Preconditions(uid=_uid_of(job)),
        )
        try:
            with api_server_errors():
                self.kube_v1_batch_client.delete_namespaced_job(
                    name_of(job), body=body, namespace=self.job_namespace
                )
        except ManagerException as e:
            if e.status_code != 404:
                raise

    @override
    def wait_until_removed(self, job: V1Job) -> None:
        """Return once a removed job is gone.

        Raise a 409 when it is still there after REMOVAL_TIMEOUT seconds. Raise one too
        when another request has put a new job in its place.
        """
        name = JobName(name_of(job))
        deadline = time.monotonic() + REMOVAL_TIMEOUT
        while True:
            try:
                found = self.get_job(name)
            except ManagerException as e:
                if e.status_code != 404:
                    raise
                return
            if _uid_of(found) != _uid_of(job):
                # its folder holds the input and the parameters of the new job already
                raise ManagerException(
                    f"Another request has posted the job {name} again", status_code=409
                )
            if time.monotonic() > deadline:
                raise ManagerException(
                    f"The job {name} was removed, but its containers have not ended "
                    f"yet. Post it again later.",
                    status_code=409,
                )
            time.sleep(REMOVAL_POLL)

    @override
    def close(self) -> None:
        for api in (self.kube_client, self.kube_log_client):
            api.api_client.close()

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
        restartable: bool = False,
    ) -> V1Job:
        """Create and return a new job instance.

        Its container sets limits and no requests. Kubernetes then copies each limit to
        its request, unless an admission default applies. See
        https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/.
        """
        number_of_workers = resources_dict["number_of_workers"]
        cpu_limit = str(resources_dict["cpu_limit"]) + "m"
        memory_limit = str(resources_dict["memory_limit"]) + "Mi"
        gpu_limit = resources_dict["gpu_limit"]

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
                "VOLUME_NAME is empty: jobs need a PersistentVolumeClaim"
            )
        pvc = k_client.V1PersistentVolumeClaimVolumeSource(claim_name=volume_name)
        volume = k_client.V1Volume(
            name="storebase",
            persistent_volume_claim=pvc,
        )
        # An empty outputdir_source would mount the whole PVC root over /share/outgoing.
        # That would expose every job's data to this op container, and its worker would
        # not find the params files of its job.
        if not mounts_dict["outputdir_source"]:
            raise ManagerException(
                f"outputdir_source must be a non-empty PVC sub_path "
                f"(got {mounts_dict['outputdir_source']!r}); refusing to "
                f"mount the storebase root at "
                f"{mounts_dict['outputdir_target']!r}"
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
            backoff_limit=RESTARTS if restartable else 0,
            pod_failure_policy=RESTART_POLICY if restartable else None,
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
        with api_server_errors():
            created: V1Job = self.kube_v1_batch_client.create_namespaced_job(
                body=job, namespace=self.job_namespace
            )
        return created

    def get_job_pods(self, name: str) -> V1PodList:
        """Return all the pods created as part of a job."""
        pods: V1PodList = self.kube_client.list_namespaced_pod(
            self.job_namespace, label_selector="job-name=" + name
        )
        return pods

    def get_pod_log(self, pod_name: str, tail: int) -> str:
        """Return the end of a pod's log. Raise HTTPError when its node is silent."""
        try:
            log: str | None = self.kube_log_client.read_namespaced_pod_log(
                name=pod_name,
                namespace=self.job_namespace,
                tail_lines=tail,
                _request_timeout=LOG_TIMEOUT,
            )
            return log or ""  # None for a pod that has no node yet
        except UnicodeDecodeError as e:  # a program can write any byte
            text: str = e.object.decode(errors="replace")
            return text
        except ApiException as e:
            message = self.__container_creating_message(e)
            if message is not None:
                return message
            logger.error('Exception getting logs for pod="%s": %s', pod_name, str(e))
            return NO_LOG

    @staticmethod
    def __container_creating_message(e: ApiException) -> str | None:
        """Return the API server's message while the pod's container is created."""
        body = e.body
        if body is None or "message" not in body or "ContainerCreating" not in body:
            return None
        message: str = json.loads(body)["message"]
        return message

    def get_pod_status(self, name: str) -> V1Pod:
        """Get a pod's status."""
        status: V1Pod = self.kube_client.read_namespaced_pod_status(
            name=name, namespace=self.job_namespace
        )
        return status


def _uid_of(job: V1Job) -> str | None:
    """Return what tells a job from another one of its name."""
    return job.metadata.uid if job.metadata else None


def _is_removed(job: V1Job) -> bool:
    """Return whether a job is there only until its pods have ended."""
    return bool(job.metadata and job.metadata.deletion_timestamp)


def _get_status_from(job: V1Job) -> tuple[JobStatus, str]:
    """Return a job's status, with the message that explains it.

    A job is started until Kubernetes gives it a terminal condition. Before that, one of
    its containers may still run, or Kubernetes may still start one. A removed job that
    failed is started until it is gone: before 1.31, its containers may still run.
    """
    found = job.status.conditions if job.status else None
    conditions = {c.type: c for c in found or [] if c.status == "True"}

    if failed := conditions.get("Failed"):
        if _is_removed(job):
            return JobStatus.started, "removed, waiting for its pods to end"
        return JobStatus.finishedWithError, failed.message or ""
    if "Complete" in conditions:
        return JobStatus.finishedSuccessfully, "finished"
    if job.status and job.status.active:
        return JobStatus.started, "running"

    # Kubernetes 1.31 and later set one of these first, and the terminal condition only
    # once the job's pods have ended
    interim = conditions.get("FailureTarget") or conditions.get("SuccessCriteriaMet")
    if interim:
        return JobStatus.started, f"finishing: {interim.message or interim.type}"
    return JobStatus.started, "waiting for its pods to start or end"
