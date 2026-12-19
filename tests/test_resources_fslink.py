"""Integration tests of the client-managed job resources in fslink mode.

They schedule real containers through the running pfcon's compute: Docker, Podman or
Kubernetes. They test the whole lifecycle::

  POST /copyjobs/    -> schedule copy container
  GET  /copyjobs/id/ -> poll copy status until finished
  POST /pluginjobs/  -> schedule plugin container
  GET  /pluginjobs/id/ -> poll plugin status until finished
  GET  /pluginjobs/id/file/ -> retrieve output metadata
  POST /deletejobs/  -> schedule delete container
  GET  /deletejobs/id/ -> poll delete status until finished
  DELETE /copyjobs/id/, /pluginjobs/id/, /deletejobs/id/ -> cleanup
"""

import logging
import shutil
import os
import tempfile
import time
import json
from unittest import TestCase, mock

import pytest
from flask import url_for
from kubernetes.watch import Watch
from werkzeug.exceptions import NotFound

from pfcon.app import create_app
from pfcon.compute.container_user import ContainerUser
from pfcon.compute.abstractmgr import ManagerException
from pfcon.base_resources import get_compute_mgr
from pfcon.storage.fslink_storage import FSLinkStorage
from pfcon.worker import TERMINATED

from linked_copy_jobs import INPUT, ROOT, CopyJobs, LinkedFolderCopyJobs
from plugin_limits import TINY_PLUGIN

# `just test-unit` leaves this suite out: it runs in the stack (`just test-integration`)
pytestmark = pytest.mark.integration


class NewResourcesFsLinkTests(TestCase):
    """Base class for the new resources integration tests in fslink mode."""

    def setUp(self):
        logging.disable(logging.WARNING)

        self.app = create_app({"PFCON_INNETWORK": True, "STORAGE_ENV": "fslink"})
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
            self.compute_mgr = get_compute_mgr(self.container_env)

            self.user_dir = os.path.join(self.storebase_mount, "home/foo")
            self.fs_input_path = os.path.join(self.user_dir, "feed/input")
            self.fs_output_path = os.path.join(self.user_dir, "feed/output")

            os.makedirs(self.fs_input_path, exist_ok=True)
            os.makedirs(self.fs_output_path, exist_ok=True)

            with open(self.fs_input_path + "/test.txt", "w") as f:
                f.write("Test file")

    def tearDown(self):
        if os.path.isdir(self.user_dir):
            shutil.rmtree(self.user_dir)
        pipeline_dir = os.path.join(self.storebase_mount, "PIPELINES")
        if os.path.isdir(pipeline_dir):
            shutil.rmtree(pipeline_dir)
        logging.disable(logging.NOTSET)

    def _remove_container(self, name):
        try:
            job = self.compute_mgr.get_job(name)
            self.compute_mgr.remove_job(job)
            # its container could write to a folder that the test then removes
            self.compute_mgr.wait_until_removed(job)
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


