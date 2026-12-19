"""Unit tests of the client-managed job resources, with a mocked DockerManager.

The resources are CopyJob, PluginJob, UploadJob and DeleteJob. No running Docker daemon
is needed.

Tests cover:
- CopyJobList POST: schedules copy container, saves job_params.json
- CopyJob GET: returns copy container status
- CopyJob DELETE: removes copy container
- PluginJobList POST: schedules plugin container directly (no copy)
- PluginJob GET/DELETE: returns/removes plugin container
- UploadJobList POST: schedules upload container, idempotency checks
- UploadJob GET/DELETE: returns/removes upload container
- DeleteJobList POST: schedules delete container
- DeleteJob GET/DELETE: returns/removes delete container
- No-op behavior for storage modes that don't need copy/upload
- End-to-end kubernetes_pvc volume mount sub_path (regression #162)
- The routes while Kubernetes ends a job's pod, and the jobs that it starts again (#185)
- The routes while the pods of a removed job end (#196)
- The routes when the cluster cannot tell whether a job is there
- The log: no token, and no secret of a job
- CONTAINER_ENV <-> COMPUTE_VOLUME_TYPE config validation
"""

import copy
import io
import json
import logging
import os
import shutil
import tempfile
import zipfile
from datetime import UTC, datetime, timedelta
from unittest import TestCase, mock

import jwt
from flask_like import url_for

from pfcon.__version__ import __version__
from flask_like import create_app
from pfcon.compute.abstractmgr import JobInfo, JobStatus, ManagerException

#: the op jobs' settings in these tests, which differ from pfcon's defaults
OP_JOB_SETTINGS = {"OP_JOB_CPU_LIMIT": 250, "OP_JOB_MEMORY_LIMIT": 100}

#: the resources of every op job, whatever limits a client sends with it (#173)
OP_JOB_RESOURCES = {
    "number_of_workers": 1,
    "cpu_limit": 250,
    "memory_limit": 100,
    "gpu_limit": 0,
}

#: Limits sent with an op job, as CUBE sends them with its copy and upload jobs. pfcon
#: must take the request and ignore them. So any text will do.
IGNORED_LIMITS = {"cpu_limit": "ignored", "memory_limit": "ignored"}


def _make_job_info(status, message="", image="test-image", cmd="", timestamp=""):
    return JobInfo(
        name="test-job",
        image=image,
        cmd=cmd,
        timestamp=timestamp,
        message=message,
        status=status,
    )


class NewResourcesTestBase(TestCase):
    """Base class for all new resource tests with mocked compute."""

    def setUp(self):
        logging.disable(logging.WARNING)
        self.tmpdir = tempfile.mkdtemp()

        env_patch = {
            "APPLICATION_MODE": "dev",
            "CONTAINER_ENV": "docker",
            "COMPUTE_VOLUME_TYPE": "host",
            "STOREBASE": self.tmpdir,
            "STOREBASE_MOUNT": self.tmpdir,
        }
        with mock.patch.dict(os.environ, env_patch):
            self.app = create_app(
                {
                    "PFCON_INNETWORK": True,
                    "STORAGE_ENV": "fslink",
                    "PFCON_OP_IMAGE": "ghcr.io/fnndsc/pfconopjob:test",
                    **OP_JOB_SETTINGS,
                }
            )

        self.client = self.app.test_client()

        with self.app.test_request_context():
            url = url_for("api.auth")
            creds = {
                "pfcon_user": self.app.config.get("PFCON_USER"),
                "pfcon_password": self.app.config.get("PFCON_PASSWORD"),
            }
            r = self.client.post(
                url, data=json.dumps(creds), content_type="application/json"
            )
            self.headers = {"Authorization": "Bearer " + r.json["token"]}

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        logging.disable(logging.NOTSET)

    def _use_storage_service(self, storage_env):
        """Switch the app to Swift or S3 storage, with dummy credentials."""
        self.app.config["STORAGE_ENV"] = storage_env
        self.app.config.setdefault(
            "SWIFT_CONNECTION_PARAMS",
            {"user": "u", "key": "k", "authurl": "http://swift:8080/auth/v1.0"},
        )
        self.app.config.setdefault("SWIFT_CONTAINER_NAME", "users")
        self.app.config.setdefault(
            "S3_CONNECTION_PARAMS",
            {
                "endpoint_url": "http://s3:9000",
                "access_key": "a",
                "secret_key": "s",
                "region_name": "us-east-1",
            },
        )
        self.app.config.setdefault("S3_BUCKET_NAME", "users")


# ---------------------------------------------------------------------------
# CopyJobList / CopyJob tests
# ---------------------------------------------------------------------------


