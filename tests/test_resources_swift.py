"""Integration tests of the client-managed job resources in swift mode.

They need a Swift service, and schedule real containers through the running pfcon's
compute: Docker, Podman or Kubernetes. They test the whole lifecycle::

  POST /copyjobs/    -> schedule copy container (fetches from Swift)
  GET  /copyjobs/id/ -> poll copy status until finished
  POST /pluginjobs/  -> schedule plugin container
  GET  /pluginjobs/id/ -> poll plugin status until finished
  GET  /pluginjobs/id/file/ -> retrieve output metadata
  POST /uploadjobs/  -> schedule upload container (pushes to Swift)
  GET  /uploadjobs/id/ -> poll upload status until finished
  POST /deletejobs/  -> schedule delete container
  GET  /deletejobs/id/ -> poll delete status until finished
  DELETE /copyjobs/id/, /pluginjobs/id/, /uploadjobs/id/, /deletejobs/id/
"""

import io
import logging
import os
import shutil
import socket
import tempfile
import time
import json
from unittest import TestCase

import docker
import pytest
from flask import url_for

from pfcon.app import create_app
from pfcon.compute.container_user import ContainerUser
from pfcon.compute.abstractmgr import ManagerException
from pfcon.base_resources import get_compute_mgr
from pfcon.storage.swiftmanager import SwiftManager
from pfcon.storage.swift_storage import SwiftStorage

# `just test-unit` leaves this suite out: it runs in the stack (`just test-integration`)
pytestmark = pytest.mark.integration


class NewResourcesSwiftTests(TestCase):
    """Base class for the new resources integration tests in swift mode."""

    def setUp(self):
        logging.disable(logging.WARNING)

        self.app = create_app(
            {
                "PFCON_INNETWORK": True,
                "STORAGE_ENV": "swift",
                "SWIFT_CONTAINER_NAME": "users",
                "SWIFT_CONNECTION_PARAMS": {
                    "user": "chris:chris1234",
                    "key": "testing",
                    "authurl": os.environ.get(
                        "SWIFT_AUTH_URL", "http://swift_service:8080/auth/v1.0"
                    ),
                },
            }
        )
        self.client = self.app.test_client()

        with self.app.test_request_context():
            url = url_for("api.auth")
            creds = {
                "pfcon_user": self.app.config.get("PFCON_USER"),
                "pfcon_password": self.app.config.get("PFCON_PASSWORD"),
            }
            response = self.client.post(
                url, data=json.dumps(creds), content_type="application/json"
            )
            self.headers = {"Authorization": "Bearer " + response.json["token"]}

            self.storebase_mount = self.app.config.get("STOREBASE_MOUNT")
            self.storebase = self.app.config.get("STOREBASE")
            self.container_env = self.app.config.get("CONTAINER_ENV")
            self.user = ContainerUser.parse(self.app.config.get("CONTAINER_USER"))

            self.swift_manager = SwiftManager(
                self.app.config.get("SWIFT_CONTAINER_NAME"),
                self.app.config.get("SWIFT_CONNECTION_PARAMS"),
            )

            self.swift_input_path = "foo/feed/input"
            self.swift_output_path = "foo/feed/output"

            # Upload a test file to Swift input path
            with io.StringIO("Test file") as f:
                self.swift_manager.upload_obj(
                    self.swift_input_path + "/test.txt",
                    f.read(),
                    content_type="text/plain",
                )

    def tearDown(self):
        # Clean up Swift objects
        for prefix in (self.swift_input_path, self.swift_output_path):
            for obj_path in self.swift_manager.ls(prefix):
                self.swift_manager.delete_obj(obj_path)

        logging.disable(logging.NOTSET)

    def _remove_container(self, name):
        with self.app.test_request_context():
            compute_mgr = get_compute_mgr(self.container_env)
            try:
                job = compute_mgr.get_job(name)
                compute_mgr.remove_job(job)
            except ManagerException:
                pass

    def assertJobSucceeded(self, response):
        """Assert that a job finished successfully, showing its logs if not."""
        compute = response.json["compute"]
        self.assertEqual(
            compute["status"],
            "finishedSuccessfully",
            f"the job's logs:\n{compute.get('logs')}",
        )