class TestFullLifecycleFsLink(NewResourcesFsLinkTests):
    """Full end-to-end test of the new client-managed job flow."""

    def test_full_lifecycle(self):
        job_id = "new-fslink-e2e-1"
        input_rel = os.path.relpath(self.fs_input_path, self.storebase_mount)
        output_rel = os.path.relpath(self.fs_output_path, self.storebase_mount)

        try:
            # 1. Schedule copy job
            with self.app.test_request_context():
                copy_list_url = url_for("api.copyjoblist")
                copy_url = url_for("api.copyjob", job_id=job_id)

            copy_data = {
                "jid": job_id,
                "input_dirs": [input_rel],
                "output_dir": output_rel,
                **TINY_PLUGIN,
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
            self.assertEqual(response.json["compute"]["status"], "finishedSuccessfully")

            # Verify files were copied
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
                "input_dirs": [input_rel],
                "output_dir": output_rel,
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
            self.assertEqual(response.json["compute"]["status"], "finishedSuccessfully")

            # 5. Get output file metadata
            with self.app.test_request_context():
                file_url = url_for("api.pluginjobfile", job_id=job_id)

            response = self.client.get(
                file_url,
                query_string={"job_output_path": output_rel},
                headers=self.headers,
            )
            self.assertEqual(response.status_code, 200)
            content = json.loads(response.data.decode())
            self.assertEqual(content["job_output_path"], output_rel)

            # 6. Schedule delete job
            with self.app.test_request_context():
                delete_list_url = url_for("api.deletejoblist")
                delete_url = url_for("api.deletejob", job_id=job_id)

            delete_data = {"jid": job_id, **TINY_PLUGIN}
            response = self.client.post(
                delete_list_url, data=delete_data, headers=self.headers
            )
            self.assertEqual(response.status_code, 201)

            # 7. Poll delete until finished
            for _ in range(30):
                time.sleep(3)
                response = self.client.get(delete_url, headers=self.headers)
                status = response.json["compute"]["status"]
                if status == "finishedSuccessfully":
                    break
            self.assertEqual(response.json["compute"]["status"], "finishedSuccessfully")

            # Verify data was deleted
            self.assertFalse(os.path.isdir(incoming))

            # 8. Delete all containers
            response = self.client.delete(copy_url, headers=self.headers)
            self.assertEqual(response.status_code, 204)

            response = self.client.delete(plugin_url, headers=self.headers)
            self.assertEqual(response.status_code, 204)

            response = self.client.delete(delete_url, headers=self.headers)
            self.assertEqual(response.status_code, 204)

        except Exception:
            # Force-cleanup on failure
            for suffix in ("-copy", "", "-delete"):
                self._remove_container(job_id + suffix)
            key_dir = os.path.join(self.storebase_mount, "key-" + job_id)
            if os.path.isdir(key_dir):
                shutil.rmtree(key_dir)
            raise

    def test_copy_with_chris_links(self):
        """Copy job should recursively follow .chrislink files."""
        job_id = "new-fslink-links-1"
        input_rel = os.path.relpath(self.fs_input_path, self.storebase_mount)
        output_rel = os.path.relpath(self.fs_output_path, self.storebase_mount)

        # Set up ChRIS link structure
        pipeline_dir = os.path.join(self.storebase_mount, "PIPELINES/bob")
        os.makedirs(pipeline_dir, exist_ok=True)
        link_dir = os.path.join(self.storebase_mount, "home/bob")
        os.makedirs(link_dir, exist_ok=True)

        with open(pipeline_dir + "/pipeline.yml", "w") as f:
            f.write("Test pipeline")
        with open(link_dir + "/PIPELINES_bob.chrislink", "w") as f:
            f.write("PIPELINES/bob")
        with open(self.fs_input_path + "/home_bob.chrislink", "w") as f:
            f.write("home/bob")

        try:
            with self.app.test_request_context():
                copy_list_url = url_for("api.copyjoblist")
                copy_url = url_for("api.copyjob", job_id=job_id)

            copy_data = {
                "jid": job_id,
                "input_dirs": [input_rel],
                "output_dir": output_rel,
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

            self.assertEqual(response.json["compute"]["status"], "finishedSuccessfully")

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
            link_parent = os.path.join(self.storebase_mount, "home/bob")
            if os.path.isdir(link_parent):
                shutil.rmtree(link_parent)


class FsLinkCopyJobs(CopyJobs, NewResourcesFsLinkTests):
    """Base class of the tests of copy jobs whose input is in the storeBase."""

    def put_file(self, path, content):
        """Write a file of the given text at a path of the storeBase."""
        file_path = os.path.join(self.storebase_mount, path)
        os.makedirs(os.path.dirname(file_path), exist_ok=True)
        with open(file_path, "w") as f:
            f.write(content)

    def remove_tree(self, path):
        """Delete a folder of the storeBase."""
        shutil.rmtree(os.path.join(self.storebase_mount, path), ignore_errors=True)


class TestLinkedFolderCopyFsLink(LinkedFolderCopyJobs, FsLinkCopyJobs):
    """Copy jobs whose input links folders named alike, in fslink mode."""

    def symlink(self, path, target):
        """Make a symbolic link at a path of the storeBase, to a relative target."""
        link_path = os.path.join(self.storebase_mount, path)
        os.makedirs(os.path.dirname(link_path), exist_ok=True)
        os.symlink(target, link_path)

    def test_copy_leaves_out_a_symbolic_link_to_another_users_file(self):
        job_id = self.new_job("symlink-file")
        self.put_file(f"{ROOT}/v/secret.txt", "v's")
        self.put_file(f"{INPUT}/own.txt", "own")
        # a plugin wrote it in its output, this job's input: it points to user v's file
        self.symlink(f"{INPUT}/secret.txt", "../../v/secret.txt")

        staged = self.copy(job_id, INPUT)

        self.assertEqual(staged, ["own.txt"])

    def test_copy_stages_nothing_of_an_output_replaced_by_a_symbolic_link(self):
        job_id = self.new_job("symlink-output")
        self.put_file(f"{ROOT}/v/secret.txt", "v's")
        self.put_file(f"{INPUT}/own.txt", "own")
        # a plugin replaced its output folder with a link to user v's folder
        self.symlink(f"{ROOT}/feed/pl-evil/data", "../../v")
        self.link(f"{INPUT}/evil", f"{ROOT}/feed/pl-evil/data")

        staged = self.copy(job_id, INPUT)

        self.assertEqual(staged, ["own.txt"])


@pytest.mark.skipif(
    os.environ.get("CONTAINER_ENV") != "kubernetes",
    reason="only Kubernetes starts a job again",
)
class TestRestartedJobs(NewResourcesFsLinkTests):
    """Kubernetes starts a job again whose pod was killed, and not one that failed.

    The jobs are restartable, as copy, upload and delete jobs are. The first one plays a
    job that was killed: it ends with the exit code of one, 137.
    """

    # counts the tries in the job's folder, and ends with the exit code of this one
    TRY = """
import sys
with open("/share/outgoing/tries", "a+") as f:
    f.write("x")
    f.seek(0)
    tries = len(f.read())
print("try", tries)
sys.exit(int(sys.argv[tries]))
"""

    def _start(self, job_id, *exit_codes):
        """Start a restartable job whose tries end with these exit codes."""
        key_dir = os.path.join(self.storebase_mount, "key-" + job_id)
        os.makedirs(key_dir, exist_ok=True)
        self.addCleanup(shutil.rmtree, key_dir)
        self.addCleanup(self._remove_container, job_id)
        self.compute_mgr.schedule_job(
            self.app.config["PFCON_OP_IMAGE"],
            ["python", "-c", self.TRY, *map(str, exit_codes)],
            job_id,
            {
                "number_of_workers": 1,
                "cpu_limit": 1000,
                "memory_limit": 256,
                "gpu_limit": 0,
            },
            [],
            os.getuid(),
            os.getgid(),
            {
                "inputdir_source": None,
                "inputdir_target": "/share/incoming",
                "outputdir_source": "key-" + job_id,
                "outputdir_target": "/share/outgoing",
            },
            restartable=True,
        )
        return os.path.join(key_dir, "tries")

    def _wait(self, job_id):
        """Wait until a job has finished, and return its status and its log."""
        deadline = time.monotonic() + 90
        while True:
            job = self.compute_mgr.get_job(job_id)
            status = self.compute_mgr.get_job_info(job).status.value
            if status.startswith("finished") or time.monotonic() > deadline:
                return status, self.compute_mgr.get_job_logs(job, 100)
            time.sleep(1)

    def test_a_killed_job_is_started_again_and_a_failed_one_is_not(self):
        killed_tries = self._start("restart-killed", 137, 0)
        failed_tries = self._start("restart-failed", 1, 0)

        self.assertEqual(
            self._wait("restart-killed"), ("finishedSuccessfully", "try 2\n")
        )
        self.assertEqual(
            self._wait("restart-failed"), ("finishedWithError", "try 1\n\nError")
        )
        self.assertEqual(os.path.getsize(killed_tries), 2)
        self.assertEqual(os.path.getsize(failed_tries), 1)


class TestInterruptedCopyJobs(FsLinkCopyJobs):
    """A copy job that is ended while it runs, and made again (#196)."""

    #: enough for a copy of some seconds, since each file waits for the disk
    FILES = {f"{i}.txt": f"{i}\n" * 100 for i in range(10000)}

    def _start_copy(self, name):
        """Start a copy job of these files, and return its id once it copies."""
        job_id = self.new_job(name)
        for file, content in self.FILES.items():
            self.put_file(f"{INPUT}/{file}", content)
        self.assertEqual(self.post_copy(job_id, INPUT).status_code, 201)

        incoming = self._key_path(job_id, "incoming")
        deadline = time.monotonic() + 90
        while not os.listdir(incoming):
            self.assertLess(time.monotonic(), deadline, "the copy has written no file")
            time.sleep(0.02)
        return job_id

    def _key_path(self, job_id, name):
        return os.path.join(self.storebase_mount, f"key-{job_id}", name)

    def _pods(self, job_id):
        """Return the names of the pods of a copy job, or none on Docker and Podman."""
        if self.container_env != "kubernetes":
            return set()
        pods = self.compute_mgr.get_job_pods(job_id + "-copy").items
        return {pod.metadata.name for pod in pods}

    def _end_worker(self, job_id):
        """End the job's container as a node does, and return its exit code."""
        if self.container_env != "kubernetes":
            job = self.compute_mgr.get_job(job_id + "-copy")
            job.kill(signal="SIGTERM")
            return job.wait(timeout=60)["StatusCode"]

        kube_client = self.compute_mgr.kube_client
        namespace = self.compute_mgr.job_namespace
        (pod,) = self._pods(job_id)
        kube_client.delete_namespaced_pod(pod, namespace)
        watch = Watch()
        for event in watch.stream(
            kube_client.list_namespaced_pod,
            namespace,
            field_selector=f"metadata.name={pod}",
            timeout_seconds=60,
        ):
            for container in event["object"].status.container_statuses or []:
                if container.state.terminated:
                    watch.stop()
                    return container.state.terminated.exit_code
        self.fail(f"the end of the pod {pod} was not seen")

    def assertCopyIsWhole(self, job_id):
        """Assert that the copy job succeeds, with every file of the input."""
        self.assertJobSucceeded(self.wait_for_copy(job_id))
        self.assertEqual(self.staged(job_id), sorted(self.FILES))
        for name, content in self.FILES.items():
            with open(self._key_path(job_id, f"incoming/{name}")) as f:
                self.assertEqual(f.read(), content, name)

    def test_a_copy_ended_by_a_sigterm_is_made_again(self):
        job_id = self._start_copy("sigterm")

        start = time.monotonic()
        exit_code = self._end_worker(job_id)
        self.assertEqual(exit_code, TERMINATED, "with 0, the copy ended too early")
        # one that ignores the signal goes on for 30 seconds, or to the end of its copy
        self.assertLess(time.monotonic() - start, 15)

        # Kubernetes starts the job again by itself. On Docker and Podman, a client does
        if self.container_env != "kubernetes":
            status = self.wait_for_copy(job_id).json["compute"]["status"]
            self.assertEqual(status, "finishedWithError")
            self.assertEqual(self.post_copy(job_id, INPUT).status_code, 201)
        self.assertCopyIsWhole(job_id)

    def test_a_copy_deleted_while_it_runs_and_posted_again(self):
        job_id = self._start_copy("deleted")
        first_pods = self._pods(job_id)
        unfinished = self._key_path(job_id, "copy_unfinished")
        self.assertTrue(os.path.exists(unfinished), "the copy ended too early")

        self.assertEqual(self.request_copy("DELETE", job_id).status_code, 204)
        self.assertEqual(self.request_copy("GET", job_id).status_code, 404)

        # its worker ends in a few seconds, for which the POST waits
        response = self.post_copy(job_id, INPUT)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertFalse(first_pods & self._pods(job_id), "two tries at once")
        self.assertCopyIsWhole(job_id)


class TestCopyJobListFsLink(NewResourcesFsLinkTests):
    """Test CopyJobList resource specifically."""

    def test_get_returns_server_info(self):
        with self.app.test_request_context():
            url = url_for("api.copyjoblist")
        response = self.client.get(url, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["pfcon_innetwork"])
        self.assertEqual(response.json["storage_env"], "fslink")


class TestPluginJobListFsLink(NewResourcesFsLinkTests):
    """Test PluginJobList resource specifically."""

    def test_get_returns_server_info(self):
        with self.app.test_request_context():
            url = url_for("api.pluginjoblist")
        response = self.client.get(url, headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json["pfcon_innetwork"])


class TestDeleteJobNoDataFsLink(NewResourcesFsLinkTests):
    """Test DeleteJob when no data directory exists."""

    def test_post_noop_when_no_key_dir(self):
        with self.app.test_request_context():
            url = url_for("api.deletejoblist")
        data = {"jid": "nonexistent-job"}
        response = self.client.post(url, data=data, headers=self.headers)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json["compute"]["status"], "finishedSuccessfully")
        self.assertEqual(response.json["compute"]["message"], "deleteSkipped")


class TestFSLinkStorageGetDataSanitization(TestCase):
    """Unit tests of FSLinkStorage.get_data()'s sanitization of plugin output.

    It must remove the .chrislink files and symlinks that a plugin wrote. A failure to
    remove them must propagate: it is fatal, as in CUBE's _register_output_files().
    """

    def setUp(self):
        logging.disable(logging.WARNING)
        self.tmpdir = tempfile.mkdtemp()
        self.job_output_rel = "job-out"
        self.outgoing_dir = os.path.join(self.tmpdir, self.job_output_rel)
        os.makedirs(self.outgoing_dir)
        self.storage = FSLinkStorage({"STOREBASE_MOUNT": self.tmpdir})

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)
        logging.disable(logging.NOTSET)

    def _get_data(self):
        content = self.storage.get_data(
            "job-1", self.outgoing_dir, job_output_path=self.job_output_rel
        )
        return json.loads(content.getvalue().decode())

    def test_removes_chrislink_files(self):
        regular_path = os.path.join(self.outgoing_dir, "out.txt")
        link_path = os.path.join(self.outgoing_dir, "evil.chrislink")
        with open(regular_path, "w") as f:
            f.write("legit output")
        with open(link_path, "w") as f:
            f.write("home/victim")

        data = self._get_data()

        self.assertFalse(os.path.exists(link_path))
        self.assertTrue(os.path.exists(regular_path))
        self.assertIn("out.txt", data["rel_file_paths"])
        self.assertNotIn("evil.chrislink", data["rel_file_paths"])

    def test_removes_symlinks(self):
        target_path = os.path.join(self.tmpdir, "secret.txt")
        with open(target_path, "w") as f:
            f.write("secret data")
        regular_path = os.path.join(self.outgoing_dir, "out.txt")
        with open(regular_path, "w") as f:
            f.write("legit output")
        symlink_path = os.path.join(self.outgoing_dir, "leak")
        os.symlink(target_path, symlink_path)

        data = self._get_data()

        self.assertFalse(os.path.lexists(symlink_path))
        self.assertTrue(os.path.exists(target_path))  # target untouched
        self.assertTrue(os.path.exists(regular_path))
        self.assertIn("out.txt", data["rel_file_paths"])
        self.assertNotIn("leak", data["rel_file_paths"])

    def test_chrislink_symlink_takes_chrislink_path(self):
        # a *.chrislink symlink must be removed via os.remove (which unlinks
        # the symlink itself, not its target) and logged through the
        # .chrislink branch
        target_path = os.path.join(self.tmpdir, "target.txt")
        with open(target_path, "w") as f:
            f.write("linked content")
        link_path = os.path.join(self.outgoing_dir, "evil.chrislink")
        os.symlink(target_path, link_path)

        data = self._get_data()

        self.assertFalse(os.path.lexists(link_path))
        self.assertTrue(os.path.exists(target_path))
        self.assertNotIn("evil.chrislink", data["rel_file_paths"])

    def test_raises_on_unremovable_chrislink(self):
        link_path = os.path.join(self.outgoing_dir, "evil.chrislink")
        with open(link_path, "w") as f:
            f.write("home/victim")

        with (
            mock.patch(
                "pfcon.storage.fslink_storage.os.remove",
                side_effect=OSError("permission denied"),
            ),
            self.assertRaises(OSError),
        ):
            self.storage.get_data(
                "job-1", self.outgoing_dir, job_output_path=self.job_output_rel
            )
        # link must still exist on disk: removal failed and the exception
        # propagated, so the job is fatally failed by the caller
        self.assertTrue(os.path.exists(link_path))

    def test_raises_on_unremovable_symlink(self):
        target_path = os.path.join(self.tmpdir, "secret.txt")
        with open(target_path, "w") as f:
            f.write("secret")
        symlink_path = os.path.join(self.outgoing_dir, "leak")
        os.symlink(target_path, symlink_path)

        with (
            mock.patch(
                "pfcon.storage.fslink_storage.os.remove",
                side_effect=OSError("permission denied"),
            ),
            self.assertRaises(OSError),
        ):
            self.storage.get_data(
                "job-1", self.outgoing_dir, job_output_path=self.job_output_rel
            )
        self.assertTrue(os.path.lexists(symlink_path))

    def test_removes_symlink_to_directory(self):
        # os.walk classifies symlink-to-dir as a directory (entry.is_dir()
        # follows symlinks), so it lands in `dirs`, not `files`. The
        # sanitizer must check dirs too.
        target_dir = os.path.join(self.tmpdir, "secret_dir")
        os.makedirs(target_dir)
        with open(os.path.join(target_dir, "inside.txt"), "w") as f:
            f.write("private")
        regular_path = os.path.join(self.outgoing_dir, "out.txt")
        with open(regular_path, "w") as f:
            f.write("legit output")
        symlink_path = os.path.join(self.outgoing_dir, "leak_dir")
        os.symlink(target_dir, symlink_path)

        data = self._get_data()

        self.assertFalse(os.path.lexists(symlink_path))
        # target directory and its contents are untouched
        self.assertTrue(os.path.isdir(target_dir))
        self.assertTrue(os.path.isfile(os.path.join(target_dir, "inside.txt")))
        self.assertIn("out.txt", data["rel_file_paths"])
        # nothing from the symlink target should leak into the metadata
        self.assertFalse(
            any("leak_dir" in p or "inside.txt" in p for p in data["rel_file_paths"])
        )

    def test_raises_on_unremovable_symlink_to_directory(self):
        target_dir = os.path.join(self.tmpdir, "secret_dir")
        os.makedirs(target_dir)
        symlink_path = os.path.join(self.outgoing_dir, "leak_dir")
        os.symlink(target_dir, symlink_path)

        with (
            mock.patch(
                "pfcon.storage.fslink_storage.os.remove",
                side_effect=OSError("permission denied"),
            ),
            self.assertRaises(OSError),
        ):
            self.storage.get_data(
                "job-1", self.outgoing_dir, job_output_path=self.job_output_rel
            )
        self.assertTrue(os.path.lexists(symlink_path))

    def test_dirs_mutation_blocks_descent_when_followlinks_true(self):
        """The dirs[:] mutation keeps the walk out of a removed symlink's directory.

        It is the second line of defense, should a future change set followlinks=True:
        os.walk must still not descend into a removed symlink. The test makes
        os.remove a no-op, so the symlink stays on disk, and forces followlinks=True.
        Without the dirs[:] mutation, os.walk would descend into the symlinked dir. Then
        `inside.txt` would leak into rel_file_paths.
        """
        target_dir = os.path.join(self.tmpdir, "secret_dir")
        os.makedirs(target_dir)
        with open(os.path.join(target_dir, "inside.txt"), "w") as f:
            f.write("private")
        os.symlink(target_dir, os.path.join(self.outgoing_dir, "leak_dir"))

        original_walk = os.walk

        def walk_with_followlinks(*args, **kwargs):
            kwargs["followlinks"] = True
            return original_walk(*args, **kwargs)

        with (
            mock.patch("pfcon.storage.fslink_storage.os.remove"),
            mock.patch(
                "pfcon.storage.fslink_storage.os.walk",
                side_effect=walk_with_followlinks,
            ),
        ):
            data = self._get_data()

        self.assertFalse(
            any("inside.txt" in p for p in data["rel_file_paths"]),
            f"symlink target leaked: {data['rel_file_paths']}",
        )

    def test_sanitizes_nested_directories(self):
        # Sanitization applies through subdirectories — a .chrislink or
        # symlink several levels deep must still be removed and excluded
        # from rel_file_paths.
        subdir = os.path.join(self.outgoing_dir, "sub1", "sub2")
        os.makedirs(subdir)
        with open(os.path.join(subdir, "evil.chrislink"), "w") as f:
            f.write("home/x")
        with open(os.path.join(subdir, "real.txt"), "w") as f:
            f.write("ok")
        target_path = os.path.join(self.tmpdir, "secret.txt")
        with open(target_path, "w") as f:
            f.write("s")
        os.symlink(target_path, os.path.join(subdir, "leak"))

        data = self._get_data()

        self.assertFalse(os.path.exists(os.path.join(subdir, "evil.chrislink")))
        self.assertFalse(os.path.lexists(os.path.join(subdir, "leak")))
        rel_real = os.path.join("sub1", "sub2", "real.txt")
        self.assertIn(rel_real, data["rel_file_paths"])
        self.assertFalse(
            any(
                p.endswith(".chrislink") or p.endswith("leak")
                for p in data["rel_file_paths"]
            )
        )

    def test_removes_broken_symlink(self):
        """Remove a dangling symlink, whose target does not exist.

        It lands in `files`, since os.walk's is_dir(follow=True) returns False. The
        sanitizer must still remove it: as defense in depth, and since a downstream
        consumer could resolve the target.
        """
        symlink_path = os.path.join(self.outgoing_dir, "broken")
        os.symlink(os.path.join(self.tmpdir, "does_not_exist"), symlink_path)
        with open(os.path.join(self.outgoing_dir, "real.txt"), "w") as f:
            f.write("ok")

        data = self._get_data()

        self.assertFalse(os.path.lexists(symlink_path))
        self.assertIn("real.txt", data["rel_file_paths"])
        self.assertNotIn("broken", data["rel_file_paths"])