class TestCopyJobList(NewResourcesTestBase):
    def test_get_returns_server_info(self):
        with self.app.test_request_context():
            url = url_for("api.copyjoblist")
        response = self.client.get(url, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["server_version"], __version__)
        self.assertEqual(response.json["storage_env"], "fslink")

    def test_post_schedules_copy_container(self):
        job_id = "copy-test-1"
        data = {
            "jid": job_id,
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
            **IGNORED_LIMITS,
        }

        copy_info = _make_job_info(JobStatus.notStarted)

        with self.app.test_request_context():
            url = url_for("api.copyjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            # First get_job call: idempotency check finds no existing job
            mgr.get_job.side_effect = [
                ManagerException("not found", status_code=404),
            ]
            mgr.schedule_job.return_value = "mock_copy_job"
            mgr.get_job_info.return_value = copy_info

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        self.assertIn("compute", response.json)

        # job_params.json must have been written
        params_file = os.path.join(self.tmpdir, "key-" + job_id, "job_params.json")
        self.assertTrue(os.path.isfile(params_file))
        with open(params_file) as f:
            saved = json.load(f)
        self.assertEqual(saved["jid"], job_id)
        self.assertEqual(saved["storage_env"], "fslink")

        # Schedule was called with '-copy' suffix
        scheduled_name = mgr.schedule_job.call_args[0][2]
        self.assertEqual(scheduled_name, job_id + "-copy")

        # fslink copy needs input mount (storebase root)
        mounts = mgr.schedule_job.call_args[0][7]
        self.assertIsNotNone(mounts["inputdir_source"])

        # fslink has no storage service, whose network the copy would join
        self.assertIsNone(mgr.schedule_job.call_args.kwargs["networks"])

        # pfcon's resources, not the plugin's that the request sends
        self.assertEqual(mgr.schedule_job.call_args[0][3], OP_JOB_RESOURCES)

    def _post_copy(self, job_id, compute_mgr_class):
        """POST a copy job with a mocked manager; return the response and manager."""
        data = {
            "jid": job_id,
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
        }
        with self.app.test_request_context():
            url = url_for("api.copyjoblist")

        with mock.patch(f"pfcon.base_resources.{compute_mgr_class}") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.side_effect = [
                ManagerException("not found", status_code=404),
            ]
            mgr.schedule_job.return_value = "mock_copy_job"
            mgr.get_job_info.return_value = _make_job_info(JobStatus.notStarted)

            response = self.client.post(url, data=data, headers=self.headers)
        return response, mgr

    def test_post_schedules_swift_and_s3_copy_on_pfcon_networks(self):
        """A Swift or S3 copy job on Docker or Podman is scheduled on pfcon's networks.

        It joins them before it starts: its first request must reach the storage.
        """
        for storage_env in ("swift", "s3"):
            with self.subTest(storage_env=storage_env):
                self._use_storage_service(storage_env)
                with mock.patch(
                    "pfcon.base_resources.get_pfcon_networks",
                    return_value=["pfcon_remote"],
                ) as get_networks:
                    response, mgr = self._post_copy(
                        "copy-" + storage_env + "-1", "DockerManager"
                    )

                self.assertEqual(response.status_code, 201)
                get_networks.assert_called_once_with(self.app.config["PFCON_SELECTOR"])
                self.assertEqual(
                    mgr.schedule_job.call_args.kwargs["networks"], ["pfcon_remote"]
                )

    def test_post_schedules_copy_without_networks_on_kubernetes(self):
        """On Kubernetes, the copy job is given no network to join.

        Its pod shares the cluster's network.
        """
        self._use_storage_service("s3")
        self.app.config["CONTAINER_ENV"] = "kubernetes"
        with mock.patch("pfcon.base_resources.get_pfcon_networks") as get_networks:
            response, mgr = self._post_copy("copy-k8s-1", "KubernetesManager")

        self.assertEqual(response.status_code, 201)
        get_networks.assert_not_called()
        self.assertIsNone(mgr.schedule_job.call_args.kwargs["networks"])

    def test_post_idempotent_existing_copy(self):
        """A running copy container gives its status, and no new one is scheduled."""
        job_id = "copy-idemp-1"
        data = {
            "jid": job_id,
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
        }

        with self.app.test_request_context():
            url = url_for("api.copyjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            # Existing copy container found and running
            mgr.get_job.return_value = "existing_copy"
            mgr.get_job_info.return_value = _make_job_info(
                JobStatus.started, image="pfconopjob"
            )
            mgr.get_job_logs.return_value = ""

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["compute"]["status"], "started")
        # schedule_job NOT called (idempotent)
        mgr.schedule_job.assert_not_called()

    def test_post_reschedules_failed_copy(self):
        """If previous copy failed, remove it and re-schedule."""
        job_id = "copy-resched-1"
        key_dir = os.path.join(self.tmpdir, "key-" + job_id)
        os.makedirs(os.path.join(key_dir, "incoming"), exist_ok=True)

        data = {
            "jid": job_id,
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
        }

        failed_info = _make_job_info(JobStatus.finishedWithError)
        new_info = _make_job_info(JobStatus.notStarted)

        with self.app.test_request_context():
            url = url_for("api.copyjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mock_failed = mock.MagicMock()
            mgr.get_job.side_effect = [mock_failed]
            mgr.get_job_info.side_effect = [failed_info, new_info]
            mgr.schedule_job.return_value = "new_copy_job"

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        # Old copy was removed
        mgr.remove_job.assert_called_once_with(mock_failed)
        # New copy was scheduled
        mgr.schedule_job.assert_called_once()

    def test_post_reschedules_undefined_copy(self):
        """If previous copy has undefined status, remove it and re-schedule."""
        job_id = "copy-undef-1"
        key_dir = os.path.join(self.tmpdir, "key-" + job_id)
        os.makedirs(os.path.join(key_dir, "incoming"), exist_ok=True)

        data = {
            "jid": job_id,
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
        }

        undef_info = _make_job_info(JobStatus.undefined)
        new_info = _make_job_info(JobStatus.notStarted)

        with self.app.test_request_context():
            url = url_for("api.copyjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mock_undef = mock.MagicMock()
            mgr.get_job.side_effect = [mock_undef]
            mgr.get_job_info.side_effect = [undef_info, new_info]
            mgr.schedule_job.return_value = "new_copy_job"

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        mgr.remove_job.assert_called_once_with(mock_undef)
        mgr.schedule_job.assert_called_once()

    def test_post_idempotent_finished_copy(self):
        """If copy container finished successfully, return its status."""
        job_id = "copy-done-1"
        data = {
            "jid": job_id,
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
        }

        with self.app.test_request_context():
            url = url_for("api.copyjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.return_value = "existing_copy"
            mgr.get_job_info.return_value = _make_job_info(
                JobStatus.finishedSuccessfully, image="pfconopjob"
            )
            mgr.get_job_logs.return_value = "copy done"

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["compute"]["status"], "finishedSuccessfully")
        mgr.schedule_job.assert_not_called()

    def test_post_noop_for_zipfile_storage(self):
        """Copy is a no-op for non-fslink/swift storage."""
        original = self.app.config["PFCON_INNETWORK"]
        self.app.config["PFCON_INNETWORK"] = False
        self.app.config["STORAGE_ENV"] = "zipfile"
        try:
            with self.app.test_request_context():
                url = url_for("api.copyjoblist")
            data = {
                "jid": "copy-noop-1",
                "input_dirs": ["foo"],
                "output_dir": "bar",
            }
            response = self.client.post(url, data=data, headers=self.headers)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json["compute"]["status"], "finishedSuccessfully")
            self.assertEqual(response.json["compute"]["message"], "copySkipped")
        finally:
            self.app.config["PFCON_INNETWORK"] = original
            self.app.config["STORAGE_ENV"] = "fslink"

    def test_post_empty_input_dirs_schedules_copy_container(self):
        """A copy with no input_dirs still creates the container.

        The container does nothing and exits 0, which fs-type plugins need.
        """
        job_id = "copy-empty-1"
        data = {
            "jid": job_id,
            "output_dir": "home/foo/feed/output",
            # no input_dirs sent — empty list by default
        }

        copy_info = _make_job_info(JobStatus.notStarted)

        with self.app.test_request_context():
            url = url_for("api.copyjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.side_effect = [
                ManagerException("not found", status_code=404),
            ]
            mgr.schedule_job.return_value = "mock_copy_job"
            mgr.get_job_info.return_value = copy_info

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        self.assertIn("compute", response.json)
        # Container must still be scheduled
        mgr.schedule_job.assert_called_once()

        # job_params.json must have been written with an empty input_dirs list
        params_file = os.path.join(self.tmpdir, "key-" + job_id, "job_params.json")
        self.assertTrue(os.path.isfile(params_file))
        with open(params_file) as f:
            saved = json.load(f)
        self.assertEqual(saved["input_dirs"], [])


class TestCopyJob(NewResourcesTestBase):
    def test_get_returns_copy_status(self):
        job_id = "copy-get-1"
        with self.app.test_request_context():
            url = url_for("api.copyjob", job_id=job_id)

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.return_value = "mock_copy_job"
            mgr.get_job_info.return_value = _make_job_info(
                JobStatus.started, image="pfconopjob"
            )
            mgr.get_job_logs.return_value = ""

            response = self.client.get(url, headers=self.headers)

        self.assertEqual(response.status_code, 200)
        compute = response.json["compute"]
        self.assertEqual(compute["jid"], job_id)
        self.assertEqual(compute["status"], "started")
        # get_job was called with '-copy' suffix
        mgr.get_job.assert_called_once_with(job_id + "-copy")

    def test_delete_removes_copy_container(self):
        job_id = "copy-del-1"
        with self.app.test_request_context():
            url = url_for("api.copyjob", job_id=job_id)

        mock_job = mock.MagicMock()
        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.return_value = mock_job

            response = self.client.delete(url, headers=self.headers)

        self.assertEqual(response.status_code, 204)
        mgr.get_job.assert_called_once_with(job_id + "-copy")
        mgr.remove_job.assert_called_once_with(mock_job)

    def test_delete_tolerates_missing_container(self):
        job_id = "copy-del-2"
        with self.app.test_request_context():
            url = url_for("api.copyjob", job_id=job_id)

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.side_effect = ManagerException("not found", status_code=404)

            response = self.client.delete(url, headers=self.headers)

        self.assertEqual(response.status_code, 204)
        mgr.remove_job.assert_not_called()


# ---------------------------------------------------------------------------
# PluginJobList / PluginJob tests
# ---------------------------------------------------------------------------


class TestPluginJobList(NewResourcesTestBase):
    def test_post_schedules_plugin_directly_for_fslink(self):
        """For fslink in-network, PluginJobList.post schedules the plugin container.

        The POST copies nothing: a copy job already staged the input.
        """
        job_id = "plugin-test-1"

        # Create the incoming dir (as if copy already ran)
        incoming = os.path.join(self.tmpdir, "key-" + job_id, "incoming")
        os.makedirs(incoming, exist_ok=True)
        with open(os.path.join(incoming, "test.txt"), "w") as f:
            f.write("test")

        data = {
            "jid": job_id,
            "entrypoint": ["python3", "/usr/local/bin/simplefsapp"],
            "args": ["--dir", "/share/incoming"],
            "auid": "cube",
            "number_of_workers": "1",
            "cpu_limit": "1000",
            "memory_limit": "200",
            "gpu_limit": "0",
            "image": "fnndsc/pl-simplefsapp",
            "type": "fs",
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
        }

        plugin_info = _make_job_info(
            JobStatus.notStarted, image="fnndsc/pl-simplefsapp"
        )

        with self.app.test_request_context():
            url = url_for("api.pluginjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.side_effect = [
                ManagerException("not found", status_code=404),  # idempotency
                "mock_copy_job",  # copy guard
            ]
            mgr.schedule_job.return_value = "mock_plugin_job"
            mgr.get_job_info.side_effect = [
                _make_job_info(JobStatus.finishedSuccessfully),  # copy guard
                plugin_info,  # schedule response
            ]

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["data"], {})
        self.assertIn("compute", response.json)

        # Main job scheduled directly (no '-copy' suffix)
        scheduled_name = mgr.schedule_job.call_args[0][2]
        self.assertEqual(scheduled_name, job_id)

        # the plugin's own resources, which the request sends, not an op job's
        self.assertEqual(
            mgr.schedule_job.call_args[0][3],
            {
                "number_of_workers": 1,
                "cpu_limit": 1000,
                "memory_limit": 200,
                "gpu_limit": 0,
            },
        )

    def test_post_plugin_never_joins_pfcon_networks(self):
        """A plugin, which pfcon does not trust, joins none of pfcon's networks.

        That holds with Swift or S3 storage too, whose copy and upload jobs join them.
        """
        for storage_env in ("swift", "s3"):
            with self.subTest(storage_env=storage_env):
                self._use_storage_service(storage_env)
                job_id = "plugin-" + storage_env + "-net-1"
                os.makedirs(
                    os.path.join(self.tmpdir, "key-" + job_id, "incoming"),
                    exist_ok=True,
                )
                data = {
                    "jid": job_id,
                    "entrypoint": ["python3", "/usr/local/bin/simplefsapp"],
                    "args": ["--dir", "/share/incoming"],
                    "auid": "cube",
                    "number_of_workers": "1",
                    "cpu_limit": "1000",
                    "memory_limit": "200",
                    "gpu_limit": "0",
                    "image": "fnndsc/pl-simplefsapp",
                    "type": "fs",
                    "input_dirs": ["home/foo/feed/input"],
                    "output_dir": "home/foo/feed/output",
                }
                with self.app.test_request_context():
                    url = url_for("api.pluginjoblist")

                with (
                    mock.patch("pfcon.base_resources.DockerManager") as MockMgr,
                    mock.patch(
                        "pfcon.base_resources.get_pfcon_networks",
                        return_value=["pfcon_remote"],
                    ),
                ):
                    mgr = MockMgr.return_value
                    mgr.get_job.side_effect = [
                        ManagerException("not found", status_code=404),  # idempotency
                        "mock_copy_job",  # copy guard
                    ]
                    mgr.schedule_job.return_value = "mock_plugin_job"
                    mgr.get_job_info.side_effect = [
                        _make_job_info(JobStatus.finishedSuccessfully),  # copy guard
                        _make_job_info(JobStatus.notStarted),  # schedule response
                    ]
                    response = self.client.post(url, data=data, headers=self.headers)

                self.assertEqual(response.status_code, 201, response.json)
                self.assertEqual(mgr.schedule_job.call_args[0][2], job_id)
                self.assertIsNone(mgr.schedule_job.call_args.kwargs["networks"])

    def test_post_idempotent_existing_plugin(self):
        """A running plugin container gives its status, and no new one is scheduled."""
        job_id = "plugin-idemp-1"

        incoming = os.path.join(self.tmpdir, "key-" + job_id, "incoming")
        os.makedirs(incoming, exist_ok=True)

        data = {
            "jid": job_id,
            "entrypoint": ["python3", "/usr/local/bin/simplefsapp"],
            "args": ["--dir", "/share/incoming"],
            "auid": "cube",
            "number_of_workers": "1",
            "cpu_limit": "1000",
            "memory_limit": "200",
            "gpu_limit": "0",
            "image": "fnndsc/pl-simplefsapp",
            "type": "fs",
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
        }

        with self.app.test_request_context():
            url = url_for("api.pluginjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.return_value = "existing_plugin"
            mgr.get_job_info.return_value = _make_job_info(
                JobStatus.started, image="fnndsc/pl-simplefsapp"
            )
            mgr.get_job_logs.return_value = ""

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["compute"]["status"], "started")
        mgr.schedule_job.assert_not_called()

    def test_post_reschedules_failed_plugin(self):
        """If previous plugin failed, remove it and re-schedule."""
        job_id = "plugin-resched-1"

        incoming = os.path.join(self.tmpdir, "key-" + job_id, "incoming")
        os.makedirs(incoming, exist_ok=True)
        with open(os.path.join(incoming, "test.txt"), "w") as f:
            f.write("test")

        data = {
            "jid": job_id,
            "entrypoint": ["python3", "/usr/local/bin/simplefsapp"],
            "args": ["--dir", "/share/incoming"],
            "auid": "cube",
            "number_of_workers": "1",
            "cpu_limit": "1000",
            "memory_limit": "200",
            "gpu_limit": "0",
            "image": "fnndsc/pl-simplefsapp",
            "type": "fs",
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
        }

        failed_info = _make_job_info(
            JobStatus.finishedWithError, image="fnndsc/pl-simplefsapp"
        )
        new_info = _make_job_info(JobStatus.notStarted, image="fnndsc/pl-simplefsapp")

        with self.app.test_request_context():
            url = url_for("api.pluginjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mock_failed = mock.MagicMock()
            mgr.get_job.side_effect = [mock_failed, "mock_copy_job"]
            mgr.get_job_info.side_effect = [
                failed_info,  # idempotency → remove
                _make_job_info(JobStatus.finishedSuccessfully),  # copy guard
                new_info,  # schedule response
            ]
            mgr.schedule_job.return_value = "new_plugin_job"

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        mgr.remove_job.assert_called_once_with(mock_failed)
        mgr.schedule_job.assert_called_once()

    def test_post_reschedules_undefined_plugin(self):
        """If previous plugin has undefined status, remove and re-schedule."""
        job_id = "plugin-undef-1"

        incoming = os.path.join(self.tmpdir, "key-" + job_id, "incoming")
        os.makedirs(incoming, exist_ok=True)
        with open(os.path.join(incoming, "test.txt"), "w") as f:
            f.write("test")

        data = {
            "jid": job_id,
            "entrypoint": ["python3", "/usr/local/bin/simplefsapp"],
            "args": ["--dir", "/share/incoming"],
            "auid": "cube",
            "number_of_workers": "1",
            "cpu_limit": "1000",
            "memory_limit": "200",
            "gpu_limit": "0",
            "image": "fnndsc/pl-simplefsapp",
            "type": "fs",
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
        }

        undef_info = _make_job_info(JobStatus.undefined, image="fnndsc/pl-simplefsapp")
        new_info = _make_job_info(JobStatus.notStarted, image="fnndsc/pl-simplefsapp")

        with self.app.test_request_context():
            url = url_for("api.pluginjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mock_undef = mock.MagicMock()
            mgr.get_job.side_effect = [mock_undef, "mock_copy_job"]
            mgr.get_job_info.side_effect = [
                undef_info,  # idempotency → remove
                _make_job_info(JobStatus.finishedSuccessfully),  # copy guard
                new_info,  # schedule response
            ]
            mgr.schedule_job.return_value = "new_plugin_job"

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        mgr.remove_job.assert_called_once_with(mock_undef)
        mgr.schedule_job.assert_called_once()

    def test_post_empty_input_dirs_allowed_for_fslink(self):
        """For fslink storage, the plugin POST accepts no input_dirs.

        An fs-type plugin, for one, makes its own data and has nothing to copy.
        """
        job_id = "plugin-empty-1"

        # Copy worker creates incoming dir even when input_dirs is empty
        incoming = os.path.join(self.tmpdir, "key-" + job_id, "incoming")
        os.makedirs(incoming, exist_ok=True)

        data = {
            "jid": job_id,
            "entrypoint": ["python3", "/usr/local/bin/simplefsapp"],
            "args": ["/share/outgoing"],
            "auid": "cube",
            "number_of_workers": "1",
            "cpu_limit": "1000",
            "memory_limit": "200",
            "gpu_limit": "0",
            "image": "fnndsc/pl-simplefsapp",
            "type": "fs",
            # no input_dirs sent — empty list by default
            "output_dir": "home/foo/feed/output",
        }

        plugin_info = _make_job_info(
            JobStatus.notStarted, image="fnndsc/pl-simplefsapp"
        )

        with self.app.test_request_context():
            url = url_for("api.pluginjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.side_effect = [
                ManagerException("not found", status_code=404),  # idempotency
                "mock_copy_job",  # copy guard
            ]
            mgr.schedule_job.return_value = "mock_plugin_job"
            mgr.get_job_info.side_effect = [
                _make_job_info(JobStatus.finishedSuccessfully),  # copy guard
                plugin_info,  # schedule response
            ]

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        mgr.schedule_job.assert_called_once()


class TestPluginJob(NewResourcesTestBase):
    def test_get_returns_plugin_status(self):
        job_id = "plugin-get-1"
        with self.app.test_request_context():
            url = url_for("api.pluginjob", job_id=job_id)

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.return_value = "mock_job"
            mgr.get_job_info.return_value = _make_job_info(
                JobStatus.finishedSuccessfully, image="fnndsc/pl-simplefsapp"
            )
            mgr.get_job_logs.return_value = "done"

            response = self.client.get(url, headers=self.headers)

        self.assertEqual(response.status_code, 200)
        compute = response.json["compute"]
        self.assertEqual(compute["status"], "finishedSuccessfully")
        self.assertEqual(compute["logs"], "done")
        # Called with the job_id directly (no suffix)
        mgr.get_job.assert_called_once_with(job_id)

    def test_delete_removes_plugin_container(self):
        job_id = "plugin-del-1"
        with self.app.test_request_context():
            url = url_for("api.pluginjob", job_id=job_id)

        mock_job = mock.MagicMock()
        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.return_value = mock_job

            response = self.client.delete(url, headers=self.headers)

        self.assertEqual(response.status_code, 204)
        mgr.get_job.assert_called_once_with(job_id)
        mgr.remove_job.assert_called_once_with(mock_job)


class TestPluginJobFile(NewResourcesTestBase):
    def test_get_returns_metadata_for_fslink(self):
        job_id = "pluginfile-1"

        # Create output files
        output_path = os.path.join(self.tmpdir, "home/foo/feed/output")
        os.makedirs(os.path.join(output_path, "results"), exist_ok=True)
        with open(os.path.join(output_path, "results", "out.txt"), "w") as f:
            f.write("output")

        with self.app.test_request_context():
            url = url_for("api.pluginjobfile", job_id=job_id)

        response = self.client.get(
            url,
            query_string={"job_output_path": "home/foo/feed/output"},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200)
        content = json.loads(response.data.decode())
        self.assertEqual(content["job_output_path"], "home/foo/feed/output")
        self.assertIn("results/out.txt", content["rel_file_paths"])

    def test_get_strips_plugin_chrislink_files_for_fslink(self):
        """Remove a .chrislink file that a plugin wrote, and leave it out of the list.

        No later fslink job can then expand it again.
        """
        job_id = "pluginfile-chrislink-1"

        output_path = os.path.join(self.tmpdir, "home/foo/feed/output")
        os.makedirs(os.path.join(output_path, "subdir"), exist_ok=True)
        with open(os.path.join(output_path, "legit.txt"), "w") as f:
            f.write("legitimate output")
        evil_top = os.path.join(output_path, "evil.chrislink")
        with open(evil_top, "w") as f:
            f.write("home/victim/private")
        evil_nested = os.path.join(output_path, "subdir", "evil.chrislink")
        with open(evil_nested, "w") as f:
            f.write("home/victim/private")

        with self.app.test_request_context():
            url = url_for("api.pluginjobfile", job_id=job_id)

        response = self.client.get(
            url,
            query_string={"job_output_path": "home/foo/feed/output"},
            headers=self.headers,
        )

        self.assertEqual(response.status_code, 200)
        content = json.loads(response.data.decode())
        self.assertIn("legit.txt", content["rel_file_paths"])
        self.assertNotIn("evil.chrislink", content["rel_file_paths"])
        self.assertNotIn("subdir/evil.chrislink", content["rel_file_paths"])
        self.assertFalse(os.path.exists(evil_top))
        self.assertFalse(os.path.exists(evil_nested))

    def test_get_without_query_param_returns_400(self):
        job_id = "pluginfile-2"
        with self.app.test_request_context():
            url = url_for("api.pluginjobfile", job_id=job_id)

        response = self.client.get(url, headers=self.headers)
        self.assertEqual(response.status_code, 400)

    def test_get_does_not_schedule_upload(self):
        """PluginJobFile.get must NOT schedule an upload, as the removed JobFile did."""
        job_id = "pluginfile-noupload"

        output_path = os.path.join(self.tmpdir, "home/foo/feed/output")
        os.makedirs(output_path, exist_ok=True)
        with open(os.path.join(output_path, "test.txt"), "w") as f:
            f.write("data")

        with self.app.test_request_context():
            url = url_for("api.pluginjobfile", job_id=job_id)

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value

            response = self.client.get(
                url,
                query_string={"job_output_path": "home/foo/feed/output"},
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 200)
        # schedule_job must not have been called
        mgr.schedule_job.assert_not_called()


# ---------------------------------------------------------------------------
# UploadJobList / UploadJob tests
# ---------------------------------------------------------------------------


class TestUploadJobList(NewResourcesTestBase):
    def test_post_noop_for_fslink(self):
        """Upload is a no-op for fslink storage."""
        with self.app.test_request_context():
            url = url_for("api.uploadjoblist")
        data = {
            "jid": "upload-noop-1",
            "job_output_path": "foo/output",
        }
        response = self.client.post(url, data=data, headers=self.headers)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["compute"]["status"], "finishedSuccessfully")
        self.assertEqual(response.json["compute"]["message"], "uploadSkipped")

    def test_post_schedules_upload_for_swift(self):
        """Upload container is scheduled for swift storage."""
        self.app.config["STORAGE_ENV"] = "swift"
        self.app.config.setdefault(
            "SWIFT_CONNECTION_PARAMS",
            {"user": "u", "key": "k", "authurl": "http://swift:8080/auth/v1.0"},
        )
        self.app.config.setdefault("SWIFT_CONTAINER_NAME", "users")

        job_id = "upload-swift-1"
        key_dir = os.path.join(self.tmpdir, "key-" + job_id)
        os.makedirs(key_dir, exist_ok=True)

        try:
            with self.app.test_request_context():
                url = url_for("api.uploadjoblist")

            data = {"jid": job_id, "job_output_path": "foo/output", **IGNORED_LIMITS}

            upload_info = _make_job_info(JobStatus.notStarted)

            with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
                mgr = MockMgr.return_value
                mgr.get_job.side_effect = [
                    "mock_plugin_job",  # plugin guard
                    ManagerException("not found", status_code=404),  # idempotency
                ]
                mgr.schedule_job.return_value = "mock_upload_job"
                mgr.get_job_info.side_effect = [
                    _make_job_info(JobStatus.finishedSuccessfully),  # plugin guard
                    upload_info,  # schedule response
                ]

                with mock.patch(
                    "pfcon.base_resources.get_pfcon_networks",
                    return_value=["pfcon_remote"],
                ):
                    response = self.client.post(url, data=data, headers=self.headers)

            self.assertEqual(response.status_code, 201)
            scheduled_name = mgr.schedule_job.call_args[0][2]
            self.assertEqual(scheduled_name, job_id + "-upload")

            # it joins pfcon's networks before it starts, to reach Swift
            self.assertEqual(
                mgr.schedule_job.call_args.kwargs["networks"], ["pfcon_remote"]
            )

            # upload worker needs no input mount
            mounts = mgr.schedule_job.call_args[0][7]
            self.assertIsNone(mounts["inputdir_source"])

            # pfcon's resources, not the plugin's that the request sends
            self.assertEqual(mgr.schedule_job.call_args[0][3], OP_JOB_RESOURCES)

            # upload_params.json should exist
            params_file = os.path.join(key_dir, "upload_params.json")
            self.assertTrue(os.path.isfile(params_file))
        finally:
            self.app.config["STORAGE_ENV"] = "fslink"

    def test_post_idempotent_existing_upload(self):
        """A running upload container gives its status, and no new one is scheduled."""
        self.app.config["STORAGE_ENV"] = "swift"
        self.app.config.setdefault(
            "SWIFT_CONNECTION_PARAMS",
            {"user": "u", "key": "k", "authurl": "http://swift:8080/auth/v1.0"},
        )
        self.app.config.setdefault("SWIFT_CONTAINER_NAME", "users")

        job_id = "upload-idemp-1"

        try:
            with self.app.test_request_context():
                url = url_for("api.uploadjoblist")

            data = {
                "jid": job_id,
                "job_output_path": "foo/output",
            }

            with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
                mgr = MockMgr.return_value
                mgr.get_job.side_effect = [
                    "mock_plugin_job",  # plugin guard
                    "existing_upload",  # idempotency: found running
                ]
                mgr.get_job_info.side_effect = [
                    _make_job_info(JobStatus.finishedSuccessfully),  # plugin guard
                    _make_job_info(
                        JobStatus.started, image="pfconopjob"
                    ),  # idempotency
                ]
                mgr.get_job_logs.return_value = ""

                response = self.client.post(url, data=data, headers=self.headers)

            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json["compute"]["status"], "started")
            # schedule_job NOT called (idempotent)
            mgr.schedule_job.assert_not_called()
        finally:
            self.app.config["STORAGE_ENV"] = "fslink"

    def test_post_reschedules_failed_upload(self):
        """If previous upload failed, remove it and re-schedule."""
        self.app.config["STORAGE_ENV"] = "swift"
        self.app.config.setdefault(
            "SWIFT_CONNECTION_PARAMS",
            {"user": "u", "key": "k", "authurl": "http://swift:8080/auth/v1.0"},
        )
        self.app.config.setdefault("SWIFT_CONTAINER_NAME", "users")

        job_id = "upload-resched-1"
        key_dir = os.path.join(self.tmpdir, "key-" + job_id)
        os.makedirs(key_dir, exist_ok=True)

        try:
            with self.app.test_request_context():
                url = url_for("api.uploadjoblist")

            data = {
                "jid": job_id,
                "job_output_path": "foo/output",
            }

            failed_info = _make_job_info(JobStatus.finishedWithError)
            new_info = _make_job_info(JobStatus.notStarted)

            with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
                mgr = MockMgr.return_value
                mock_failed = mock.MagicMock()
                mgr.get_job.side_effect = [
                    "mock_plugin_job",  # plugin guard
                    mock_failed,  # idempotency: found failed
                ]
                mgr.get_job_info.side_effect = [
                    _make_job_info(JobStatus.finishedSuccessfully),  # plugin guard
                    failed_info,  # idempotency → remove
                    new_info,  # schedule response
                ]
                mgr.schedule_job.return_value = "new_upload_job"

                with mock.patch(
                    "pfcon.base_resources.get_pfcon_networks",
                    return_value=["pfcon_remote"],
                ):
                    response = self.client.post(url, data=data, headers=self.headers)

            self.assertEqual(response.status_code, 201)
            # Old upload was removed
            mgr.remove_job.assert_called_once_with(mock_failed)
            # New upload was scheduled
            mgr.schedule_job.assert_called_once()
        finally:
            self.app.config["STORAGE_ENV"] = "fslink"


class TestUploadJob(NewResourcesTestBase):
    def test_get_returns_upload_status(self):
        job_id = "upload-get-1"
        with self.app.test_request_context():
            url = url_for("api.uploadjob", job_id=job_id)

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.return_value = "mock_upload"
            mgr.get_job_info.return_value = _make_job_info(
                JobStatus.finishedSuccessfully
            )
            mgr.get_job_logs.return_value = "upload done"

            response = self.client.get(url, headers=self.headers)

        self.assertEqual(response.status_code, 200)
        compute = response.json["compute"]
        self.assertEqual(compute["jid"], job_id)
        self.assertEqual(compute["status"], "finishedSuccessfully")
        mgr.get_job.assert_called_once_with(job_id + "-upload")

    def test_delete_removes_upload_container(self):
        job_id = "upload-del-1"
        with self.app.test_request_context():
            url = url_for("api.uploadjob", job_id=job_id)

        mock_job = mock.MagicMock()
        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.return_value = mock_job

            response = self.client.delete(url, headers=self.headers)

        self.assertEqual(response.status_code, 204)
        mgr.get_job.assert_called_once_with(job_id + "-upload")
        mgr.remove_job.assert_called_once_with(mock_job)


# ---------------------------------------------------------------------------
# DeleteJobList / DeleteJob tests
# ---------------------------------------------------------------------------


class TestDeleteJobList(NewResourcesTestBase):
    def test_post_schedules_delete_container(self):
        job_id = "del-test-1"
        key_dir = os.path.join(self.tmpdir, "key-" + job_id)
        os.makedirs(os.path.join(key_dir, "incoming"), exist_ok=True)

        with self.app.test_request_context():
            url = url_for("api.deletejoblist")

        data = {"jid": job_id, **IGNORED_LIMITS}
        del_info = _make_job_info(JobStatus.notStarted)

        not_found = ManagerException("not found", status_code=404)
        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.side_effect = [
                not_found,  # copy guard
                not_found,  # plugin guard
                not_found,  # upload guard
                not_found,  # idempotency
            ]
            mgr.schedule_job.return_value = "mock_del_job"
            mgr.get_job_info.return_value = del_info

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        self.assertIn("compute", response.json)

        # delete_params.json must exist
        params_file = os.path.join(key_dir, "delete_params.json")
        self.assertTrue(os.path.isfile(params_file))
        with open(params_file) as f:
            saved = json.load(f)
        self.assertEqual(saved["jid"], job_id)

        # Scheduled with '-delete' suffix
        scheduled_name = mgr.schedule_job.call_args[0][2]
        self.assertEqual(scheduled_name, job_id + "-delete")

        # delete worker needs no input mount
        mounts = mgr.schedule_job.call_args[0][7]
        self.assertIsNone(mounts["inputdir_source"])

        # pfcon's resources, not the plugin's that the request sends
        self.assertEqual(mgr.schedule_job.call_args[0][3], OP_JOB_RESOURCES)

    def test_post_noop_when_no_key_dir(self):
        """If the key directory doesn't exist, return success immediately."""
        job_id = "del-noop-1"
        with self.app.test_request_context():
            url = url_for("api.deletejoblist")

        data = {"jid": job_id}
        response = self.client.post(url, data=data, headers=self.headers)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["compute"]["status"], "finishedSuccessfully")
        self.assertEqual(response.json["compute"]["message"], "deleteSkipped")

    def test_post_idempotent_existing_delete(self):
        """A running delete container gives its status, and no new one is scheduled."""
        job_id = "del-idemp-1"
        key_dir = os.path.join(self.tmpdir, "key-" + job_id)
        os.makedirs(os.path.join(key_dir, "incoming"), exist_ok=True)

        with self.app.test_request_context():
            url = url_for("api.deletejoblist")

        data = {"jid": job_id}

        not_found = ManagerException("not found", status_code=404)
        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.side_effect = [
                not_found,  # copy guard
                not_found,  # plugin guard
                not_found,  # upload guard
                "existing_delete",  # idempotency: found running
            ]
            mgr.get_job_info.return_value = _make_job_info(
                JobStatus.started, image="pfconopjob"
            )
            mgr.get_job_logs.return_value = ""

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["compute"]["status"], "started")
        mgr.schedule_job.assert_not_called()

    def test_post_reschedules_failed_delete(self):
        """If previous delete failed, remove it and re-schedule."""
        job_id = "del-resched-1"
        key_dir = os.path.join(self.tmpdir, "key-" + job_id)
        os.makedirs(os.path.join(key_dir, "incoming"), exist_ok=True)

        with self.app.test_request_context():
            url = url_for("api.deletejoblist")

        data = {"jid": job_id}

        failed_info = _make_job_info(JobStatus.finishedWithError)
        new_info = _make_job_info(JobStatus.notStarted)

        not_found = ManagerException("not found", status_code=404)
        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mock_failed = mock.MagicMock()
            mgr.get_job.side_effect = [
                not_found,  # copy guard
                not_found,  # plugin guard
                not_found,  # upload guard
                mock_failed,  # idempotency: found failed
            ]
            mgr.get_job_info.side_effect = [failed_info, new_info]
            mgr.schedule_job.return_value = "new_del_job"

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        mgr.remove_job.assert_called_once_with(mock_failed)
        mgr.schedule_job.assert_called_once()

    def test_post_reschedules_undefined_delete(self):
        """If previous delete has undefined status, remove and re-schedule."""
        job_id = "del-undef-1"
        key_dir = os.path.join(self.tmpdir, "key-" + job_id)
        os.makedirs(os.path.join(key_dir, "incoming"), exist_ok=True)

        with self.app.test_request_context():
            url = url_for("api.deletejoblist")

        data = {"jid": job_id}

        undef_info = _make_job_info(JobStatus.undefined)
        new_info = _make_job_info(JobStatus.notStarted)

        not_found = ManagerException("not found", status_code=404)
        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mock_undef = mock.MagicMock()
            mgr.get_job.side_effect = [
                not_found,  # copy guard
                not_found,  # plugin guard
                not_found,  # upload guard
                mock_undef,  # idempotency: found undefined
            ]
            mgr.get_job_info.side_effect = [undef_info, new_info]
            mgr.schedule_job.return_value = "new_del_job"

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        mgr.remove_job.assert_called_once_with(mock_undef)
        mgr.schedule_job.assert_called_once()

    def test_post_idempotent_finished_delete(self):
        """If delete container finished successfully, return its status."""
        job_id = "del-done-1"
        key_dir = os.path.join(self.tmpdir, "key-" + job_id)
        os.makedirs(os.path.join(key_dir, "incoming"), exist_ok=True)

        with self.app.test_request_context():
            url = url_for("api.deletejoblist")

        data = {"jid": job_id}

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.return_value = "existing_delete"
            mgr.get_job_info.return_value = _make_job_info(
                JobStatus.finishedSuccessfully, image="pfconopjob"
            )
            mgr.get_job_logs.return_value = "deleted"

            response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["compute"]["status"], "finishedSuccessfully")
        mgr.schedule_job.assert_not_called()