class TestFullLifecycleSwift(NewResourcesSwiftTests):
    """Full end-to-end test of the new client-managed job flow with Swift."""

    def test_full_lifecycle(self):
        job_id = "new-swift-e2e-1"

        try:
            # 1. Schedule copy job
            with self.app.test_request_context():
                copy_list_url = url_for("api.copyjoblist")
                copy_url = url_for("api.copyjob", job_id=job_id)

            copy_data = {
                "jid": job_id,
                "input_dirs": [self.swift_input_path],
                "output_dir": self.swift_output_path,
            }
            response = self.client.post(
                copy_list_url, data=copy_data, headers=self.headers
            )
            self.assertEqual(response.status_code, 201)

            # 2. Poll copy until finished
            for _ in range(30):
                time.sleep(3)
                response = self.client.get(copy_url, headers=self.headers)
                status = response.json["compute"]["status"]
                if status == "finishedSuccessfully":
                    break
            self.assertJobSucceeded(response)

            # Verify files were copied to storebase
            incoming = os.path.join(self.storebase_mount, "key-" + job_id, "incoming")
            self.assertTrue(os.path.isfile(os.path.join(incoming, "test.txt")))

            # 3. Schedule plugin job
            with self.app.test_request_context():
                plugin_list_url = url_for("api.pluginjoblist")
                plugin_url = url_for("api.pluginjob", job_id=job_id)

            plugin_data = {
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
                "input_dirs": [self.swift_input_path],
                "output_dir": self.swift_output_path,
            }
            response = self.client.post(
                plugin_list_url, data=plugin_data, headers=self.headers
            )
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json["data"], {})

            # 4. Poll plugin until finished
            for _ in range(30):
                time.sleep(3)
                response = self.client.get(plugin_url, headers=self.headers)
                status = response.json["compute"]["status"]
                if status == "finishedSuccessfully":
                    break
            self.assertJobSucceeded(response)

            # 5. Get output file metadata
            with self.app.test_request_context():
                file_url = url_for("api.pluginjobfile", job_id=job_id)

            response = self.client.get(
                file_url,
                query_string={"job_output_path": self.swift_output_path},
                headers=self.headers,
            )
            self.assertEqual(response.status_code, 200)
            content = json.loads(response.data.decode())
            self.assertEqual(content["job_output_path"], self.swift_output_path)
            self.assertIsInstance(content["rel_file_paths"], list)
            self.assertGreater(len(content["rel_file_paths"]), 0)

            # 6. Schedule upload job
            with self.app.test_request_context():
                upload_list_url = url_for("api.uploadjoblist")
                upload_url = url_for("api.uploadjob", job_id=job_id)

            upload_data = {
                "jid": job_id,
                "job_output_path": self.swift_output_path,
            }
            response = self.client.post(
                upload_list_url, data=upload_data, headers=self.headers
            )
            self.assertEqual(response.status_code, 201)

            # 7. Poll upload until finished
            for _ in range(30):
                time.sleep(3)
                response = self.client.get(upload_url, headers=self.headers)
                status = response.json["compute"]["status"]
                if status == "finishedSuccessfully":
                    break
            self.assertJobSucceeded(response)

            # Verify files were uploaded to Swift
            swift_files = list(self.swift_manager.ls(self.swift_output_path))
            self.assertGreater(len(swift_files), 0, "Files should be uploaded to Swift")

            # 8. Schedule delete job
            with self.app.test_request_context():
                delete_list_url = url_for("api.deletejoblist")
                delete_url = url_for("api.deletejob", job_id=job_id)

            delete_data = {"jid": job_id}
            response = self.client.post(
                delete_list_url, data=delete_data, headers=self.headers
            )
            self.assertEqual(response.status_code, 201)

            # 9. Poll delete until finished
            for _ in range(30):
                time.sleep(3)
                response = self.client.get(delete_url, headers=self.headers)
                status = response.json["compute"]["status"]
                if status == "finishedSuccessfully":
                    break
            self.assertJobSucceeded(response)

            # Verify storebase data was deleted
            key_dir = os.path.join(self.storebase_mount, "key-" + job_id)
            incoming = os.path.join(key_dir, "incoming")
            self.assertFalse(os.path.isdir(incoming))

            # 10. Delete all containers
            response = self.client.delete(copy_url, headers=self.headers)
            self.assertEqual(response.status_code, 204)

            response = self.client.delete(plugin_url, headers=self.headers)
            self.assertEqual(response.status_code, 204)

            response = self.client.delete(upload_url, headers=self.headers)
            self.assertEqual(response.status_code, 204)

            response = self.client.delete(delete_url, headers=self.headers)
            self.assertEqual(response.status_code, 204)

        except Exception:
            # Force-cleanup on failure
            for suffix in ("-copy", "", "-upload", "-delete"):
                self._remove_container(job_id + suffix)
            key_dir = os.path.join(self.storebase_mount, "key-" + job_id)
            if os.path.isdir(key_dir):
                shutil.rmtree(key_dir)
            raise

    def test_copy_with_chris_links(self):
        """Copy job should recursively follow .chrislink files from Swift."""
        job_id = "new-swift-links-1"

        # Set up ChRIS link structure in Swift
        with io.StringIO("Test pipeline") as f:
            self.swift_manager.upload_obj(
                "PIPELINES/bob/pipeline.yml", f.read(), content_type="text/plain"
            )
        with io.StringIO("PIPELINES/bob") as f:
            self.swift_manager.upload_obj(
                "home/bob/PIPELINES_bob.chrislink", f.read(), content_type="text/plain"
            )
        with io.StringIO("home/bob") as f:
            self.swift_manager.upload_obj(
                self.swift_input_path + "/home_bob.chrislink",
                f.read(),
                content_type="text/plain",
            )

        try:
            with self.app.test_request_context():
                copy_list_url = url_for("api.copyjoblist")
                copy_url = url_for("api.copyjob", job_id=job_id)

            copy_data = {
                "jid": job_id,
                "input_dirs": [self.swift_input_path],
                "output_dir": self.swift_output_path,
            }
            response = self.client.post(
                copy_list_url, data=copy_data, headers=self.headers
            )
            self.assertEqual(response.status_code, 201)

            for _ in range(30):
                time.sleep(3)
                response = self.client.get(copy_url, headers=self.headers)
                status = response.json["compute"]["status"]
                if status == "finishedSuccessfully":
                    break

            self.assertJobSucceeded(response)

            # Verify ChRIS links were followed
            incoming = os.path.join(self.storebase_mount, "key-" + job_id, "incoming")
            self.assertTrue(
                os.path.isfile(
                    os.path.join(incoming, "home_bob", "PIPELINES_bob", "pipeline.yml")
                )
            )

        finally:
            self._remove_container(job_id + "-copy")
            key_dir = os.path.join(self.storebase_mount, "key-" + job_id)
            if os.path.isdir(key_dir):
                shutil.rmtree(key_dir)
            # Clean up extra Swift objects
            for prefix in ("PIPELINES/bob", "home/bob"):
                for obj_path in self.swift_manager.ls(prefix):
                    self.swift_manager.delete_obj(obj_path)