class TestPluginJobFileFsLinkSanitizationFailure(NewResourcesFsLinkTests):
    """Lock in the outer wrapper of resources.py around FSLinkStorage.get_data.

    When get_data raises during output sanitization, PluginJobFile must answer an HTTP
    500. The exception must not become a 200 with incomplete or tainted metadata.
    """

    def test_returns_500_when_get_data_raises(self):
        job_id = "fslink-sanitization-fail-1"
        output_rel = os.path.relpath(self.fs_output_path, self.storebase_mount)

        # Drop a .chrislink file in the outgoing dir so the sanitizer has
        # a removal call to make.
        with open(os.path.join(self.fs_output_path, "evil.chrislink"), "w") as f:
            f.write("home/x")

        with self.app.test_request_context():
            file_url = url_for("api.pluginjobfile", job_id=job_id)

        # Force the .chrislink removal to fail; this exercises the
        # OSError re-raise in get_data and the abort(500) wrapper in
        # resources.PluginJobFile.get().
        with mock.patch(
            "pfcon.storage.fslink_storage.os.remove",
            side_effect=OSError("permission denied"),
        ):
            response = self.client.get(
                file_url,
                query_string={"job_output_path": output_rel},
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 500)


class TestPluginJobFileFsLinkHTTPExceptionPassthrough(NewResourcesFsLinkTests):
    """PluginJobFile.get()'s abort-500 wrappers let werkzeug HTTPExceptions through.

    They need an explicit `except HTTPException: raise` ahead of the broad `except
    Exception`. Without it, a storage method that calls flask_restful.abort(404) or the
    like would have its status silently downgraded to 500.
    """

    def test_http_exception_from_storage_propagates_unchanged(self):
        job_id = "fslink-httpexc-1"
        output_rel = os.path.relpath(self.fs_output_path, self.storebase_mount)

        with self.app.test_request_context():
            file_url = url_for("api.pluginjobfile", job_id=job_id)

        # Storage method raises NotFound (a 404 HTTPException). The
        # wrapper must let it pass through, not catch and rewrite as 500.
        with mock.patch(
            "pfcon.storage.fslink_storage.FSLinkStorage.get_data",
            side_effect=NotFound("not found"),
        ):
            response = self.client.get(
                file_url,
                query_string={"job_output_path": output_rel},
                headers=self.headers,
            )

        self.assertEqual(response.status_code, 404)
