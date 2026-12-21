"""Unit tests of KubernetesManager against canned API server responses.

kubernetes 37's client parses every response into typed models. These tests give the
real client responses, so they need no cluster. The responses are written by hand, in
the API server's JSON shape. Most come through a fake HTTP layer. The tests of what
pfcon tries again, how long it waits and which connections it keeps use a server on
this machine.
"""

import http.server
import io
import json
import os
import shutil
import socket
import tempfile
import threading
import types
import unittest
from datetime import datetime, timedelta
from unittest import mock

import urllib3
from kubernetes import client as k_client
from kubernetes.config import incluster_config
from urllib3.exceptions import MaxRetryError, ProtocolError, SSLError

from pfcon.compute.abstractmgr import MAX_CONNECTIONS, JobStatus, ManagerException
from pfcon.compute.kubernetesmgr import LOG_TIMEOUT, RESTART_POLICY, TRY_AGAIN
from pfcon.worker import TERMINATED

JOB_PATH = "/apis/batch/v1/namespaces/default/jobs/jid-1"
RESOURCES = {
    "number_of_workers": 1,
    "cpu_limit": 1000,
    "memory_limit": 300,
    "gpu_limit": 0,
}
MOUNTS = {
    "inputdir_source": None,
    "inputdir_target": "/share/incoming",
    "outputdir_source": "key-jid-1",
    "outputdir_target": "/share/outgoing",
}

BACKOFF = "Job has reached the specified backoff limit"
COMPLETED = "Reached expected number of succeeded pods"


def condition(kind, message, status="True"):
    """Return a Job's condition of the given type."""
    return {"type": kind, "status": status, "message": message}


def schedule(mgr, env=()):
    """Schedule the job jid-1 with a manager."""
    return mgr.schedule_job(
        "img", ["python", "x"], "jid-1", RESOURCES, list(env), None, None, MOUNTS
    )


def job(status, workers=1, **metadata):
    """Return a Job as the API server sends it, with the given status and metadata."""
    return {
        "kind": "Job",
        "apiVersion": "batch/v1",
        "metadata": {
            "name": "jid-1",
            "namespace": "default",
            "uid": "a5b1c2d3",
            "futureField": {},
            **metadata,
        },
        "spec": {
            "parallelism": workers,
            "template": {
                "spec": {
                    "containers": [
                        {"name": "jid-1", "image": "img", "command": ["python", "x"]}
                    ],
                    "restartPolicy": "Never",
                }
            },
        },
        "status": status,
    }


def pod(phase, state, name="jid-1-abcde", created="2026-12-15T10:00:00Z"):
    """Return a list of one pod in the given phase, its container in the given state."""
    return {
        "kind": "PodList",
        "apiVersion": "v1",
        "metadata": {},
        "items": [
            {
                "metadata": {"name": name, "creationTimestamp": created},
                "spec": {"containers": [{"name": "jid-1", "image": "img"}]},
                "status": {
                    "phase": phase,
                    "containerStatuses": [
                        {
                            "name": "jid-1",
                            "image": "img",
                            "imageID": "",
                            "ready": False,
                            "restartCount": 0,
                            "state": state,
                        }
                    ],
                },
            }
        ],
    }


class FakeApiServer:
    """Answer the client's HTTP requests from routes of a method and a path fragment.

    A route whose body is None answers with the body of the request.
    """

    def __init__(self):
        self.routes = []
        self.requests = []
        self.tokens = []

    def route(self, method, fragment, status, body, content_type="application/json"):
        data = body
        if not isinstance(body, bytes | None):
            data = json.dumps(body).encode()
        self.routes.append((method, fragment, status, data, content_type))

    def urlopen(self, method, url, body=None, headers=None, **kwargs):
        self.requests.append((method, url, body))
        sent = {name.lower(): value for name, value in (headers or {}).items()}
        self.tokens.append(sent.get("authorization"))
        for route_method, fragment, status, data, content_type in self.routes:
            if route_method == method and fragment in url:
                return urllib3.HTTPResponse(
                    body=io.BytesIO(body.encode() if data is None else data),
                    status=status,
                    headers={"Content-Type": content_type},
                    preload_content=kwargs.get("preload_content", True),
                )
        raise AssertionError(f"no route for {method} {url}")