class TestDeleteJob(NewResourcesTestBase):
    def test_get_returns_delete_status(self):
        job_id = "del-get-1"
        with self.app.test_request_context():
            url = url_for("api.deletejob", job_id=job_id)

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.return_value = "mock_del"
            mgr.get_job_info.return_value = _make_job_info(
                JobStatus.finishedSuccessfully
            )
            mgr.get_job_logs.return_value = "deleted"

            response = self.client.get(url, headers=self.headers)

        self.assertEqual(response.status_code, 200)
        compute = response.json["compute"]
        self.assertEqual(compute["jid"], job_id)
        self.assertEqual(compute["status"], "finishedSuccessfully")
        mgr.get_job.assert_called_once_with(job_id + "-delete")

    def test_delete_removes_delete_container(self):
        job_id = "del-del-1"
        with self.app.test_request_context():
            url = url_for("api.deletejob", job_id=job_id)

        mock_job = mock.MagicMock()
        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr.get_job.return_value = mock_job

            response = self.client.delete(url, headers=self.headers)

        self.assertEqual(response.status_code, 204)
        mgr.get_job.assert_called_once_with(job_id + "-delete")
        mgr.remove_job.assert_called_once_with(mock_job)


# ---------------------------------------------------------------------------
# Job safeguard tests
# ---------------------------------------------------------------------------