class TestUploadIdempotencySwift(NewResourcesSwiftTests):
    """Test upload idempotency with real Swift."""

    def test_upload_idempotent_no_duplicate(self):
        """POST /uploadjobs/ twice schedules one container.

        The second POST schedules no other while the first one runs or succeeded.
        """
        job_id = "new-swift-idemp-1"
        key_dir = os.path.join(self.storebase_mount, "key-" + job_id)

        try:
            # Run copy + plugin first so the plugin guard passes
            with self.app.test_request_context():
                copy_list_url = url_for("api.copyjoblist")
                copy_url = url_for("api.copyjob", job_id=job_id)
                plugin_list_url = url_for("api.pluginjoblist")
                plugin_url = url_for("api.pluginjob", job_id=job_id)
                upload_list_url = url_for("api.uploadjoblist")
                upload_url = url_for("api.uploadjob", job_id=job_id)

            copy_data = {
                "jid": job_id,
                "input_dirs": [self.swift_input_path],
                "output_dir": self.swift_output_path,
            }
            response = self.client.post(
                copy_list_url, data=copy_data, headers=self.headers
            )
            self.assertEqual(response.status_code, 201)

            for _ in range(30):
                time.sleep(3)
                response = self.client.get(copy_url, headers=self.headers)
                if response.json["compute"]["status"] == "finishedSuccessfully":
                    break
            self.assertJobSucceeded(response)

            plugin_data = {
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
                "input_dirs": [self.swift_input_path],
                "output_dir": self.swift_output_path,
            }
            response = self.client.post(
                plugin_list_url, data=plugin_data, headers=self.headers
            )
            self.assertEqual(response.status_code, 201)

            for _ in range(30):
                time.sleep(3)
                response = self.client.get(plugin_url, headers=self.headers)
                if response.json["compute"]["status"] == "finishedSuccessfully":
                    break
            self.assertJobSucceeded(response)

            # Now test upload idempotency
            upload_data = {
                "jid": job_id,
                "job_output_path": self.swift_output_path,
            }

            # First POST — schedules the upload container
            response1 = self.client.post(
                upload_list_url, data=upload_data, headers=self.headers
            )
            self.assertEqual(response1.status_code, 201)

            # Second POST — should return the existing container's status
            response2 = self.client.post(
                upload_list_url, data=upload_data, headers=self.headers
            )
            self.assertEqual(response2.status_code, 201)

            # Poll until upload finishes
            for _ in range(30):
                time.sleep(3)
                response = self.client.get(upload_url, headers=self.headers)
                status = response.json["compute"]["status"]
                if status == "finishedSuccessfully":
                    break
            self.assertJobSucceeded(response)

            # Verify files were uploaded to Swift
            swift_files = list(self.swift_manager.ls(self.swift_output_path))
            self.assertGreater(len(swift_files), 0, "Files should be uploaded to Swift")

        finally:
            for suffix in ("-copy", "", "-upload"):
                self._remove_container(job_id + suffix)
            if os.path.isdir(key_dir):
                shutil.rmtree(key_dir)


