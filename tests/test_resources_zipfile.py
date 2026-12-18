"""Integration tests of the client-managed job resources in zipfile mode.

zipfile is the out-of-network mode: the plugin POST carries the input as a zip
file, and GET /pluginjobs/<id>/file/ returns the output as one. The tests
schedule real containers through the running pfcon's compute.

The lifecycle:
  POST /pluginjobs/ with a zip  -> unpack the input, schedule the plugin
  GET  /pluginjobs/id/          -> poll the plugin until it finishes
  GET  /pluginjobs/id/file/     -> download the output as a zip
  POST /deletejobs/             -> schedule the delete container
  GET  /deletejobs/id/          -> poll it until the job's folder is gone
  DELETE /pluginjobs/id/, /deletejobs/id/ -> remove the containers
"""

import io
import json
import logging
import os
import shutil
import time
import zipfile
from unittest import TestCase

import pytest
from flask import url_for

from pfcon.app import create_app
from pfcon.base_resources import get_compute_mgr
from pfcon.compute.abstractmgr import ManagerException

from plugin_limits import TINY_PLUGIN

# `just test-unit` leaves this suite out: it runs in the stack (`just test-integration`)
pytestmark = pytest.mark.integration

# Not "undefined": pfcon reports it while Kubernetes 1.31 and later finish a job,
# between its SuccessCriteriaMet or FailureTarget condition and its Complete or Failed
# one.
FINAL_STATUSES = ("finishedSuccessfully", "finishedWithError")


class ZipFileResourcesTests(TestCase):
    """Base class of the zipfile integration tests: an app and a token."""

    def make_app(self):
        """Return the tests' app, in zipfile mode whatever the stack's pfcon runs."""
        return create_app({"PFCON_INNETWORK": False, "STORAGE_ENV": "zipfile"})

    def setUp(self):
        logging.disable(logging.WARNING)

        self.app = self.make_app()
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
        self.container_env = self.app.config.get("CONTAINER_ENV")

    def tearDown(self):
        logging.disable(logging.NOTSET)

    def _remove_container(self, name):
        with self.app.test_request_context():
            compute_mgr = get_compute_mgr(self.container_env)
            try:
                job = compute_mgr.get_job(name)
                compute_mgr.remove_job(job)
            except ManagerException:
                pass

    def _poll(self, url):
        """Poll a job's URL until it ends, and return the last response."""
        for _ in range(30):
            time.sleep(3)
            response = self.client.get(url, headers=self.headers)
            if response.json["compute"]["status"] in FINAL_STATUSES:
                break
        return response


class TestServerInfoZipFile(ZipFileResourcesTests):
    """What a client learns from the server info: no copy and no upload step.

    The app has the stack's settings, so that a zipfile stack that says it is in-network
    fails.
    """

    def make_app(self):
        """Return an app with the stack's settings, from the container's environment."""
        return create_app()

    def test_get_returns_server_info(self):
        with self.app.test_request_context():
            url = url_for("api.pluginjoblist")
        response = self.client.get(url, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json["storage_env"], "zipfile")
        self.assertFalse(response.json["pfcon_innetwork"])
        self.assertFalse(response.json["requires_copy_job"])
        self.assertFalse(response.json["requires_upload_job"])


class TestFullLifecycleZipFile(ZipFileResourcesTests):
    """The whole job flow with a zip file in and a zip file out."""

    def test_full_lifecycle(self):
        job_id = "new-zipfile-e2e-1"
        key_dir = os.path.join(self.storebase_mount, "key-" + job_id)

        input_zip = io.BytesIO()
        with zipfile.ZipFile(input_zip, "w") as zf:
            zf.writestr("test.txt", "Test file")
        input_zip.seek(0)

        with self.app.test_request_context():
            plugin_list_url = url_for("api.pluginjoblist")
            plugin_url = url_for("api.pluginjob", job_id=job_id)
            file_url = url_for("api.pluginjobfile", job_id=job_id)
            delete_list_url = url_for("api.deletejoblist")
            delete_url = url_for("api.deletejob", job_id=job_id)

        try:
            # 1. The plugin POST unpacks the zip, then schedules the plugin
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
                "data_file": (input_zip, "data.zip"),
            }
            response = self.client.post(
                plugin_list_url, data=plugin_data, headers=self.headers
            )
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json["data"]["nfiles"], 1)
            self.assertTrue(
                os.path.isfile(os.path.join(key_dir, "incoming", "test.txt"))
            )

            # 2. The plugin runs to its end
            response = self._poll(plugin_url)
            self.assertEqual(response.json["compute"]["status"], "finishedSuccessfully")

            # 3. The output comes back as a zip: simplefsapp writes out.txt
            # and touches a file for each file of its --dir
            response = self.client.get(file_url, headers=self.headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, "application/zip")
            with zipfile.ZipFile(io.BytesIO(response.data)) as output_zip:
                self.assertLessEqual(
                    {"out.txt", "test.txt"}, set(output_zip.namelist())
                )

            # 4. The delete container removes the job's folder
            response = self.client.post(
                delete_list_url,
                data={"jid": job_id, **TINY_PLUGIN},
                headers=self.headers,
            )
            self.assertEqual(response.status_code, 201)
            response = self._poll(delete_url)
            self.assertEqual(response.json["compute"]["status"], "finishedSuccessfully")
            self.assertFalse(os.path.isdir(key_dir))

            # 5. The containers go
            for url in (plugin_url, delete_url):
                response = self.client.delete(url, headers=self.headers)
                self.assertEqual(response.status_code, 204)

        except Exception:
            for suffix in ("", "-delete"):
                self._remove_container(job_id + suffix)
            # a failure here must not hide the test's own
            shutil.rmtree(key_dir, ignore_errors=True)
            raise