class TestPluginJobCopyGuard(NewResourcesTestBase):
    """Safeguard: with in-network fslink, Swift or S3, a plugin needs a copy job."""

    _plugin_data = {
        "entrypoint": ["python3", "/usr/local/bin/simplefsapp"],
        "args": ["--dir", "/share/incoming"],
        "auid": "cube",
        "number_of_workers": "1",
        "cpu_limit": "1000",
        "memory_limit": "200",
        "gpu_limit": "0",
        "image": "fnndsc/pl-simplefsapp",
        "type": "fs",
        "input_dirs": ["home/foo/feed/input"],
        "output_dir": "home/foo/feed/output",
    }

    def _post_plugin(self, job_id, mgr_setup):
        data = dict(self._plugin_data, jid=job_id)

        with self.app.test_request_context():
            url = url_for("api.pluginjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr_setup(mgr)
            response = self.client.post(url, data=data, headers=self.headers)
        return response

    def test_rejected_when_no_copy_job(self):
        """409 when no copy job exists."""
        not_found = ManagerException("not found", status_code=404)

        def setup(mgr):
            mgr.get_job.side_effect = [
                not_found,  # idempotency
                not_found,  # copy guard: not found
            ]

        response = self._post_plugin("guard-nocopy", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("No copy job found", response.json["message"])

    def test_rejected_when_copy_started(self):
        """409 when copy job is still running."""
        not_found = ManagerException("not found", status_code=404)

        def setup(mgr):
            mgr.get_job.side_effect = [
                not_found,  # idempotency
                "mock_copy_job",  # copy guard
            ]
            mgr.get_job_info.return_value = _make_job_info(JobStatus.started)

        response = self._post_plugin("guard-copyrun", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("started", response.json["message"])
        self.assertIn("copy job", response.json["message"].lower())

    def test_rejected_when_copy_not_started(self):
        """409 when copy job hasn't started yet."""
        not_found = ManagerException("not found", status_code=404)

        def setup(mgr):
            mgr.get_job.side_effect = [
                not_found,  # idempotency
                "mock_copy_job",  # copy guard
            ]
            mgr.get_job_info.return_value = _make_job_info(JobStatus.notStarted)

        response = self._post_plugin("guard-copyns", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("notStarted", response.json["message"])

    def test_rejected_when_copy_failed(self):
        """409 when copy job finished with error."""
        not_found = ManagerException("not found", status_code=404)

        def setup(mgr):
            mgr.get_job.side_effect = [
                not_found,  # idempotency
                "mock_copy_job",  # copy guard
            ]
            mgr.get_job_info.return_value = _make_job_info(JobStatus.finishedWithError)

        response = self._post_plugin("guard-copyfail", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("finishedWithError", response.json["message"])

    def test_rejected_when_copy_undefined(self):
        """409 when copy job has undefined status."""
        not_found = ManagerException("not found", status_code=404)

        def setup(mgr):
            mgr.get_job.side_effect = [
                not_found,  # idempotency
                "mock_copy_job",  # copy guard
            ]
            mgr.get_job_info.return_value = _make_job_info(JobStatus.undefined)

        response = self._post_plugin("guard-copyundef", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("undefined", response.json["message"])

    def test_no_guard_for_zipfile_storage(self):
        """Copy guard does not apply for out-of-network zipfile mode."""
        self.app.config["PFCON_INNETWORK"] = False
        self.app.config["STORAGE_ENV"] = "zipfile"

        try:
            job_id = "guard-zipfile"
            incoming = os.path.join(self.tmpdir, "key-" + job_id, "incoming")
            os.makedirs(incoming, exist_ok=True)

            data = dict(self._plugin_data, jid=job_id)

            # Create a minimal zip file for zipfile storage
            import io
            import zipfile

            zip_buf = io.BytesIO()
            with zipfile.ZipFile(zip_buf, "w") as zf:
                zf.writestr("test.txt", "test")
            zip_buf.seek(0)

            with self.app.test_request_context():
                url = url_for("api.pluginjoblist")

            with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
                mgr = MockMgr.return_value
                mgr.get_job.side_effect = ManagerException("not found", status_code=404)
                mgr.schedule_job.return_value = "mock_plugin"
                mgr.get_job_info.return_value = _make_job_info(JobStatus.notStarted)

                response = self.client.post(
                    url,
                    data={**data, "data_file": (zip_buf, "data.zip")},
                    headers=self.headers,
                    content_type="multipart/form-data",
                )

            self.assertEqual(response.status_code, 201)
            mgr.schedule_job.assert_called_once()
        finally:
            self.app.config["PFCON_INNETWORK"] = True
            self.app.config["STORAGE_ENV"] = "fslink"

    def test_bad_zip_file_is_refused(self):
        """A data_file that is not a zip gets a 400, and no job is scheduled."""
        import io

        self.app.config["PFCON_INNETWORK"] = False
        self.app.config["STORAGE_ENV"] = "zipfile"
        try:
            data = dict(
                self._plugin_data,
                jid="bad-zipfile",
                data_file=(io.BytesIO(b"not a zip file"), "data.zip"),
            )
            with self.app.test_request_context():
                url = url_for("api.pluginjoblist")
            with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
                mgr = MockMgr.return_value
                mgr.get_job.side_effect = ManagerException("not found", status_code=404)
                response = self.client.post(
                    url,
                    data=data,
                    headers=self.headers,
                    content_type="multipart/form-data",
                )
            self.assertEqual(response.status_code, 400)
            self.assertIn("Bad zip file", response.json["message"])
            mgr.schedule_job.assert_not_called()
        finally:
            self.app.config["PFCON_INNETWORK"] = True
            self.app.config["STORAGE_ENV"] = "fslink"

    def test_a_zip_whose_link_holds_a_path_that_is_not_plain_is_refused(self):
        """A ChRIS link to a path with a '..' name gets a 400, and no job runs."""
        import io
        import zipfile

        zip_buf = io.BytesIO()
        with zipfile.ZipFile(zip_buf, "w") as job_zip:
            job_zip.writestr("x.chrislink", "home/foo/../bar/uploads")
        zip_buf.seek(0)
        self.app.config["PFCON_INNETWORK"] = False
        self.app.config["STORAGE_ENV"] = "zipfile"
        try:
            data = dict(
                self._plugin_data, jid="dotdot-link", data_file=(zip_buf, "data.zip")
            )
            with self.app.test_request_context():
                url = url_for("api.pluginjoblist")
            with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
                mgr = MockMgr.return_value
                mgr.get_job.side_effect = ManagerException("not found", status_code=404)
                response = self.client.post(
                    url,
                    data=data,
                    headers=self.headers,
                    content_type="multipart/form-data",
                )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(
                response.json["message"],
                "data_file: Invalid input path: home/foo/../bar/uploads",
            )
            mgr.schedule_job.assert_not_called()
        finally:
            self.app.config["PFCON_INNETWORK"] = True
            self.app.config["STORAGE_ENV"] = "fslink"


class TestUploadJobPluginGuard(NewResourcesTestBase):
    """Safeguard: with in-network Swift or S3, an upload needs a finished plugin job."""

    def setUp(self):
        super().setUp()
        self.app.config["STORAGE_ENV"] = "swift"
        self.app.config.setdefault(
            "SWIFT_CONNECTION_PARAMS",
            {
                "user": "u",
                "key": "k",
                "authurl": "http://swift:8080/auth/v1.0",
            },
        )
        self.app.config.setdefault("SWIFT_CONTAINER_NAME", "users")

    def tearDown(self):
        self.app.config["STORAGE_ENV"] = "fslink"
        super().tearDown()

    def _post_upload(self, job_id, mgr_setup):
        data = {"jid": job_id, "job_output_path": "foo/output"}

        with self.app.test_request_context():
            url = url_for("api.uploadjoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr_setup(mgr)
            response = self.client.post(url, data=data, headers=self.headers)
        return response

    def test_rejected_when_no_plugin_job(self):
        """409 when no plugin job exists."""

        def setup(mgr):
            mgr.get_job.side_effect = ManagerException("not found", status_code=404)

        response = self._post_upload("guard-noplugin", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("No plugin job found", response.json["message"])

    def test_rejected_when_plugin_started(self):
        """409 when plugin job is still running."""

        def setup(mgr):
            mgr.get_job.return_value = "mock_plugin"
            mgr.get_job_info.return_value = _make_job_info(JobStatus.started)

        response = self._post_upload("guard-plugrun", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("started", response.json["message"])
        self.assertIn("plugin job", response.json["message"].lower())

    def test_rejected_when_plugin_not_started(self):
        """409 when plugin job hasn't started yet."""

        def setup(mgr):
            mgr.get_job.return_value = "mock_plugin"
            mgr.get_job_info.return_value = _make_job_info(JobStatus.notStarted)

        response = self._post_upload("guard-plugns", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("notStarted", response.json["message"])

    def test_rejected_when_plugin_undefined(self):
        """409 when plugin job has undefined status."""

        def setup(mgr):
            mgr.get_job.return_value = "mock_plugin"
            mgr.get_job_info.return_value = _make_job_info(JobStatus.undefined)

        response = self._post_upload("guard-plugundef", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("undefined", response.json["message"])

    def test_noop_skips_guard_for_fslink(self):
        """Upload guard does not apply for fslink (upload is a no-op)."""
        self.app.config["STORAGE_ENV"] = "fslink"

        data = {"jid": "guard-fslink", "job_output_path": "foo/output"}
        with self.app.test_request_context():
            url = url_for("api.uploadjoblist")
        response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["compute"]["message"], "uploadSkipped")


class TestDeleteJobSiblingGuard(NewResourcesTestBase):
    """Safeguard: a delete job needs that no sibling job is still active.

    The siblings are the copy, plugin and upload jobs. One that is missing, finished or
    undefined lets the delete job through.
    """

    def _post_delete(self, job_id, mgr_setup):
        # Ensure key dir exists (delete skips if missing)
        key_dir = os.path.join(self.tmpdir, "key-" + job_id)
        os.makedirs(key_dir, exist_ok=True)

        data = {"jid": job_id}

        with self.app.test_request_context():
            url = url_for("api.deletejoblist")

        with mock.patch("pfcon.base_resources.DockerManager") as MockMgr:
            mgr = MockMgr.return_value
            mgr_setup(mgr)
            response = self.client.post(url, data=data, headers=self.headers)
        return response

    def test_rejected_when_copy_running(self):
        """409 when copy job is still running."""

        def setup(mgr):
            mgr.get_job.return_value = "mock_copy"
            mgr.get_job_info.return_value = _make_job_info(JobStatus.started)

        response = self._post_delete("guard-delcopy", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("copy", response.json["message"])
        self.assertIn("started", response.json["message"])

    def test_rejected_when_copy_not_started(self):
        """409 when copy job hasn't started yet."""

        def setup(mgr):
            mgr.get_job.return_value = "mock_copy"
            mgr.get_job_info.return_value = _make_job_info(JobStatus.notStarted)

        response = self._post_delete("guard-delcopyns", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("copy", response.json["message"])
        self.assertIn("notStarted", response.json["message"])

    def test_rejected_when_plugin_running(self):
        """409 when plugin job is still running."""
        not_found = ManagerException("not found", status_code=404)

        def setup(mgr):
            mgr.get_job.side_effect = [
                not_found,  # copy guard: not found → pass
                "mock_plugin",  # plugin guard
            ]
            mgr.get_job_info.return_value = _make_job_info(JobStatus.started)

        response = self._post_delete("guard-delplug", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("plugin", response.json["message"])

    def test_rejected_when_plugin_not_started(self):
        """409 when plugin job hasn't started yet."""
        not_found = ManagerException("not found", status_code=404)

        def setup(mgr):
            mgr.get_job.side_effect = [
                not_found,  # copy guard: not found → pass
                "mock_plugin",  # plugin guard
            ]
            mgr.get_job_info.return_value = _make_job_info(JobStatus.notStarted)

        response = self._post_delete("guard-delplugns", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("plugin", response.json["message"])

    def test_rejected_when_upload_running(self):
        """409 when upload job is still running."""
        not_found = ManagerException("not found", status_code=404)

        def setup(mgr):
            mgr.get_job.side_effect = [
                not_found,  # copy guard: not found → pass
                not_found,  # plugin guard: not found → pass
                "mock_upload",  # upload guard
            ]
            mgr.get_job_info.return_value = _make_job_info(JobStatus.started)

        response = self._post_delete("guard-delupload", setup)
        self.assertEqual(response.status_code, 409)
        self.assertIn("upload", response.json["message"])

    def test_allowed_when_all_siblings_terminal(self):
        """201 when all sibling jobs are in terminal states."""
        not_found = ManagerException("not found", status_code=404)
        del_info = _make_job_info(JobStatus.notStarted)

        def setup(mgr):
            mgr.get_job.side_effect = [
                "mock_copy",  # copy guard: finishedSuccessfully
                "mock_plugin",  # plugin guard: finishedWithError
                "mock_upload",  # upload guard: undefined
                not_found,  # idempotency: not found
            ]
            mgr.get_job_info.side_effect = [
                _make_job_info(JobStatus.finishedSuccessfully),
                _make_job_info(JobStatus.finishedWithError),
                _make_job_info(JobStatus.undefined),
                del_info,  # schedule response
            ]
            mgr.schedule_job.return_value = "mock_del_job"

        response = self._post_delete("guard-delok", setup)
        self.assertEqual(response.status_code, 201)

    def test_allowed_when_no_sibling_jobs(self):
        """201 when no sibling jobs exist at all."""
        not_found = ManagerException("not found", status_code=404)
        del_info = _make_job_info(JobStatus.notStarted)

        def setup(mgr):
            mgr.get_job.side_effect = [
                not_found,  # copy guard
                not_found,  # plugin guard
                not_found,  # upload guard
                not_found,  # idempotency
            ]
            mgr.schedule_job.return_value = "mock_del_job"
            mgr.get_job_info.return_value = del_info

        response = self._post_delete("guard-delnone", setup)
        self.assertEqual(response.status_code, 201)

    def test_noop_skips_guard_when_no_key_dir(self):
        """Delete skips all guards if key directory doesn't exist."""
        job_id = "guard-nodir"
        # Do NOT create key dir

        data = {"jid": job_id}
        with self.app.test_request_context():
            url = url_for("api.deletejoblist")

        response = self.client.post(url, data=data, headers=self.headers)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["compute"]["message"], "deleteSkipped")


# ---------------------------------------------------------------------------
# Tests of the routes on a KubernetesManager
# ---------------------------------------------------------------------------


class KubernetesResourcesTestBase(TestCase):
    """Base class for tests of the routes on Kubernetes, with a mocked API client."""

    def setUp(self):
        from datetime import datetime
        from kubernetes import client as k_client
        from kubernetes.client.rest import ApiException

        self._k_client = k_client
        self._ApiException = ApiException
        self._datetime = datetime

        logging.disable(logging.WARNING)
        self.tmpdir = tempfile.mkdtemp()

        # Patch kubernetes API for the lifetime of the test so importing
        # KubernetesManager and instantiating it does not require a cluster.
        patch_targets = (
            "pfcon.compute.kubernetesmgr.k_config.load_incluster_config",
            "pfcon.compute.kubernetesmgr.k_client.CoreV1Api",
            "pfcon.compute.kubernetesmgr.k_client.BatchV1Api",
        )
        self._k_patches = [mock.patch(t) for t in patch_targets]
        (self._mock_k_config, self._mock_core_api, self._mock_batch_api) = [
            p.start() for p in self._k_patches
        ]
        for p in self._k_patches:
            self.addCleanup(p.stop)

        env_patch = {
            "APPLICATION_MODE": "dev",
            "CONTAINER_ENV": "kubernetes",
            "COMPUTE_VOLUME_TYPE": "kubernetes_pvc",
            "VOLUME_NAME": "storebase-pvc",
            "JOB_NAMESPACE": "test-ns",
            "STOREBASE_MOUNT": self.tmpdir,
        }
        with mock.patch.dict(os.environ, env_patch):
            self.app = create_app(
                {
                    "PFCON_INNETWORK": True,
                    "STORAGE_ENV": "fslink",
                    "PFCON_OP_IMAGE": "ghcr.io/fnndsc/pfconopjob:test",
                }
            )

        self.client = self.app.test_client()
        with self.app.test_request_context():
            url = url_for("api.auth")
            creds = {
                "pfcon_user": self.app.config.get("PFCON_USER"),
                "pfcon_password": self.app.config.get("PFCON_PASSWORD"),
            }
            r = self.client.post(
                url, data=json.dumps(creds), content_type="application/json"
            )
            self.headers = {"Authorization": "Bearer " + r.json["token"]}

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        logging.disable(logging.NOTSET)

    def _finished_v1job(self, name):
        """Build a real V1Job, finished successfully."""
        return self._v1job(
            name, "Complete", succeeded=1, completion_time=self._datetime.now()
        )

    def _ending_v1job(self, name):
        """Build a plugin's V1Job: its pod was deleted, its container still runs."""
        return self._v1job(name, "FailureTarget", failed=1, terminating=1)

    def _v1job(self, name, condition=None, **status):
        """Build a real V1Job with one condition and the given fields of its status.

        get_job_info() then reads its status with no further mocking.
        """
        return self._k_client.V1Job(
            metadata=self._k_client.V1ObjectMeta(name=name),
            spec=self._k_client.V1JobSpec(
                template=self._k_client.V1PodTemplateSpec(
                    spec=self._k_client.V1PodSpec(
                        restart_policy="Never",
                        containers=[
                            self._k_client.V1Container(
                                name=name, image="img", command=["cmd"]
                            )
                        ],
                    ),
                ),
            ),
            status=self._k_client.V1JobStatus(
                conditions=condition
                and [self._k_client.V1JobCondition(type=condition, status="True")],
                **status,
            ),
        )

    def _setup_batch_api(self, read_side_effect):
        """Make every KubernetesManager() share one mock of the patched BatchV1Api.

        read_side_effect drives read_namespaced_job, the get_job() call.
        create_namespaced_job echoes back the V1Job body, so that a test can inspect
        what was submitted.
        """
        batch_client = mock.MagicMock()
        batch_client.read_namespaced_job.side_effect = read_side_effect

        # The echoed V1Job gets a default V1JobStatus: the get_job_info() call of
        # _schedule_job reads job.status.* next.
        k_client = self._k_client

        def _create(body, namespace):
            body.status = k_client.V1JobStatus()
            return body

        batch_client.create_namespaced_job.side_effect = _create
        self._mock_batch_api.return_value = batch_client

        core_client = mock.MagicMock()
        core_client.list_namespaced_pod.return_value = mock.MagicMock(items=[])
        self._mock_core_api.return_value = core_client

        return batch_client

    def _cluster_with(self, *jobs, looks=0):
        """Make the API server hold these jobs, each under its own name.

        It keeps a removed job for as many more ``looks``, as if its pods were ending,
        and refuses another job of that name meanwhile.
        """
        by_name = {job.metadata.name: copy.deepcopy(job) for job in jobs}
        looks_left = dict.fromkeys(by_name, looks)

        def read(name, namespace):
            job = by_name.get(name)
            if job and job.metadata.deletion_timestamp:
                looks_left[name] -= 1
                if looks_left[name] < 0:
                    del by_name[name]
            if name not in by_name:
                raise self._ApiException(status=404, reason="Not Found")
            return job

        def delete(name, body, namespace):
            by_name[name].metadata.deletion_timestamp = self._datetime.now()

        batch_client = self._setup_batch_api(read)
        echo = batch_client.create_namespaced_job.side_effect

        def create(body, namespace):
            if body.metadata.name in by_name:
                raise self._ApiException(status=409, reason="object is being deleted")
            by_name[body.metadata.name] = created = echo(body, namespace)
            looks_left[body.metadata.name] = looks
            return created

        batch_client.create_namespaced_job.side_effect = create
        batch_client.delete_namespaced_job.side_effect = delete
        return batch_client

    def _captured_v1job(self, batch_client):
        return batch_client.create_namespaced_job.call_args.kwargs["body"]

    def _mount_by_path(self, v1job, path):
        for m in v1job.spec.template.spec.containers[0].volume_mounts:
            if m.mount_path == path:
                return m
        return None

    def _post(self, endpoint, data):
        with self.app.test_request_context():
            url = url_for(endpoint)
        return self.client.post(url, data=data, headers=self.headers)


class TestKubernetesPvcSubPathE2E(KubernetesResourcesTestBase):
    """End-to-end regression tests for FNNDSC/pfcon#162.

    They exercise the full path: REST POST -> resources.py -> base_resources.py ->
    KubernetesManager.create_job. The V1Job submitted to the cluster must have
    V1VolumeMount.sub_path = 'key-<jid>' on the output mount.

    The unit tests in tests/compute/test_kubernetesmgr.py cover the manager alone, with
    a hand-built mounts_dict. They miss a regression where the API layer does not fill
    in outputdir_source.
    """

    def test_copy_job_kubernetes_pvc_sub_path(self):
        """Fslink + kubernetes_pvc copy job: the output mount's sub_path is key-<jid>.

        The input mount must mount the PVC root (sub_path=None).
        """
        not_found = self._ApiException(status=404, reason="Not Found")
        batch_client = self._setup_batch_api([not_found])  # idempotency check

        job_id = "k8s-copy-1"
        data = {
            "jid": job_id,
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
        }
        with self.app.test_request_context():
            url = url_for("api.copyjoblist")
        response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        v1job = self._captured_v1job(batch_client)

        out = self._mount_by_path(v1job, "/share/outgoing")
        self.assertIsNotNone(out)
        self.assertEqual(
            out.sub_path,
            "key-" + job_id,
            "copy worker output mount must have sub_path=key-<jid>",
        )
        self.assertEqual(out.name, "storebase")

        in_ = self._mount_by_path(v1job, "/share/incoming")
        self.assertIsNotNone(in_, "fslink copy needs an input mount")
        self.assertIsNone(in_.sub_path, "fslink copy input mount must be PVC root")

    def test_delete_job_kubernetes_pvc_sub_path(self):
        """Delete job: the output mount's sub_path is key-<jid>, and no input mount."""
        not_found = self._ApiException(status=404, reason="Not Found")
        # 4 read_namespaced_job calls: copy/plugin/upload sibling guards,
        # then idempotency. All return 404.
        batch_client = self._setup_batch_api([not_found] * 4)

        job_id = "k8s-del-1"
        # Delete is skipped if key dir doesn't exist
        os.makedirs(
            os.path.join(self.tmpdir, "key-" + job_id, "incoming"), exist_ok=True
        )

        data = {"jid": job_id}
        with self.app.test_request_context():
            url = url_for("api.deletejoblist")
        response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        v1job = self._captured_v1job(batch_client)

        out = self._mount_by_path(v1job, "/share/outgoing")
        self.assertIsNotNone(out)
        self.assertEqual(out.sub_path, "key-" + job_id)
        self.assertIsNone(
            self._mount_by_path(v1job, "/share/incoming"),
            "delete worker must not have an input mount",
        )

    def test_upload_job_kubernetes_pvc_sub_path(self):
        """Swift + kubernetes_pvc upload job: sub_path=key-<jid>, and no input mount."""
        # Swap to swift for this test (upload is a no-op for fslink).
        self.app.config["STORAGE_ENV"] = "swift"
        self.app.config["SWIFT_CONNECTION_PARAMS"] = {
            "user": "u",
            "key": "k",
            "authurl": "http://swift:8080/auth/v1.0",
        }
        self.app.config["SWIFT_CONTAINER_NAME"] = "users"

        try:
            not_found = self._ApiException(status=404, reason="Not Found")
            job_id = "k8s-upload-1"
            # upload first reads the plugin job (must exist + finished),
            # then reads the upload job for idempotency (404 = schedule fresh).
            batch_client = self._setup_batch_api(
                [
                    self._finished_v1job(job_id),
                    not_found,
                ]
            )

            os.makedirs(os.path.join(self.tmpdir, "key-" + job_id), exist_ok=True)

            data = {"jid": job_id, "job_output_path": "foo/output"}
            with self.app.test_request_context():
                url = url_for("api.uploadjoblist")
            response = self.client.post(url, data=data, headers=self.headers)

            self.assertEqual(response.status_code, 201)
            v1job = self._captured_v1job(batch_client)

            out = self._mount_by_path(v1job, "/share/outgoing")
            self.assertIsNotNone(out)
            self.assertEqual(out.sub_path, "key-" + job_id)
            self.assertIsNone(
                self._mount_by_path(v1job, "/share/incoming"),
                "upload worker must not have an input mount",
            )
        finally:
            self.app.config["STORAGE_ENV"] = "fslink"

    def test_plugin_job_kubernetes_pvc_sub_path(self):
        """Fslink plugin job: its input mount is key-<jid>/incoming.

        The output mount must point to the user-supplied output_dir.
        """
        not_found = self._ApiException(status=404, reason="Not Found")
        job_id = "k8s-plugin-1"
        # plugin POST reads: idempotency (404), then the copy guard
        # (must exist + finished).
        batch_client = self._setup_batch_api(
            [
                not_found,
                self._finished_v1job(job_id + "-copy"),
            ]
        )

        # Pretend the copy already ran
        os.makedirs(
            os.path.join(self.tmpdir, "key-" + job_id, "incoming"), exist_ok=True
        )

        data = {
            "jid": job_id,
            "entrypoint": ["python3", "/usr/local/bin/simplefsapp"],
            "args": ["--dir", "/share/incoming"],
            "auid": "cube",
            "number_of_workers": "1",
            "cpu_limit": "1000",
            "memory_limit": "200",
            "gpu_limit": "0",
            "image": "fnndsc/pl-simplefsapp",
            "type": "fs",
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
        }
        with self.app.test_request_context():
            url = url_for("api.pluginjoblist")
        response = self.client.post(url, data=data, headers=self.headers)

        self.assertEqual(response.status_code, 201)
        v1job = self._captured_v1job(batch_client)

        in_ = self._mount_by_path(v1job, "/share/incoming")
        self.assertIsNotNone(in_)
        self.assertEqual(in_.sub_path, "key-" + job_id + "/incoming")

        out = self._mount_by_path(v1job, "/share/outgoing")
        self.assertIsNotNone(out)
        self.assertEqual(out.sub_path, "home/foo/feed/output")


class TestKubernetesEndingJob(KubernetesResourcesTestBase):
    """Tests of the routes while Kubernetes ends a job's pod (#185)."""

    def test_a_job_posted_again_while_it_ends_is_not_replaced(self):
        """A second container would write to the folder of the first one."""
        data = {
            "jid": "k8s-end-1",
            "input_dirs": ["home/foo/feed/input"],
            "output_dir": "home/foo/feed/output",
        }
        # a restartable job has no condition while its pod ends, nor between two pods
        cases = {
            "its evicted pod is ending": {"terminating": 1},
            "its pod was killed, and the next one waits": {"failed": 1},
            "its deadline has passed": {"condition": "FailureTarget", "failed": 1},
        }
        for name, status in cases.items():
            with self.subTest(name):
                batch_client = self._cluster_with(
                    self._v1job("k8s-end-1-copy", **status)
                )
                response = self._post("api.copyjoblist", data)

                self.assertEqual(response.status_code, 201)
                self.assertEqual(response.json["compute"]["status"], "started")
                batch_client.delete_namespaced_job.assert_not_called()
                batch_client.create_namespaced_job.assert_not_called()

    def test_no_upload_or_delete_job_starts_while_the_plugin_job_ends(self):
        """The plugin's container may still write to the job's folder."""
        job_id = "k8s-end-2"
        os.makedirs(os.path.join(self.tmpdir, "key-" + job_id))
        cases = (
            ("api.deletejoblist", {}),
            ("api.uploadjoblist", {"job_output_path": "foo/output"}),
        )
        for endpoint, data in cases:
            with (
                self.subTest(endpoint),
                mock.patch.dict(self.app.config, {"STORAGE_ENV": "swift"}),
            ):
                batch_client = self._cluster_with(self._ending_v1job(job_id))
                response = self._post(endpoint, {"jid": job_id, **data})

                self.assertEqual(response.status_code, 409, response.json)
                self.assertIn("plugin job", response.json["message"].lower())
                self.assertIn("status: started", response.json["message"])
                batch_client.create_namespaced_job.assert_not_called()


class TestKubernetesRemovedJob(KubernetesResourcesTestBase):
    """Tests of the routes while the pods of a removed job end (#196).

    Its Job can still run, or have ended before its removal. Before 1.31, it can have
    the condition Failed while its container runs.
    """

    JOB_ID = "k8s-gone-1"
    COPY = {
        "jid": JOB_ID,
        "input_dirs": ["home/foo/feed/input"],
        "output_dir": "home/foo/feed/output",
    }
    STATUSES = {
        "running": {"active": 1},
        "finished": {"condition": "Complete", "succeeded": 1},
        "failed": {"condition": "Failed", "failed": 1, "terminating": 1},
    }

    def setUp(self):
        super().setUp()
        patcher = mock.patch("pfcon.compute.kubernetesmgr.REMOVAL_POLL", 0)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.key_dir = os.path.join(self.tmpdir, "key-" + self.JOB_ID)

    def _removed_v1job(self, name, **status):
        job = self._v1job(name, **status)
        job.metadata.deletion_timestamp = self._datetime.now()
        return job

    def _request(self, method, endpoint):
        with self.app.test_request_context():
            url = url_for(endpoint, job_id=self.JOB_ID)
        return self.client.open(url, method=method, headers=self.headers)

    def test_a_job_posted_again_starts_once_the_removed_one_is_gone(self):
        for name, status in self.STATUSES.items():
            with self.subTest(name):
                removed = self._removed_v1job(self.JOB_ID + "-copy", **status)
                batch_client = self._cluster_with(removed, looks=5)
                response = self._post("api.copyjoblist", self.COPY)

                self.assertEqual(response.status_code, 201, response.data)
                self.assertEqual(response.json["compute"]["status"], "started")
                batch_client.create_namespaced_job.assert_called_once()
                batch_client.delete_namespaced_job.assert_not_called()

    def test_a_failed_job_posted_again_is_replaced_once_it_is_gone(self):
        failed = self._v1job(self.JOB_ID + "-copy", "Failed", failed=1)
        batch_client = self._cluster_with(failed, looks=5)
        response = self._post("api.copyjoblist", self.COPY)

        self.assertEqual(response.status_code, 201, response.data)
        batch_client.delete_namespaced_job.assert_called_once()
        batch_client.create_namespaced_job.assert_called_once()

    def test_a_job_posted_again_is_refused_while_the_removed_one_stays(self):
        """Its container may run on for 30 seconds: the client posts again later."""
        os.makedirs(self.key_dir)
        ended = self._finished_v1job
        cases = {
            "copy": (self.COPY, []),
            "plugin": (TestKubernetesJobsByKind.PLUGIN, [ended(self.JOB_ID + "-copy")]),
            "upload": ({"job_output_path": "home/foo/out"}, [ended(self.JOB_ID)]),
            "delete": ({}, [ended(self.JOB_ID)]),
        }
        settings = mock.patch.dict(self.app.config, TestKubernetesJobsByKind.S3)
        timeout = mock.patch("pfcon.compute.kubernetesmgr.REMOVAL_TIMEOUT", 0)
        for step, (data, siblings) in cases.items():
            with self.subTest(step), settings, timeout:
                name = self.JOB_ID if step == "plugin" else f"{self.JOB_ID}-{step}"
                removed = self._removed_v1job(name, active=1)
                batch_client = self._cluster_with(removed, *siblings, looks=10**9)
                response = self._post(
                    f"api.{step}joblist", {**data, "jid": self.JOB_ID}
                )

                self.assertEqual(response.status_code, 409, response.data)
                self.assertIn(f"The job {name} was removed", response.json["message"])
                batch_client.create_namespaced_job.assert_not_called()
                # the container that still runs may read its parameters, or delete them
                self.assertEqual(os.listdir(self.key_dir), [])

    def test_a_removed_job_is_missing_for_a_status_request(self):
        """It may never read as finished, and a client would wait for that."""
        for name, status in self.STATUSES.items():
            for step in ("copy", "plugin", "upload", "delete"):
                with self.subTest(name, step=step):
                    job_name = (
                        self.JOB_ID if step == "plugin" else f"{self.JOB_ID}-{step}"
                    )
                    self._cluster_with(self._removed_v1job(job_name, **status), looks=9)
                    response = self._request("GET", f"api.{step}job")
                    self.assertEqual(response.status_code, 404, response.data)
                    self.assertIn("was removed", response.json["message"])

    def test_a_job_can_be_removed_twice(self):
        running = self._v1job(self.JOB_ID, active=1)
        batch_client = self._cluster_with(running, looks=9)
        for _ in range(2):
            response = self._request("DELETE", "api.pluginjob")
            self.assertEqual(response.status_code, 204)
        self.assertEqual(batch_client.delete_namespaced_job.call_count, 2)

    def test_no_other_step_starts_while_a_removed_plugin_still_writes(self):
        os.makedirs(self.key_dir)
        settings = mock.patch.dict(self.app.config, TestKubernetesJobsByKind.S3)
        steps = {"upload": {"job_output_path": "home/foo/out"}, "delete": {}}
        for name in ("running", "failed"):
            for step, data in steps.items():
                with self.subTest(name, step=step), settings:
                    removed = self._removed_v1job(self.JOB_ID, **self.STATUSES[name])
                    batch_client = self._cluster_with(removed, looks=9)
                    response = self._post(
                        f"api.{step}joblist", {**data, "jid": self.JOB_ID}
                    )
                    self.assertEqual(response.status_code, 409, response.data)
                    self.assertIn("status: started", response.json["message"])
                    batch_client.create_namespaced_job.assert_not_called()

    def test_a_delete_job_starts_once_the_removed_plugin_is_gone(self):
        os.makedirs(self.key_dir)
        self._cluster_with(self._removed_v1job(self.JOB_ID, active=1), looks=1)
        for expected in (409, 201):
            response = self._post("api.deletejoblist", {"jid": self.JOB_ID})
            self.assertEqual(response.status_code, expected, response.data)

    def test_a_zipped_input_is_not_unpacked_while_the_removed_plugin_stays(self):
        """Its container may still read the input of the earlier POST."""
        os.makedirs(self.key_dir)
        data_file = io.BytesIO()
        with zipfile.ZipFile(data_file, "w") as job_zip:
            job_zip.writestr("a.txt", "new")
        data_file.seek(0)
        self._cluster_with(self._removed_v1job(self.JOB_ID, active=1), looks=10**9)
        settings = {"PFCON_INNETWORK": False, "STORAGE_ENV": "zipfile"}
        data = {
            **TestKubernetesJobsByKind.PLUGIN,
            "jid": self.JOB_ID,
            "data_file": (data_file, "in.zip"),
        }
        with (
            mock.patch.dict(self.app.config, settings),
            mock.patch("pfcon.compute.kubernetesmgr.REMOVAL_TIMEOUT", 0),
        ):
            response = self._post("api.pluginjoblist", data)

        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(os.listdir(self.key_dir), [])

    def test_a_refusal_is_logged_with_the_job(self):
        """An operator then sees which container does not end."""
        logging.disable(logging.NOTSET)
        self._cluster_with(
            self._removed_v1job(self.JOB_ID + "-copy", active=1), looks=10**9
        )
        with (
            mock.patch("pfcon.compute.kubernetesmgr.REMOVAL_TIMEOUT", 0),
            self.assertLogs("pfcon", "WARNING") as logs,
        ):
            self._post("api.copyjoblist", self.COPY)
        (line,) = logs.output
        self.assertIn(f"The job {self.JOB_ID}-copy was removed, but its", line)

    def test_a_post_leaves_the_folder_of_a_job_that_another_one_has_started(self):
        """Both waited for the removed job, and the other one has made the new job."""
        removed = self._removed_v1job(self.JOB_ID + "-copy", active=1)
        new = self._v1job(self.JOB_ID + "-copy", active=1)
        removed.metadata.uid, new.metadata.uid = "old", "new"
        batch_client = self._setup_batch_api([removed, removed, new])
        os.makedirs(self.key_dir)
        params_file = os.path.join(self.key_dir, "job_params.json")
        with open(params_file, "w") as f:
            f.write("those of the new job")

        response = self._post("api.copyjoblist", self.COPY)

        self.assertEqual(response.status_code, 409, response.data)
        self.assertIn("Another request", response.json["message"])
        batch_client.create_namespaced_job.assert_not_called()
        with open(params_file) as f:
            self.assertEqual(f.read(), "those of the new job")


class TestKubernetesJobsByKind(KubernetesResourcesTestBase):
    """Tests of what tells a copy, upload or delete job from a plugin job (#185)."""

    PLUGIN = {
        "entrypoint": ["python3"],
        "args": ["--password", "s3cr3t"],
        "auid": "cube",
        "number_of_workers": "1",
        "cpu_limit": "1000",
        "memory_limit": "200",
        "gpu_limit": "0",
        "image": "fnndsc/pl-simplefsapp",
        "type": "fs",
        "input_dirs": ["home/foo/in"],
        "output_dir": "home/foo/out",
        "env": ["CHRIS_USER_TOKEN=s3cr3t"],
    }
    S3 = {
        "STORAGE_ENV": "s3",
        "S3_BUCKET_NAME": "users",
        "S3_CONNECTION_PARAMS": {
            "endpoint_url": "http://s3:9000",
            "access_key": "a",
            "secret_key": "s3cr3t",
            "region_name": "us-east-1",
        },
    }

    def setUp(self):
        super().setUp()
        settings = {**self.S3, "CONTAINER_USER": "1234:5678"}
        patcher = mock.patch.dict(self.app.config, settings)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.job_id = "k8s-kind-1"
        os.makedirs(os.path.join(self.tmpdir, "key-" + self.job_id))

    def _schedule(self, kind):
        """Post a job of the given kind, and return the V1Job that pfcon submits."""
        return self._captured_v1job(self._post_kind(kind))

    def _post_kind(self, kind, *there):
        """Post a job of the given kind to a cluster that has these jobs already."""
        folders = {"input_dirs": ["home/foo/in"], "output_dir": "home/foo/out"}
        data, siblings = {
            "copy": (folders, []),
            "plugin": (self.PLUGIN, [self._finished_v1job(self.job_id + "-copy")]),
            "upload": (
                {"job_output_path": "home/foo/out"},
                [self._finished_v1job(self.job_id)],
            ),
            "delete": ({}, [self._finished_v1job(self.job_id)]),
        }[kind]
        batch_client = self._cluster_with(*siblings, *there)
        response = self._post(f"api.{kind}joblist", {"jid": self.job_id, **data})
        self.assertEqual(response.status_code, 201, response.data)
        return batch_client

    def test_which_jobs_kubernetes_starts_again_and_their_user(self):
        """A plugin may not be able to run twice on the same output folder."""
        pfcon, plugin = (os.getuid(), os.getgid()), (1234, 5678)
        cases = (
            ("copy", 3, pfcon),
            ("upload", 3, pfcon),
            ("delete", 3, pfcon),
            ("plugin", 0, plugin),
        )
        for kind, restarts, user in cases:
            with self.subTest(kind):
                spec = self._schedule(kind).spec
                (container,) = spec.template.spec.containers
                context = container.security_context
                self.assertEqual(spec.backoff_limit, restarts)
                self.assertEqual(spec.pod_failure_policy is not None, restarts > 0)
                self.assertEqual((context.run_as_user, context.run_as_group), user)

    def test_no_secret_of_a_job_is_logged(self):
        """Neither its environment nor a plugin's arguments, at any request."""
        logging.disable(logging.NOTSET)
        for kind in ("copy", "plugin", "upload"):
            with self.subTest(kind), self.assertLogs("pfcon", "DEBUG") as logs:
                job = self._schedule(kind)
                self.assertIn("s3cr3t", str(job.spec.template.spec.containers[0]))
                self._cluster_with(job)
                with self.app.test_request_context():
                    url = url_for(f"api.{kind}job", job_id=self.job_id)
                response = self.client.get(url, headers=self.headers)
                self.assertEqual(response.json["compute"]["status"], "started")
                self._post_kind(kind, job)
                # the same job, once it has failed: it is replaced, then removed
                job.status = self._v1job("", "Failed", failed=1).status
                self._post_kind(kind, job)
                response = self.client.delete(url, headers=self.headers)
                self.assertEqual(response.status_code, 204)
                output = "\n".join(logs.output)
                self.assertNotIn("s3cr3t", output)
                for line in (
                    "started (waiting for its pods",
                    "Removed failed job",
                    "Successfully removed job",
                ):
                    self.assertIn(line, output)


class TestJobLookup(NewResourcesTestBase):
    """Tests of what the routes do with a job that is there, or may be."""

    FOLDERS = {"input_dirs": ["home/foo/in"], "output_dir": "home/foo/out"}
    KINDS = ("copy", "plugin", "upload", "delete")

    def setUp(self):
        super().setUp()
        self._use_storage_service("swift")
        os.makedirs(os.path.join(self.tmpdir, "key-jid-1"))
        patcher = mock.patch("pfcon.base_resources.DockerManager")
        self.mgr = patcher.start().return_value
        self.addCleanup(patcher.stop)

    def _post(self, kind):
        data = {
            "copy": self.FOLDERS,
            "plugin": TestPluginJobCopyGuard._plugin_data,
            "upload": {"job_output_path": "home/foo/out"},
            "delete": {},
        }[kind]
        with self.app.test_request_context():
            url = url_for(f"api.{kind}joblist")
        return self.client.post(
            url, data={"jid": "jid-1", **data}, headers=self.headers
        )

    def _url(self, kind):
        with self.app.test_request_context():
            return url_for(f"api.{kind}job", job_id="jid-1")

    def _get(self, kind):
        return self.client.get(self._url(kind), headers=self.headers)

    def _delete(self, kind):
        return self.client.delete(self._url(kind), headers=self.headers)

    def test_a_job_that_may_run_is_not_taken_for_a_missing_one(self):
        """Only a 404 says that a job is not there."""
        for status in (401, 403, 429, 503):
            self.mgr.get_job.side_effect = ManagerException("why", status_code=status)
            for request in (self._post, self._get, self._delete):
                for kind in self.KINDS:
                    with self.subTest(request.__name__, kind=kind, status=status):
                        response = request(kind)
                        self.assertEqual(response.status_code, status, response.data)
                        self.assertEqual(response.json["message"], "why")
        self.mgr.schedule_job.assert_not_called()
        self.mgr.remove_job.assert_not_called()

    def test_a_missing_job(self):
        logging.disable(logging.NOTSET)
        self.mgr.get_job.side_effect = ManagerException("no such job", status_code=404)
        for kind in self.KINDS:
            # clients often ask for one: the log would fill with them
            with self.subTest(kind), self.assertNoLogs("pfcon", "WARNING"):
                self.assertEqual(self._get(kind).status_code, 404)
                self.assertEqual(self._delete(kind).status_code, 204)
        self.mgr.remove_job.assert_not_called()

    def test_jobs_are_kept_when_the_settings_say_so(self):
        with mock.patch.dict(self.app.config, {"REMOVE_JOBS": False}):
            self.assertEqual(self._delete("plugin").status_code, 204)
        self.mgr.remove_job.assert_not_called()

    def test_an_error_of_the_cluster_is_logged_once(self):
        """An operator learns from it, for example, that pfcon lacks a right."""
        logging.disable(logging.NOTSET)
        for status in (403, 503):
            failure = ManagerException("forbidden", status_code=status)
            self.mgr.remove_job.side_effect = failure
            with self.subTest(status), self.assertLogs("pfcon", "WARNING") as logs:
                self.assertEqual(self._delete("copy").status_code, status)
                (line,) = logs.output
                self.assertIn("DELETE /api/v1/copyjobs/jid-1/ failed: forbidden", line)

    def test_a_job_whose_info_cannot_be_read_is_not_missing(self):
        def only_the_plugin_job(name):
            if name != "jid-1":
                raise ManagerException("no such job", status_code=404)
            return "the plugin job"

        self.mgr.get_job.side_effect = only_the_plugin_job
        self.mgr.get_job_info.side_effect = ManagerException("no pod spec")
        self.assertEqual(self._post("delete").status_code, 500)
        self.mgr.schedule_job.assert_not_called()

    def test_a_failed_job_that_cannot_be_removed_is_not_replaced(self):
        self.mgr.get_job_info.return_value = _make_job_info(JobStatus.finishedWithError)
        self.mgr.remove_job.side_effect = ManagerException("not it", status_code=409)
        response = self._post("copy")
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.json["message"], "not it")
        self.mgr.schedule_job.assert_not_called()

    def test_a_job_that_the_cluster_refuses(self):
        self.mgr.get_job.side_effect = ManagerException("no such job", status_code=404)
        self.mgr.schedule_job.side_effect = ManagerException("quota", status_code=403)
        with mock.patch("pfcon.base_resources.get_pfcon_networks", return_value=[]):
            response = self._post("copy")
        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(response.json["message"], "quota")

    def test_every_job_posted_again_answers_with_the_clients_jid(self):
        self.mgr.get_job_info.return_value = _make_job_info(
            JobStatus.finishedSuccessfully
        )
        self.mgr.get_job_logs.return_value = ""
        for kind in self.KINDS:
            with self.subTest(kind):
                self.assertEqual(self._post(kind).json["compute"]["jid"], "jid-1")

    def test_a_job_posted_again_answers_with_the_one_that_is_there(self):
        self.mgr.get_job_logs.return_value = "its \x00 log"
        for status in (
            JobStatus.notStarted,
            JobStatus.started,
            JobStatus.finishedSuccessfully,
        ):
            with self.subTest(status):
                self.mgr.get_job_info.return_value = _make_job_info(
                    status, "why", "img", "cmd", "2026-12-18"
                )
                there = {
                    "jid": "jid-1",
                    "image": "img",
                    "cmd": "cmd",
                    "status": status.value,
                    "message": "why",
                    "timestamp": "2026-12-18",
                    # PostgreSQL would refuse the NUL
                    "logs": "its \ufffd log",
                }
                self.assertEqual(self._post("copy").json, {"compute": there})
                self.assertEqual(self._get("copy").json, {"compute": there})
                self.mgr.get_job_logs.assert_called_with(
                    self.mgr.get_job.return_value, self.app.config["JOB_LOGS_TAIL"]
                )
        self.mgr.remove_job.assert_not_called()
        self.mgr.schedule_job.assert_not_called()

    def test_an_upload_follows_a_failed_plugin_job_too(self):
        missing = ManagerException("no such job", status_code=404)
        self.mgr.get_job.side_effect = ["the plugin job", missing]
        self.mgr.get_job_info.side_effect = [
            _make_job_info(JobStatus.finishedWithError),
            _make_job_info(JobStatus.notStarted),
        ]
        with mock.patch("pfcon.base_resources.get_pfcon_networks", return_value=[]):
            self.assertEqual(self._post("upload").status_code, 201)
        self.mgr.schedule_job.assert_called_once()

    def test_a_request_makes_one_manager(self):
        """Each asks the engine for its version, and opens connections of its own."""
        with mock.patch("pfcon.base_resources.DockerManager") as made:
            made.return_value.get_job_info.return_value = _make_job_info(
                JobStatus.finishedSuccessfully
            )
            made.return_value.get_job_logs.return_value = ""
            self._post("delete")
            made.assert_called_once()


class TestRefusedToken(NewResourcesTestBase):
    """Tests of the log of a request whose token pfcon refuses."""

    def test_the_token_is_not_logged(self):
        logging.disable(logging.NOTSET)
        past = datetime.now(UTC) - timedelta(days=1)
        key = self.app.config["SECRET_KEY"]
        cases = {
            "Expired": jwt.encode({"exp": past}, key, algorithm="HS256"),
            "Invalid": jwt.encode({}, "another key" * 4, algorithm="HS256"),
        }
        with self.app.test_request_context():
            url = url_for("api.copyjoblist")
        with self.assertNoLogs("pfcon", "DEBUG"):
            headers = {"Authorization": "a token without Bearer"}
            self.assertEqual(self.client.get(url, headers=headers).status_code, 401)
        for reason, token in cases.items():
            with self.subTest(reason), self.assertLogs("pfcon", "DEBUG") as logs:
                headers = {"Authorization": "Bearer " + token}
                response = self.client.get(url, headers=headers)
                self.assertEqual(response.status_code, 401)
                self.assertIn(reason, response.json["message"])
                self.assertNotIn(token, "\n".join(logs.output))


class TestConfigValidation(TestCase):
    """Config validation tests."""

    def setUp(self):
        logging.disable(logging.WARNING)
        self.tmpdir = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        logging.disable(logging.NOTSET)

    def _create_app(self, env):
        env_patch = {
            "APPLICATION_MODE": "dev",
            "STOREBASE_MOUNT": self.tmpdir,
        }
        env_patch.update(env)
        # A test sets COMPUTE_VOLUME_TYPE when it wants it set. One that wants it
        # unset must not get a value from the parent shell.
        keys_to_clear = (
            "COMPUTE_VOLUME_TYPE",
            "CONTAINER_ENV",
            "VOLUME_NAME",
            "JOB_NAMESPACE",
            "NODE_SELECTOR",
            "IMAGE_PULL_SECRETS",
            "STOREBASE",
            "PFCON_INNETWORK",
            "STORAGE_ENV",
            "OP_JOB_CPU_LIMIT",
            "OP_JOB_MEMORY_LIMIT",
        )
        saved = {
            k: os.environ.pop(k)
            for k in keys_to_clear
            if k in os.environ and k not in env_patch
        }
        try:
            with mock.patch.dict(os.environ, env_patch, clear=False):
                return create_app(
                    {
                        "PFCON_INNETWORK": True,
                        "STORAGE_ENV": "fslink",
                        "PFCON_OP_IMAGE": "img:test",
                    }
                )
        finally:
            os.environ.update(saved)

    def _host_volume(self):
        """Return the settings of a host volume, which needs no Docker daemon."""
        return {"COMPUTE_VOLUME_TYPE": "host", "STOREBASE": self.tmpdir}

    def test_op_jobs_default_to_1_cpu_and_256_mib(self):
        app = self._create_app(self._host_volume())

        self.assertEqual(app.config["OP_JOB_CPU_LIMIT"], 1000)
        self.assertEqual(app.config["OP_JOB_MEMORY_LIMIT"], 256)

    def test_op_job_settings_come_from_the_environment(self):
        app = self._create_app(
            {
                # the least that Docker takes
                "OP_JOB_CPU_LIMIT": "10",
                "OP_JOB_MEMORY_LIMIT": "6",
                **self._host_volume(),
            }
        )

        self.assertEqual(app.config["OP_JOB_CPU_LIMIT"], 10)
        self.assertEqual(app.config["OP_JOB_MEMORY_LIMIT"], 6)

    def test_an_op_job_setting_that_docker_refuses_raises(self):
        for name, value in (("OP_JOB_CPU_LIMIT", "9"), ("OP_JOB_MEMORY_LIMIT", "5")):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, name):
                self._create_app({name: value, **self._host_volume()})

    def test_kubernetes_without_volume_name_raises(self):
        """Fail at startup without VOLUME_NAME, which kubernetes_pvc needs."""
        # CONTAINER_ENV=kubernetes defaults COMPUTE_VOLUME_TYPE to kubernetes_pvc, and
        # the missing VOLUME_NAME must crash startup with a clear message
        with self.assertRaises(ValueError) as cm:
            self._create_app({"CONTAINER_ENV": "kubernetes"})
        msg = str(cm.exception)
        self.assertIn("VOLUME_NAME", msg)
        self.assertIn("kubernetes_pvc", msg)

    def test_kubernetes_defaults_to_kubernetes_pvc(self):
        """With VOLUME_NAME set, CONTAINER_ENV=kubernetes alone means kubernetes_pvc.

        COMPUTE_VOLUME_TYPE is not given.
        """
        app = self._create_app(
            {
                "CONTAINER_ENV": "kubernetes",
                "VOLUME_NAME": "storebase-pvc",
                "JOB_NAMESPACE": "test-ns",
            }
        )
        self.assertEqual(app.config["COMPUTE_VOLUME_TYPE"], "kubernetes_pvc")

    def test_kubernetes_with_host_volume_type_raises(self):
        """Kubernetes + host is invalid (host bind mounts don't apply)."""
        with self.assertRaises(ValueError):
            self._create_app(
                {
                    "CONTAINER_ENV": "kubernetes",
                    "COMPUTE_VOLUME_TYPE": "host",
                }
            )

    def test_kubernetes_with_kubernetes_pvc_ok(self):
        """The correct config combo must start cleanly."""
        app = self._create_app(
            {
                "CONTAINER_ENV": "kubernetes",
                "COMPUTE_VOLUME_TYPE": "kubernetes_pvc",
                "VOLUME_NAME": "storebase-pvc",
                "JOB_NAMESPACE": "test-ns",
            }
        )
        self.assertEqual(app.config["COMPUTE_VOLUME_TYPE"], "kubernetes_pvc")

    def test_swarm_with_pvc_volume_type_raises(self):
        """Swarm must reject kubernetes_pvc."""
        with self.assertRaises(ValueError):
            self._create_app(
                {
                    "CONTAINER_ENV": "swarm",
                    "COMPUTE_VOLUME_TYPE": "kubernetes_pvc",
                }
            )

    def test_docker_with_host_ok(self):
        """Docker + COMPUTE_VOLUME_TYPE=host is a valid combination."""
        app = self._create_app(
            {
                "CONTAINER_ENV": "docker",
                "COMPUTE_VOLUME_TYPE": "host",
                "STOREBASE": self.tmpdir,
            }
        )
        self.assertEqual(app.config["COMPUTE_VOLUME_TYPE"], "host")

    def test_openshift_reads_the_settings_of_kubernetes_jobs(self):
        app = self._create_app(
            {
                "CONTAINER_ENV": "openshift",
                "VOLUME_NAME": "storebase-pvc",
                "JOB_NAMESPACE": "chris-jobs",
                "NODE_SELECTOR": "kubernetes.io/arch=amd64",
                "IMAGE_PULL_SECRETS": "regcred,mirror",
            }
        )
        self.assertEqual(app.config["JOB_NAMESPACE"], "chris-jobs")
        self.assertEqual(app.config["NODE_SELECTOR"], {"kubernetes.io/arch": "amd64"})
        self.assertEqual(app.config["IMAGE_PULL_SECRETS"], ["regcred", "mirror"])

    def test_openshift_jobs_go_to_the_default_namespace_by_default(self):
        app = self._create_app(
            {"CONTAINER_ENV": "openshift", "VOLUME_NAME": "storebase-pvc"}
        )
        self.assertEqual(app.config["JOB_NAMESPACE"], "default")
        self.assertIsNone(app.config["IMAGE_PULL_SECRETS"])

    def _create_production_app(self, secret_key):
        """Create the app with ProdConfig, whose secrets come from the environment."""
        return self._create_app(
            {
                "APPLICATION_MODE": "production",
                "SECRET_KEY": secret_key,
                "PFCON_USER": "pfcon",
                "PFCON_PASSWORD": "a-password",
                "PFCON_INNETWORK": "true",
                "STORAGE_ENV": "fslink",
                "CONTAINER_ENV": "docker",
                "COMPUTE_VOLUME_TYPE": "host",
                "STOREBASE": self.tmpdir,
            }
        )

    def test_production_refuses_an_empty_secret_key(self):
        with self.assertRaises(ValueError) as cm:
            self._create_production_app("")
        self.assertIn("SECRET_KEY", str(cm.exception))

    def test_production_reads_its_secret_key(self):
        app = self._create_production_app("a-secret-key-of-32-bytes-or-more")
        self.assertEqual(app.config["SECRET_KEY"], "a-secret-key-of-32-bytes-or-more")

    def test_development_secret_key_is_long_enough_for_hs256(self):
        app = self._create_app(
            {
                "CONTAINER_ENV": "docker",
                "COMPUTE_VOLUME_TYPE": "host",
                "STOREBASE": self.tmpdir,
            }
        )
        self.assertGreaterEqual(len(app.config["SECRET_KEY"].encode()), 32)


# ---------------------------------------------------------------------------
# PluginJobFile abort-500 wrappers for non-fslink storage backends
# ---------------------------------------------------------------------------


class TestPluginJobFileWrappersNonFslink(NewResourcesTestBase):
    """The abort-500 wrappers of PluginJobFile.get(), for non-fslink storage.

    For every storage backend, they wrap the storage call. An HTTPException goes
    through, and any other exception becomes abort(500). These tests check the
    wrappers of swift, s3 and zipfile (out-of-network). The mocked storage class
    raises a non-HTTP exception, and the client must see a 500.

    TestPluginJobFileFsLinkSanitizationFailure, in tests/test_resources_fslink.py,
    covers the fslink wrapper.
    """

    def _set_config(self, **overrides):
        saved = {k: self.app.config.get(k) for k in overrides}

        def restore():
            for k, v in saved.items():
                self.app.config[k] = v

        for k, v in overrides.items():
            self.app.config[k] = v
        return restore

    def test_swift_get_output_metadata_failure_returns_500(self):
        job_id = "wrapper-swift-1"
        os.makedirs(os.path.join(self.tmpdir, "key-" + job_id, "outgoing"))

        restore = self._set_config(STORAGE_ENV="swift")
        try:
            with self.app.test_request_context():
                url = url_for("api.pluginjobfile", job_id=job_id)

            mock_storage = mock.MagicMock()
            mock_storage.get_output_metadata.side_effect = OSError("boom")
            with mock.patch("pfcon.resources.SwiftStorage", return_value=mock_storage):
                response = self.client.get(
                    url,
                    query_string={"job_output_path": "some/path"},
                    headers=self.headers,
                )

            self.assertEqual(response.status_code, 500)
        finally:
            restore()

    def test_s3_get_output_metadata_failure_returns_500(self):
        job_id = "wrapper-s3-1"
        os.makedirs(os.path.join(self.tmpdir, "key-" + job_id, "outgoing"))

        restore = self._set_config(STORAGE_ENV="s3")
        try:
            with self.app.test_request_context():
                url = url_for("api.pluginjobfile", job_id=job_id)

            mock_storage = mock.MagicMock()
            mock_storage.get_output_metadata.side_effect = OSError("boom")
            with mock.patch("pfcon.resources.S3Storage", return_value=mock_storage):
                response = self.client.get(
                    url,
                    query_string={"job_output_path": "some/path"},
                    headers=self.headers,
                )

            self.assertEqual(response.status_code, 500)
        finally:
            restore()

    def test_zipfile_get_data_failure_returns_500(self):
        # Out-of-network zipfile path: PFCON_INNETWORK=False,
        # STORAGE_ENV='zipfile'. The job key dir must exist or the
        # handler short-circuits with 404 before reaching the wrapper.
        job_id = "wrapper-zipfile-1"
        os.makedirs(os.path.join(self.tmpdir, "key-" + job_id, "outgoing"))

        restore = self._set_config(PFCON_INNETWORK=False, STORAGE_ENV="zipfile")
        try:
            with self.app.test_request_context():
                url = url_for("api.pluginjobfile", job_id=job_id)

            mock_storage = mock.MagicMock()
            mock_storage.get_data.side_effect = OSError("boom")
            with mock.patch(
                "pfcon.resources.ZipFileStorage", return_value=mock_storage
            ):
                response = self.client.get(url, headers=self.headers)

            self.assertEqual(response.status_code, 500)
        finally:
            restore()