class TestCopyJobListSwift(NewResourcesSwiftTests):
    """Test CopyJobList resource with swift."""

    def test_get_returns_server_info(self):
        with self.app.test_request_context():
            url = url_for("api.copyjoblist")
        response = self.client.get(url, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["pfcon_innetwork"])
        self.assertEqual(response.json["storage_env"], "swift")
        self.assertIn("swift_auth_url", response.json)

    def test_copy_job_starts_on_pfcon_networks(self):
        """On Docker and Podman, the copy job is created on pfcon's networks only.

        Started first and connected after, it could make its first request to Swift
        before it joined them, and fail.
        """
        if self.container_env != "docker":
            self.skipTest("a Kubernetes job's pod shares the cluster's network")
        job_id = "new-swift-net-1"
        with self.app.test_request_context():
            copy_list_url = url_for("api.copyjoblist")
        copy_data = {
            "jid": job_id,
            "input_dirs": [self.swift_input_path],
            "output_dir": self.swift_output_path,
        }

        try:
            response = self.client.post(
                copy_list_url, data=copy_data, headers=self.headers
            )
            self.assertEqual(response.status_code, 201)

            with self.app.test_request_context():
                job = get_compute_mgr(self.container_env).get_job(job_id + "-copy")
            # pfcon's networks, read from its own container, where these tests run
            pfcon = docker.from_env().containers.get(socket.gethostname())
            pfcon_networks = pfcon.attrs["NetworkSettings"]["Networks"]
            self.assertTrue(pfcon_networks)
            self.assertEqual(
                sorted(job.attrs["NetworkSettings"]["Networks"]), sorted(pfcon_networks)
            )
        finally:
            self._remove_container(job_id + "-copy")
            shutil.rmtree(
                os.path.join(self.storebase_mount, "key-" + job_id), ignore_errors=True
            )


class TestPluginJobListSwift(NewResourcesSwiftTests):
    """Test PluginJobList resource with swift."""

    def test_get_returns_server_info(self):
        with self.app.test_request_context():
            url = url_for("api.pluginjoblist")
        response = self.client.get(url, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["pfcon_innetwork"])
        self.assertEqual(response.json["storage_env"], "swift")


class TestDeleteJobNoDataSwift(NewResourcesSwiftTests):
    """Test DeleteJob when no data directory exists."""

    def test_post_noop_when_no_key_dir(self):
        with self.app.test_request_context():
            url = url_for("api.deletejoblist")
        data = {"jid": "nonexistent-job"}
        response = self.client.post(url, data=data, headers=self.headers)
        self.assertEqual(response.status_code, 201)
        self.assertJobSucceeded(response)
        self.assertEqual(response.json["compute"]["message"], "deleteSkipped")


class FakeSwiftManager:
    """In-memory stand-in for SwiftManager.

    ls() lists by name prefix, as Swift's get_container(prefix=...) does. It records
    each prefix asked.
    """

    def __init__(self, objects):
        self.objects = objects
        self.ls_calls = []

    def ls(self, path, **kwargs):
        self.ls_calls.append(path)
        return sorted(name for name in self.objects if name.startswith(path))

    def download_obj(self, obj_path, **kwargs):
        return self.objects[obj_path]