class KubernetesManagerTestBase(unittest.TestCase):
    """Base class of the tests of a manager whose API server is a FakeApiServer."""

    def setUp(self):
        self.server = FakeApiServer()
        patcher = mock.patch.object(urllib3.PoolManager, "urlopen", self.server.urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.mgr = self.manager(
            {"VOLUME_NAME": "pvc", "JOB_NAMESPACE": "default", "JOB_LABELS": {}}
        )

    @staticmethod
    def manager(config, load=None):
        """Return a KubernetesManager of this config, outside any cluster.

        ``load`` puts the cluster's settings in place of the pod's service account.
        """
        from pfcon.compute.kubernetesmgr import KubernetesManager

        with mock.patch(
            "pfcon.compute.kubernetesmgr.k_config.load_incluster_config",
            side_effect=load,
        ):
            return KubernetesManager(config)


class TestKubernetesManagerResponses(KubernetesManagerTestBase):
    def info(self, status):
        """Return what the manager answers for the job jid-1 with this status alone."""
        self.server.routes.clear()
        self.server.route("GET", JOB_PATH, 200, job(status))
        with self.assertNoLogs("pfcon", "DEBUG"):  # its environment holds secrets
            return self.mgr.get_job_info(self.mgr.get_job("jid-1"))

    def logs(self, workers=1):
        """Return what the manager answers for the logs of the job jid-1."""
        self.server.route("GET", JOB_PATH, 200, job({"active": 1}, workers))
        return self.mgr.get_job_logs(self.mgr.get_job("jid-1"), 1000)

    def test_complete_job(self):
        info = self.info(
            {
                "conditions": [
                    {"type": "SuccessCriteriaMet", "status": "True"},
                    {"type": "Complete", "status": "True"},
                ],
                "completionTime": "2026-12-15T10:02:00Z",
                "succeeded": 1,
            }
        )
        self.assertEqual(info.status, JobStatus.finishedSuccessfully)
        self.assertEqual(info.timestamp, "2026-12-15T10:02:00+00:00")
        self.assertEqual((info.image, info.cmd), ("img", "python x"))

    def test_failed_job(self):
        info = self.info(
            {
                "conditions": [
                    {
                        "type": "Failed",
                        "status": "True",
                        "message": "Job has reached the specified backoff limit",
                    }
                ],
                "failed": 1,
            }
        )
        self.assertEqual(info.status, JobStatus.finishedWithError)
        self.assertEqual(info.message, "Job has reached the specified backoff limit")

    def test_ending_job(self):
        """A job is started until its terminal condition: its container may still write.

        These are statuses that the Job controller of Kubernetes 1.37 sent on kind, cut
        to the fields that tell the state of the job.
        """
        failing = {"conditions": [condition("FailureTarget", BACKOFF)]}
        succeeding = {"conditions": [condition("SuccessCriteriaMet", COMPLETED)]}
        failed_pod = {"uncountedTerminatedPods": {"failed": ["4c922f66"]}}
        succeeded_pod = {"uncountedTerminatedPods": {"succeeded": ["82a065b1"]}}
        cases = {
            "a pod is ending": (failing | {"terminating": 1, "failed": 1}, BACKOFF),
            "one of two workers": (failing | {"terminating": 1, "failed": 2}, BACKOFF),
            "its pod has ended": (failing | {"terminating": 0, "failed": 1}, BACKOFF),
            "failed, not counted yet": (
                failing | failed_pod | {"terminating": 1},
                BACKOFF,
            ),
            "succeeded, not counted yet": (
                succeeding | succeeded_pod | {"terminating": 0},
                COMPLETED,
            ),
            "one of two counted": (
                succeeding | succeeded_pod | {"terminating": 0, "succeeded": 1},
                COMPLETED,
            ),
        }
        for name, (status, reason) in cases.items():
            with self.subTest(name):
                info = self.info(status)
                self.assertEqual(
                    (info.status, info.message, info.timestamp),
                    (JobStatus.started, f"finishing: {reason}", ""),
                )

    def test_job_that_waits_for_its_pods(self):
        """A job without a running pod or a condition is started, never undefined."""
        cases = {
            "just created": {},
            "no status": None,
            "a quota refuses its second worker": {"succeeded": 1, "terminating": 0},
            "its evicted pod is ending": {"terminating": 1},
            "its evicted pod has ended": {"terminating": 0},
            "a pod is ending, no condition yet": {"terminating": 1, "failed": 1},
        }
        for name, status in cases.items():
            with self.subTest(name):
                info = self.info(status)
                self.assertEqual(
                    (info.status, info.message),
                    (JobStatus.started, "waiting for its pods to start or end"),
                )

    def test_interim_condition_without_a_message(self):
        info = self.info({"conditions": [{"type": "FailureTarget", "status": "True"}]})
        self.assertEqual(info.message, "finishing: FailureTarget")

    def test_a_terminal_condition_wins_in_any_order(self):
        failed = [condition("FailureTarget", "interim"), condition("Failed", BACKOFF)]
        complete = [
            condition("SuccessCriteriaMet", COMPLETED),
            condition("Complete", COMPLETED),
        ]
        completion = {"completionTime": "2026-12-15T10:02:00Z", "succeeded": 1}
        cases = (
            (failed, {"failed": 1}, JobStatus.finishedWithError, BACKOFF),
            (complete, completion, JobStatus.finishedSuccessfully, "finished"),
        )
        for conditions, counts, expected, message in cases:
            for ordered in (conditions, conditions[::-1]):
                with self.subTest([c["type"] for c in ordered]):
                    info = self.info({"conditions": ordered, **counts})
                    self.assertEqual((info.status, info.message), (expected, message))

    def test_a_count_without_the_terminal_condition_is_not_the_end(self):
        counts = {"completionTime": "2026-12-15T10:02:00Z", "succeeded": 1}
        interim = {"conditions": [condition("SuccessCriteriaMet", COMPLETED)]}
        self.assertEqual(self.info(counts | interim).status, JobStatus.started)

    def test_failed_job_whose_pod_is_ending(self):
        """Before 1.31, Kubernetes sends Failed first: such a job has still failed."""
        failed = {"conditions": [condition("Failed", BACKOFF)]}
        info = self.info(failed | {"terminating": 1, "failed": 1, "active": 1})
        self.assertEqual(info.status, JobStatus.finishedWithError)

    def test_a_condition_that_is_not_true_does_not_count(self):
        for kind in ("Failed", "Complete", "FailureTarget", "SuccessCriteriaMet"):
            with self.subTest(kind):
                info = self.info({"conditions": [condition(kind, "", status="False")]})
                self.assertEqual(
                    (info.status, info.message),
                    (JobStatus.started, "waiting for its pods to start or end"),
                )

    def test_the_environment_of_a_job_is_not_logged(self):
        """It holds the user's CUBE token, and the key of Swift or S3."""
        self.server.route("POST", "/namespaces/default/jobs", 201, None)
        env = ["CHRIS_USER_TOKEN=secret"]
        with self.assertNoLogs("pfcon", "DEBUG"):
            created = schedule(self.mgr, env)
            self.mgr.get_job_info(created)
        sent = created.spec.template.spec.containers[0].env[0]
        self.assertEqual((sent.name, sent.value), ("CHRIS_USER_TOKEN", "secret"))

    def test_the_environment_of_a_refused_job_is_not_logged(self):
        """Nor is it in the error, which pfcon logs and sends to its client."""
        refused = {"kind": "Status", "message": "exceeded quota", "code": 403}
        self.server.route("POST", "/namespaces/default/jobs", 403, refused)
        with (
            self.assertNoLogs("pfcon", "DEBUG"),
            self.assertRaises(ManagerException) as raised,
        ):
            schedule(self.mgr, ["CHRIS_USER_TOKEN=s3cr3t"])
        self.assertIn("exceeded quota", str(raised.exception))
        self.assertNotIn("s3cr3t", str(raised.exception))

    def test_a_worker_ended_by_a_sigterm_is_started_again(self):
        """One that failed is not: its exit code ends the job."""
        _, failed = RESTART_POLICY.rules
        self.assertEqual(failed.action, "FailJob")
        self.assertIn(1, failed.on_exit_codes.values)
        self.assertNotIn(TERMINATED, failed.on_exit_codes.values)

    def test_a_pod_joins_no_network(self):
        """It shares the cluster's network, from which it reaches Swift or S3."""
        self.assertIsNone(self.mgr.service_networks())

    def test_close_empties_the_pools_of_both_clients(self):
        with mock.patch.object(urllib3.PoolManager, "clear", autospec=True) as clear:
            self.mgr.close()
        emptied = {call.args[0] for call in clear.call_args_list}
        clients = (self.mgr.kube_client, self.mgr.kube_log_client)
        pools = {api.api_client.rest_client.pool_manager for api in clients}
        self.assertEqual((emptied, len(pools)), (pools, 2))

    def test_a_job_is_not_started_again_by_default(self):
        self.server.route("POST", "/namespaces/default/jobs", 201, None)
        self.assertEqual(schedule(self.mgr).spec.backoff_limit, 0)

    def test_log_of_a_pod_without_a_node(self):
        """The API server answers 204 for it, and the client None."""
        self.server.route("GET", "/pods?", 200, pod("Pending", None))
        self.server.route("GET", "/log", 204, b"", "text/plain")
        self.assertEqual(self.logs(), "")

    def test_log_that_is_not_utf_8(self):
        self.server.route("GET", "/pods?", 200, pod("Running", {"running": {}}))
        self.server.route("GET", "/log", 200, b"caf\xe9 au lait\n", "text/plain")
        self.assertEqual(self.logs(), "caf\ufffd au lait\n")

    def test_log_of_a_job_whose_pod_was_replaced(self):
        """It is the new pod's, though the evicted one is still listed, and first."""
        pods = pod(
            "Failed",
            {"terminated": {"exitCode": 137, "reason": "Error"}},
            "jid-1-aaaaa",
        )
        new = pod("Running", {"running": {}}, created="2026-12-15T10:01:00Z")
        pods["items"] += new["items"]
        self.server.route("GET", "/pods?", 200, pods)
        self.server.route("GET", "/jid-1-aaaaa/log", 200, b"old\n", "text/plain")
        self.server.route("GET", "/jid-1-abcde/log", 200, b"new\n", "text/plain")
        self.assertEqual(self.logs(), "new\n")

    def test_log_of_several_workers(self):
        pods = pod("Running", {"running": {}}, "jid-1-aaaaa")
        pods["items"] += pod("Running", {"running": {}})["items"]
        self.server.route("GET", "/pods?", 200, pods)
        self.server.route("GET", "/jid-1-aaaaa/log", 200, b"one\n", "text/plain")
        self.server.route("GET", "/jid-1-abcde/log", 200, b"two\n", "text/plain")
        self.assertEqual(self.logs(workers=2), "one\ntwo\n")

    def assertNoLog(self):
        """Assert that a client gets a note in place of the log, and pfcon logs why."""
        with self.assertLogs("pfcon.compute.kubernetesmgr", "ERROR"):
            self.assertEqual(self.logs(), "Error: check pfcon logs.")

    def test_logs_when_the_api_server_cannot_list_the_pods(self):
        self.server.route("GET", "/pods?", 500, {"kind": "Status", "code": 500})
        self.assertNoLog()

    def test_logs_when_the_list_of_pods_does_not_come(self):
        cut = ProtocolError("cut short")
        with mock.patch.object(self.mgr, "get_job_pods", side_effect=cut):
            self.assertNoLog()

    def test_logs_of_a_pod_without_its_creation_time(self):
        undated = pod("Running", {"running": {}}, created=None)
        self.server.route("GET", "/pods?", 200, undated)
        self.assertNoLog()

    def test_log_of_a_job_that_succeeded(self):
        ended = {"terminated": {"exitCode": 0, "reason": "Completed"}}
        self.server.route("GET", "/pods?", 200, pod("Succeeded", ended))
        self.server.route("GET", "/log", 200, b"done\n", "text/plain")
        self.assertEqual(self.logs(), "done\n")

    def test_the_logs_read_before_a_silent_one_are_kept(self):
        pods = pod("Running", {"running": {}}, "jid-1-aaaaa")
        pods["items"] += pod("Running", {"running": {}})["items"]
        self.server.route("GET", "/pods?", 200, pods)
        answers = mock.patch.object(
            self.mgr.kube_log_client,
            "read_namespaced_pod_log",
            side_effect=["one\n", ProtocolError("cut short")],
        )
        with answers, self.assertLogs("pfcon.compute.kubernetesmgr", "ERROR"):
            self.assertEqual(self.logs(workers=2), "one\nError: check pfcon logs.")

    def test_log_that_stops_half_way(self):
        self.server.route("GET", "/pods?", 200, pod("Running", {"running": {}}))
        cut = mock.patch.object(
            self.mgr.kube_log_client,
            "read_namespaced_pod_log",
            side_effect=ProtocolError("cut short"),
        )
        with cut:
            self.assertNoLog()

    def test_running_job(self):
        info = self.info({"active": 1})
        self.assertEqual((info.status, info.message), (JobStatus.started, "running"))

    def test_failed_job_without_a_message(self):
        failed = {"conditions": [{"type": "Failed", "status": "True"}], "failed": 1}
        info = self.info(failed)
        self.assertEqual((info.status, info.message), (JobStatus.finishedWithError, ""))

    def test_logs_of_a_pod_without_a_status(self):
        self.server.route("GET", JOB_PATH, 200, job({"active": 1}))
        pods = pod("Pending", {})
        del pods["items"][0]["status"]
        self.server.route("GET", "/pods?", 200, pods)
        self.server.route("GET", "/log", 200, b"starting\n", "text/plain")
        logs = self.mgr.get_job_logs(self.mgr.get_job("jid-1"), 1000)
        self.assertEqual(logs, "starting\n")

    def test_api_errors(self):
        """A missing job keeps its 404, and a server error becomes a 503."""
        for status, expected in ((404, 404), (500, 503)):
            with self.subTest(status=status):
                self.server.routes.clear()
                self.server.route(
                    "GET", JOB_PATH, status, {"kind": "Status", "code": status}
                )
                with self.assertRaises(ManagerException) as cm:
                    self.mgr.get_job("jid-1")
                self.assertEqual(cm.exception.status_code, expected)

    def test_requests_go_to_the_configured_namespace(self):
        mgr = self.manager({"VOLUME_NAME": "pvc", "JOB_NAMESPACE": "chris-jobs"})
        jobs = "/apis/batch/v1/namespaces/chris-jobs/jobs"
        self.server.route("POST", jobs, 201, job({}))
        self.server.route("GET", jobs + "/jid-1", 200, job({"active": 1}))
        self.server.route("DELETE", jobs + "/jid-1", 200, {"kind": "Status"})
        self.server.route(
            "GET", "/namespaces/chris-jobs/pods?", 200, pod("Running", {})
        )
        self.server.route(
            "GET", "/namespaces/chris-jobs/pods/jid-1-abcde/log", 200, b"", "text/plain"
        )

        schedule(mgr)
        mgr.get_job_logs(mgr.get_job("jid-1"), 10)
        mgr.remove_job(mgr.get_job("jid-1"))

        self.assertEqual(len(self.server.requests), 6)

    def test_a_config_without_a_namespace_means_default(self):
        mgr = self.manager({"VOLUME_NAME": "pvc"})
        self.server.route("GET", JOB_PATH, 200, job({"active": 1}))

        self.assertEqual(mgr.get_job("jid-1").metadata.name, "jid-1")

    def test_job_creation_errors(self):
        """A conflict keeps its 409, and a server error becomes a 503."""
        for status, expected in ((409, 409), (500, 503)):
            with self.subTest(status=status):
                self.server.routes.clear()
                self.server.route(
                    "POST", "/namespaces/default/jobs", status, {"kind": "Status"}
                )
                with self.assertRaises(ManagerException) as cm:
                    schedule(self.mgr)
                self.assertEqual(cm.exception.status_code, expected)

    def test_logs_that_the_api_server_cannot_give(self):
        self.server.route("GET", JOB_PATH, 200, job({"active": 1}))
        self.server.route("GET", "/pods?", 200, pod("Running", {"running": {}}))
        not_found = {"kind": "Status", "message": "pods not found", "code": 404}
        self.server.route("GET", "/log", 404, not_found)

        with self.assertLogs("pfcon.compute.kubernetesmgr", "ERROR"):
            logs = self.mgr.get_job_logs(self.mgr.get_job("jid-1"), 1000)
        self.assertEqual(logs, "Error: check pfcon logs.")

    def test_logs_of_a_container_without_a_state(self):
        self.server.route("GET", JOB_PATH, 200, job({"active": 1}))
        self.server.route("GET", "/pods?", 200, pod("Pending", None))
        self.server.route("GET", "/log", 200, b"waiting\n", "text/plain")

        logs = self.mgr.get_job_logs(self.mgr.get_job("jid-1"), 1000)
        self.assertEqual(logs, "waiting\n")

    def test_logs_come_back_verbatim(self):
        """A log that looks like JSON stays text, and an OOM kill follows it.

        The pods are those of the job, and the log is its tail.
        """
        self.server.route("GET", JOB_PATH, 200, job({"failed": 1}))
        oom_killed = {"terminated": {"exitCode": 137, "reason": "OOMKilled"}}
        self.server.route("GET", "/pods?", 200, pod("Failed", oom_killed))
        self.server.route("GET", "/log", 200, b'{"a": 1}\n', "text/plain")
        logs = self.mgr.get_job_logs(self.mgr.get_job("jid-1"), 1000)
        self.assertEqual(logs, '{"a": 1}\n\nOOMKilled')
        urls = [url for _, url, _ in self.server.requests]
        self.assertTrue(
            any(
                "/pods?" in url and "labelSelector=job-name%3Djid-1" in url
                for url in urls
            ),
            urls,
        )
        self.assertTrue(
            any(
                "/pods/jid-1-abcde/log?" in url and "tailLines=1000" in url
                for url in urls
            ),
            urls,
        )

    def test_logs_of_a_creating_container(self):
        self.server.route("GET", JOB_PATH, 200, job({"active": 1}))
        creating = {"waiting": {"reason": "ContainerCreating"}}
        self.server.route("GET", "/pods?", 200, pod("Pending", creating))
        message = 'container "jid-1" is waiting to start: ContainerCreating'
        self.server.route(
            "GET", "/log", 400, {"kind": "Status", "message": message, "code": 400}
        )
        logs = self.mgr.get_job_logs(self.mgr.get_job("jid-1"), 1000)
        self.assertEqual(logs, message)

    def test_remove_job(self):
        self.server.route("GET", JOB_PATH, 200, job({"succeeded": 1}))
        self.server.route(
            "DELETE", JOB_PATH, 200, {"kind": "Status", "status": "Success"}
        )
        self.mgr.remove_job(self.mgr.get_job("jid-1"))
        method, _, body = self.server.requests[-1]
        self.assertEqual(method, "DELETE")
        options = json.loads(body)
        # the job stays until its pods have ended, so that pfcon can wait for them
        self.assertEqual(options["propagationPolicy"], "Foreground")
        # not a new job of this name, which another request may have made meanwhile
        self.assertEqual(options["preconditions"], {"uid": "a5b1c2d3"})

    def test_remove_job_errors(self):
        """A job that is gone is removed. Another job of its name gives a conflict."""
        self.server.route("GET", JOB_PATH, 200, job({}))
        there = self.mgr.get_job("jid-1")
        for status, expected in ((404, None), (409, 409), (500, 503)):
            with self.subTest(status):
                self.server.routes.clear()
                self.server.route("DELETE", JOB_PATH, status, {"kind": "Status"})
                if expected is None:
                    self.mgr.remove_job(there)
                    continue
                with self.assertRaises(ManagerException) as raised:
                    self.mgr.remove_job(there)
                self.assertEqual(raised.exception.status_code, expected)


class TestRemovedJob(KubernetesManagerTestBase):
    """A removed job, which Kubernetes keeps until its pods have ended (#196)."""

    REMOVED = {
        "deletionTimestamp": "2026-12-19T10:00:30Z",
        "finalizers": ["foregroundDeletion"],
    }

    def there(self, **metadata):
        """Make the cluster have the job jid-1 alone, with the given metadata."""
        self.server.routes.clear()
        status = {"active": 1, "terminating": 0}
        self.server.route("GET", JOB_PATH, 200, job(status, **metadata))

    def gone(self):
        """Make the cluster have no job jid-1."""
        self.server.routes.clear()
        self.server.route("GET", JOB_PATH, 404, {"kind": "Status", "code": 404})

    def wait(self, *changes):
        """Wait for the removed job, with a change of the cluster at each pause."""
        self.there(**self.REMOVED)
        removed, pauses = self.mgr.get_job("jid-1"), []
        self.server.requests.clear()

        def pause(seconds):
            pauses.append(seconds)
            if len(pauses) <= len(changes):
                changes[len(pauses) - 1]()

        # the clock moves with the pauses alone
        with (
            mock.patch("pfcon.compute.kubernetesmgr.time.sleep", pause),
            mock.patch(
                "pfcon.compute.kubernetesmgr.time.monotonic", lambda: sum(pauses)
            ),
        ):
            try:
                self.mgr.wait_until_removed(removed)
            finally:
                self.waited = sum(pauses)

    def test_its_info_says_so(self):
        for metadata, removing in (({}, False), (self.REMOVED, True)):
            with self.subTest(removing=removing):
                self.there(**metadata)
                info = self.mgr.get_job_info(self.mgr.get_job("jid-1"))
                self.assertIs(info.removing, removing)
                self.assertEqual(info.status, JobStatus.started)

    def test_the_wait_ends_once_it_is_gone(self):
        still_there = mock.Mock()
        self.wait(still_there, self.gone)
        self.assertEqual(self.waited, 0.5)
        self.assertEqual([r[0] for r in self.server.requests], ["GET"] * 3)

    def test_a_new_job_of_its_name_is_a_conflict(self):
        """Another request has posted it: this one must not write to its folder."""
        with self.assertRaises(ManagerException) as raised:
            self.wait(lambda: self.there(uid="e6f7a8b9"))
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("posted the job jid-1 again", str(raised.exception))

    def test_it_is_started_until_it_is_gone_even_if_it_failed(self):
        """Before 1.31, Failed comes while its container still runs."""
        failed = {"conditions": [condition("Failed", BACKOFF)], "failed": 1}
        self.server.route("GET", JOB_PATH, 200, job(failed, **self.REMOVED))
        info = self.mgr.get_job_info(self.mgr.get_job("jid-1"))
        self.assertEqual(
            (info.status, info.message),
            (JobStatus.started, "removed, waiting for its pods to end"),
        )

    def test_one_that_succeeded_reads_so_until_it_is_gone(self):
        """Its containers have ended: a plugin may run on what a copy has staged."""
        complete = {"conditions": [condition("Complete", COMPLETED)], "succeeded": 1}
        self.server.route("GET", JOB_PATH, 200, job(complete, **self.REMOVED))
        info = self.mgr.get_job_info(self.mgr.get_job("jid-1"))
        self.assertEqual(info.status, JobStatus.finishedSuccessfully)

    def test_the_wait_is_short(self):
        """A plugin can take 30 seconds, and each POST holds a process of pfcon."""
        with self.assertRaises(ManagerException) as raised:
            self.wait()
        self.assertEqual(raised.exception.status_code, 409)
        self.assertIn("jid-1 was removed", str(raised.exception))
        self.assertTrue(10 <= self.waited <= 10.5, self.waited)

    def test_an_error_of_the_api_server_does_not_pass_for_its_end(self):
        def forbidden():
            self.server.routes.clear()
            self.server.route("GET", JOB_PATH, 403, {"kind": "Status", "code": 403})

        with self.assertRaises(ManagerException) as raised:
            self.wait(forbidden)
        self.assertEqual(raised.exception.status_code, 403)


def local_cluster(port):
    """Return what loads the settings of a server on this machine into a client's."""

    def load(config):
        config.host = f"http://127.0.0.1:{port}"
        config.proxy = None  # whatever the environment says

    return load


class BusyApiServer(http.server.ThreadingHTTPServer):
    """An API server that answers its first requests with errors, then with a Job.

    An error is a status, or None for a connection that ends without an answer. By
    default, each answer says that its connection closes. With ``connections="kept"``
    it stays open. With ``"dropped"`` the server closes it after each answer, as it
    does with an idle connection.
    """

    def __init__(self, errors, connections="closed"):
        super().__init__(("127.0.0.1", 0), self.Handler)
        self.errors = list(errors)
        self.requests = []
        self.mode = connections
        self.opened = 0
        self.ended = threading.Semaphore(0)
        # it looks for the order to stop every 10 ms
        threading.Thread(target=self.serve_forever, args=(0.01,), daemon=True).start()

    def shutdown_request(self, request):
        """Close a connection, and tell that it has ended."""
        super().shutdown_request(request)
        self.ended.release()

    class Handler(http.server.BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.server.opened += 1
            if self.server.mode != "closed":
                self.protocol_version = "HTTP/1.1"  # which keeps a connection

        def answer(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.server.requests.append(self.command)
            errors = self.server.errors
            status = errors.pop(0) if errors else 200
            if status is None:
                return  # the connection ends without an answer
            body = json.dumps(job({}) if status == 200 else {"kind": "Status"}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = self.server.mode == "dropped"

        do_GET = do_POST = do_DELETE = answer

        def log_message(self, *args):
            """Log nothing."""


class LocalApiServerTestBase(unittest.TestCase):
    """Base class of the tests of a manager whose API server is a BusyApiServer."""

    def manager(self, errors, connections="closed"):
        server = BusyApiServer(errors, connections)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        at_once = TRY_AGAIN.new(backoff_factor=0)
        with mock.patch("pfcon.compute.kubernetesmgr.TRY_AGAIN", at_once):
            mgr = KubernetesManagerTestBase.manager(
                {"VOLUME_NAME": "pvc"}, local_cluster(server.server_port)
            )
        self.addCleanup(mgr.close)
        return mgr, server


class TestBusyApiServer(LocalApiServerTestBase):
    """What pfcon does when the API server answers with an error of its own."""

    def test_a_lookup_is_tried_again(self):
        mgr, server = self.manager([503, 500, 429])
        self.assertEqual(mgr.get_job("jid-1").metadata.name, "jid-1")
        self.assertEqual(server.requests, ["GET"] * 4)

    def test_how_often_a_lookup_that_fails_is_tried(self):
        """A 504 has made pfcon wait already, by default for 60 seconds."""
        for status, tries in ((502, 4), (504, 1), (404, 1), (403, 1)):
            with self.subTest(status):
                mgr, server = self.manager([status] * 9)
                with self.assertRaises(ManagerException) as raised:
                    mgr.get_job("jid-1")
                self.assertEqual(raised.exception.status_code, status)
                self.assertEqual(server.requests, ["GET"] * tries)

    def test_a_request_whose_answer_is_lost(self):
        """A creation that reached the server may have made the job."""
        mgr, server = self.manager([None] * 5)
        for request, tries in (
            (lambda: mgr.get_job("jid-1"), ["GET"] * 4),
            (lambda: schedule(mgr), ["POST"]),
        ):
            with self.subTest(tries[0]):
                server.requests.clear()
                with self.assertRaises(ManagerException) as raised:
                    request()
                self.assertEqual(raised.exception.status_code, 503)
                self.assertEqual(server.requests, tries)

    def test_a_failed_tls_handshake_is_final(self):
        """urllib3 would send a creation again too."""
        with self.assertRaises(MaxRetryError):
            TRY_AGAIN.increment("POST", "/", error=SSLError("handshake failed"))

    def test_the_pauses_between_the_tries(self):
        """They take 3 seconds, whatever the server asks for."""
        headers = {"Retry-After": "30"}
        busy = urllib3.HTTPResponse(status=503, headers=headers)
        tries, pauses = TRY_AGAIN, []
        with mock.patch("time.sleep", pauses.append):
            for _ in range(3):
                tries = tries.increment("GET", "/", busy)
                tries.sleep(busy)
        self.assertEqual(sum(pauses), 3)

    def test_an_api_server_that_is_down(self):
        """It refuses connections, as while it starts again."""
        mgr, server = self.manager([])
        there = mgr.get_job("jid-1")
        server.shutdown()
        server.server_close()
        for name, request in (
            ("lookup", lambda: mgr.get_job("jid-1")),
            ("removal", lambda: mgr.remove_job(there)),
            ("creation", lambda: schedule(mgr)),
        ):
            with self.subTest(name), self.assertRaises(ManagerException) as raised:
                request()
            self.assertEqual(raised.exception.status_code, 503)
            self.assertIn("refused", str(raised.exception))

    def test_a_removal_is_tried_again_and_a_creation_is_not(self):
        """The first try of a creation may have made the job."""
        mgr, server = self.manager([200, 503, 200, 503])
        mgr.remove_job(mgr.get_job("jid-1"))
        self.assertEqual(server.requests, ["GET", "DELETE", "DELETE"])
        with self.assertRaises(ManagerException):
            schedule(mgr)
        self.assertEqual(server.requests[3:], ["POST"])


class TestKeptConnections(LocalApiServerTestBase):
    """What the kept manager of a worker relies on: urllib3 reuses its connections."""

    def test_a_second_lookup_opens_no_connection(self):
        mgr, server = self.manager([], connections="kept")
        mgr.get_job("jid-1")
        mgr.get_job("jid-1")
        self.assertEqual((server.requests, server.opened), (["GET", "GET"], 1))

    def test_a_connection_that_the_server_dropped_is_replaced(self):
        """As the API server drops one that has been idle: no request fails for it."""
        mgr, server = self.manager([], connections="dropped")
        mgr.get_job("jid-1")
        for name, request in (
            ("lookup", lambda: mgr.get_job("jid-1")),
            ("creation", lambda: schedule(mgr)),
        ):
            with self.subTest(name):
                self.assertTrue(server.ended.acquire(timeout=5))
                request()
        self.assertEqual(server.requests, ["GET", "GET", "POST"])
        self.assertEqual(server.opened, 3)


class TestServiceAccountToken(unittest.TestCase):
    """A kept manager reads the token again, which the kubelet replaces within the hour.

    The pod's service account is in temporary files, and the time is the test's own.
    """

    def setUp(self):
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        self.token = os.path.join(folder, "token")
        certificate = os.path.join(folder, "ca.crt")
        self.write(self.token, "first")
        self.write(certificate, "a certificate")
        self.now = datetime(2026, 12, 20, 12)
        clock = types.SimpleNamespace(
            datetime=types.SimpleNamespace(now=lambda: self.now), timedelta=timedelta
        )
        self.server = FakeApiServer()
        self.server.route("GET", JOB_PATH, 200, job({}))
        self.server.route("GET", "/log", 200, b"done\n", "text/plain")
        service = {
            "KUBERNETES_SERVICE_HOST": "10.96.0.1",
            "KUBERNETES_SERVICE_PORT": "443",
        }
        for patcher in (
            mock.patch.object(urllib3.PoolManager, "urlopen", self.server.urlopen),
            mock.patch.object(incluster_config, "SERVICE_TOKEN_FILENAME", self.token),
            mock.patch.object(incluster_config, "SERVICE_CERT_FILENAME", certificate),
            mock.patch.object(incluster_config, "datetime", clock),
            mock.patch.dict(os.environ, service),
            mock.patch.object(k_client.Configuration, "_default", None),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        from pfcon.compute.kubernetesmgr import KubernetesManager

        self.mgr = KubernetesManager({"VOLUME_NAME": "pvc"})

    @staticmethod
    def write(path, text):
        with open(path, "w") as f:
            f.write(text)

    def sent(self):
        """Return the tokens that a lookup and a log request send."""
        self.server.tokens.clear()
        self.mgr.get_job("jid-1")
        self.mgr.get_pod_log("jid-1-abcde", 10)
        return self.server.tokens

    def test_a_replaced_token_is_sent_once_a_minute_has_passed(self):
        self.assertEqual(self.sent(), ["bearer first"] * 2)
        self.write(self.token, "second")
        self.now += timedelta(seconds=59)
        self.assertEqual(self.sent(), ["bearer first"] * 2)
        self.now += timedelta(seconds=2)
        self.assertEqual(self.sent(), ["bearer second"] * 2)

    def test_the_settings_are_the_managers_own(self):
        """The default of the client's class would be state that requests share."""
        self.assertIsNone(k_client.Configuration._default)
        clients = {TRY_AGAIN: self.mgr.kube_client, 0: self.mgr.kube_log_client}
        for retries, api in clients.items():
            with self.subTest(retries=retries):
                config = api.api_client.configuration
                pools = api.api_client.rest_client.pool_manager
                self.assertEqual(config.host, "https://10.96.0.1:443")
                self.assertEqual(config.retries, retries)
                self.assertEqual(pools.connection_pool_kw["maxsize"], MAX_CONNECTIONS)
                keepalive = (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                self.assertIn(keepalive, pools.connection_pool_kw["socket_options"])


class TestPodLogOfANodeThatIsDown(unittest.TestCase):
    """The API server reads a pod's log from its node, which may not answer."""

    def test_the_log_is_asked_for_once_and_not_waited_for(self):
        """By default, the client would ask four times for the log of each pod."""
        silent = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(silent.close)
        silent.settimeout(0)
        watchdog = threading.Timer(10, silent.close)  # a lost timeout fails, not hangs
        watchdog.start()
        self.addCleanup(watchdog.cancel)

        created = k_client.V1ObjectMeta(
            name="jid-1-abcde", creation_timestamp=datetime.now()
        )
        pods = k_client.V1PodList(items=[k_client.V1Pod(metadata=created)] * 3)
        three_workers = k_client.V1Job(
            metadata=k_client.V1ObjectMeta(name="jid-1"),
            spec=k_client.V1JobSpec(
                parallelism=3, template=k_client.V1PodTemplateSpec()
            ),
        )
        with (
            mock.patch("pfcon.compute.kubernetesmgr.LOG_TIMEOUT", 0.2),
            self.assertLogs("pfcon.compute.kubernetesmgr", "ERROR"),
        ):
            mgr = KubernetesManagerTestBase.manager(
                {"VOLUME_NAME": "pvc"}, local_cluster(silent.getsockname()[1])
            )
            with mock.patch.object(mgr, "get_job_pods", return_value=pods):
                log = mgr.get_job_logs(three_workers, 10)

        self.assertEqual(log, "Error: check pfcon logs.")
        silent.accept()[0].close()
        with self.assertRaises(BlockingIOError):  # no second connection
            silent.accept()

    def test_the_wait_is_short(self):
        """Each status request waits for the log, and pfcon has 8 workers."""
        self.assertEqual(LOG_TIMEOUT, 5)


if __name__ == "__main__":
    unittest.main()