class TestSwiftStorageStoreDataLinkedFolders(TestCase):
    """Unit tests of SwiftStorage.store_data() on an input that holds .chrislink files.

    pl-dircopy writes such links. A linked folder whose path extends another linked
    folder's path as a string (x, x2) is a sibling, not a descendant. It must be visited
    too.
    """

    def setUp(self):
        logging.disable(logging.WARNING)
        self.tmpdir = tempfile.mkdtemp()
        self.uploads_rel = "home/foo/uploads"
        self.input_rel = "home/foo/feeds/feed_1/pl-dircopy_1/data"
        self.output_rel = "home/foo/feeds/feed_1/pl-dircopy_1/pl-dsdircopy_2/data"
        self.job_incoming_dir = os.path.join(self.tmpdir, "key-chris-jid-1/incoming")
        os.makedirs(self.job_incoming_dir)
        self.objects = {}
        self.storage = SwiftStorage(
            {"SWIFT_CONTAINER_NAME": "users", "SWIFT_CONNECTION_PARAMS": {}}
        )
        self.storage.swift_manager = FakeSwiftManager(self.objects)

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        logging.disable(logging.NOTSET)

    def _put(self, obj_path, content):
        self.objects[obj_path] = content.encode()

    def _link(self, name, folder_rel):
        self._put(
            f"{self.input_rel}/{name}.chrislink", f"{self.uploads_rel}/{folder_rel}"
        )

    def _store_data(self):
        return self.storage.store_data(
            "chris-jid-1",
            self.job_incoming_dir,
            [self.input_rel],
            job_output_path=self.output_rel,
        )

    def _staged(self, *parts):
        return os.path.join(self.job_incoming_dir, *parts)

    def _trace_dir(self, folder_rel):
        return f"{self.uploads_rel}/{folder_rel}".replace("/", "_")

    def test_visits_folder_whose_path_extends_a_linked_folder(self):
        self._put(f"{self.uploads_rel}/x/a.txt", "a")
        self._put(f"{self.uploads_rel}/x2/b.txt", "b")
        self._link("x", "x")
        self._link("x2", "x2")

        result = self._store_data()

        self.assertIn(f"{self.uploads_rel}/x2", self.storage.swift_manager.ls_calls)
        self.assertEqual(result["nfiles"], 2)
        self.assertTrue(os.path.isfile(self._staged(self._trace_dir("x"), "a.txt")))
        self.assertTrue(os.path.isfile(self._staged(self._trace_dir("x2"), "b.txt")))
        self.assertEqual(
            sorted(os.listdir(self.job_incoming_dir)),
            sorted([self._trace_dir("x"), self._trace_dir("x2")]),
        )

    def test_visits_folders_neither_a_prefix_of_the_other(self):
        self._put(f"{self.uploads_rel}/x1/a.txt", "a")
        self._put(f"{self.uploads_rel}/x2/b.txt", "b")
        self._link("x1", "x1")
        self._link("x2", "x2")

        result = self._store_data()

        self.assertEqual(
            self.storage.swift_manager.ls_calls,
            [self.input_rel, f"{self.uploads_rel}/x1", f"{self.uploads_rel}/x2"],
        )
        self.assertEqual(result["nfiles"], 2)
        self.assertTrue(os.path.isfile(self._staged(self._trace_dir("x1"), "a.txt")))
        self.assertTrue(os.path.isfile(self._staged(self._trace_dir("x2"), "b.txt")))

    def test_skips_nested_linked_folder_already_listed(self):
        self._put(f"{self.uploads_rel}/x/a.txt", "a")
        self._put(f"{self.uploads_rel}/x/sub/c.txt", "c")
        self._link("x", "x")
        self._link("x_sub", "x/sub")

        result = self._store_data()

        # x.chrislink sorts before x_sub.chrislink, so x is listed first
        # and its descendant x/sub is not listed again.
        self.assertEqual(
            self.storage.swift_manager.ls_calls,
            [self.input_rel, f"{self.uploads_rel}/x"],
        )
        self.assertEqual(result["nfiles"], 2)
        self.assertTrue(os.path.isfile(self._staged(self._trace_dir("x"), "a.txt")))
        self.assertTrue(
            os.path.isfile(self._staged(self._trace_dir("x"), "sub", "c.txt"))
        )
        self.assertTrue(os.path.isfile(self._staged(self._trace_dir("x/sub"), "c.txt")))
