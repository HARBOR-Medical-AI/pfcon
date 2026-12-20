"""Unit tests of what each job step does, in every storage mode (#192).

Each step of a plugin run is a job. The tests send each step's requests to a pfcon whose
compute manager is mocked. They cover:
- the whole job that each step schedules, and the parameters that its worker reads;
- the server's info, which must agree with the steps that pfcon skips;
- the output of a plugin job, as JSON or as a zip;
- the paths and the job ids that pfcon refuses;
- the removal of the job's folder once its delete job has succeeded;
- the log of a job that the cluster refuses, and of one that is not there.
"""

import contextlib
import io
import json
import logging
import os
import shutil
import stat
import zipfile
from unittest import mock

from fastapi import HTTPException

from pfcon.compute.abstractmgr import JobStatus, ManagerException
from test_resources_mocked import (
    OP_JOB_RESOURCES,
    NewResourcesTestBase,
    _make_job_info,
)

#: where the compute environment sees the storeBase, unlike pfcon itself
HOST_STOREBASE = "/host/storebase"

#: each volume type, with its compute environment
VOLUMES = {
    "host": "docker",
    "docker_local_volume": "docker",
    "kubernetes_pvc": "kubernetes",
}

#: each storage mode: whether it needs a copy job and an upload job
STORAGES = {
    "fslink": (True, False),
    "swift": (True, True),
    "s3": (True, True),
    "filesystem": (False, False),
    "zipfile": (False, False),
}

#: the environment with which a worker reaches its storage
WORKER_ENV = {
    "fslink": [],
    "swift": [
        "SWIFT_AUTH_URL=http://swift:8080/auth/v1.0",
        "SWIFT_USERNAME=u",
        "SWIFT_KEY=k",
        "SWIFT_CONTAINER_NAME=users",
    ],
    "s3": [
        "S3_ENDPOINT_URL=http://s3:9000",
        "S3_ACCESS_KEY=a",
        "S3_SECRET_KEY=s",
        "S3_REGION_NAME=us-east-1",
        "S3_BUCKET_NAME=users",
    ],
}

PLUGIN = {
    "entrypoint": ["python3", "app"],
    "args": ["--dir", "/a/path", "--level", "1"],
    "args_path_flags": ["--dir"],
    "auid": "cube",
    "number_of_workers": "2",
    "cpu_limit": "1000",
    "memory_limit": "200",
    "gpu_limit": "1",
    "image": "fnndsc/pl-app",
    "type": "ds",
    "env": ["A=1", "B=x=y"],
    "input_dirs": ["/home/foo/in/"],
    "output_dir": "/home/foo/out/",
}

#: what a client sends for each step, besides the job's id
REQUESTS = {
    "copy": {
        "input_dirs": ["/home/foo/in/", "home/bar"],
        "output_dir": "/home/foo/out",
    },
    "plugin": PLUGIN,
    "upload": {"job_output_path": "/home/foo/out"},
    "delete": {},
}

#: the parameters that each worker reads: the file, then what it holds
WORKER_PARAMS = {
    "copy": ("job_params.json", {**REQUESTS["copy"], "jid": "jid-1"}),
    "upload": (
        "upload_params.json",
        {"jid": "jid-1", "job_output_path": "home/foo/out"},
    ),
    "delete": ("delete_params.json", {"jid": "jid-1"}),
}


#: what pfcon answers about a field that a request lacks
MISSING = "Missing required parameter in the request"


class JobStepsTestBase(NewResourcesTestBase):
    """Base class of the tests, with one mocked manager for Docker and Kubernetes."""

    def setUp(self):
        super().setUp()
        self._use_storage_service("fslink")  # adds the settings of Swift and S3
        self.key_dir = os.path.join(self.tmpdir, "key-jid-1")
        self.mgr = mock.MagicMock()
        self._jobs_there()
        # the class of both managers: the app makes its one manager with it
        self.made = mock.Mock(return_value=self.mgr)
        for name in ("DockerManager", "KubernetesManager"):
            self._patch(f"pfcon.base_resources.{name}", self.made)
        # as the real managers answer: Kubernetes pods share the cluster's network
        self.mgr.service_networks.side_effect = lambda: (
            ["its-net"] if self.app.state.config["CONTAINER_ENV"] == "docker" else None
        )

    def _patch(self, target, *args, **kwargs):
        patcher = mock.patch(target, *args, **kwargs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _jobs_there(self, **statuses):
        """Make the cluster hold a job of each step given, with its status."""
        infos = {
            "jid-1" if step == "plugin" else f"jid-1-{step}": _make_job_info(status)
            for step, status in statuses.items()
        }

        def get_job(name):
            if name not in infos:
                raise ManagerException(f"no job {name}", status_code=404)
            return name

        def schedule_job(*args, **kwargs):
            name = args[2]
            # what the job finds in its folder, as it can start at once
            self.staged = {
                os.path.relpath(os.path.join(root, entry), self.key_dir)
                for root, dirs, files in os.walk(self.key_dir)
                for entry in dirs + files
            }
            infos[name] = _make_job_info(JobStatus.notStarted)
            return name

        self.mgr.reset_mock()
        self.mgr.get_job.side_effect = get_job
        self.mgr.get_job_info.side_effect = lambda job: infos[job]
        self.mgr.get_job_logs.return_value = ""
        self.mgr.schedule_job.side_effect = schedule_job

    @contextlib.contextmanager
    def _mode(self, storage, volume="host", **settings):
        """Run the app in a storage mode and on a volume type."""
        settings = {
            "STORAGE_ENV": storage,
            "PFCON_INNETWORK": storage != "zipfile",
            "COMPUTE_VOLUME_TYPE": volume,
            "CONTAINER_ENV": VOLUMES[volume],
            "STOREBASE": HOST_STOREBASE,
            "CONTAINER_USER": "1234:5678",
            **settings,
        }
        with mock.patch.dict(self.app.state.config, settings):
            yield

    def _url(self, endpoint, **values):
        return self.app.url_path_for(f"api.{endpoint}", **values)

    def _post(self, step, **data):
        data = {"jid": "jid-1", **REQUESTS[step], **data}
        files = None
        if step == "plugin" and not self.app.state.config["PFCON_INNETWORK"]:
            files = {"data_file": ("data.zip", _zip_of("in.txt"))}
        url = self._url(f"{step}joblist")
        return self.client.post(url, data=data, files=files, headers=self.headers)

    def _get_output(self, path=None):
        query = {} if path is None else {"job_output_path": path}
        return self.client.get(
            self._url("pluginjobfile", job_id="jid-1"),
            params=query,
            headers=self.headers,
        )

    def _write(self, *paths):
        for path in paths:
            path = os.path.join(self.tmpdir, path)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write("data")


def _zip_of(name):
    """Return a zip of one file."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as job_zip:
        job_zip.writestr(name, "data")
    buffer.seek(0)
    return buffer


def _mounts(volume, input_dir, output_dir):
    """Return a job's mounts, of folders that are relative to the storeBase."""

    def source(folder):
        if volume == "kubernetes_pvc" or folder is None:
            return folder
        return f"{HOST_STOREBASE}/{folder}" if folder else HOST_STOREBASE

    return {
        "inputdir_source": source(input_dir),
        "inputdir_target": "/share/incoming",
        "outputdir_source": source(output_dir),
        "outputdir_target": "/share/outgoing",
    }


class TestScheduledJobs(JobStepsTestBase):
    """Tests of the whole job that each step schedules."""

    DONE = JobStatus.finishedSuccessfully

    def _scheduled(self, step, **data):
        """Post a step whose turn it is, and return its job by argument name."""
        shutil.rmtree(self.key_dir, ignore_errors=True)
        self._write("key-jid-1/x")
        before = {"plugin": ["copy"], "upload": ["copy", "plugin"]}
        self._jobs_there(**dict.fromkeys(before.get(step, []), self.DONE))
        response = self._post(step, **data)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()["compute"]["jid"], "jid-1")
        self.mgr.schedule_job.assert_called_once()
        args, kwargs = self.mgr.schedule_job.call_args
        names = ("image", "cmd", "name", "resources", "env", "uid", "gid", "mounts")
        return {**dict(zip(names, args, strict=True)), **kwargs}

    def test_a_copy_upload_or_delete_job(self):
        """A delete job only empties a folder: it gets no storage key and no network."""
        for storage, volume, step in (
            (storage, volume, step)
            for storage, (copies, uploads) in STORAGES.items()
            for volume in VOLUMES
            for step in ("copy", "upload", "delete")
            if {"copy": copies, "upload": uploads, "delete": True}[step]
        ):
            moves_files = step != "delete"
            on_service = moves_files and storage != "fslink"
            # the fslink copy reads the client's files where they are
            input_dir = "" if (step, storage) == ("copy", "fslink") else None
            with self.subTest(step, storage=storage, volume=volume):
                with self._mode(storage, volume):
                    job = self._scheduled(step)
                self.assertEqual(
                    job,
                    {
                        "image": "ghcr.io/fnndsc/pfconopjob:test",
                        "cmd": f"python -m pfcon.{step}_worker /share/outgoing".split(),
                        "name": f"jid-1-{step}",
                        "resources": OP_JOB_RESOURCES,
                        "env": WORKER_ENV[storage] if moves_files else [],
                        "uid": os.getuid(),
                        "gid": os.getgid(),
                        "mounts": _mounts(volume, input_dir, "key-jid-1"),
                        "extra_labels": {"job_type": step},
                        "networks": ["its-net"]
                        if on_service and VOLUMES[volume] == "docker"
                        else None,
                        "restartable": True,
                    },
                )
                filename, params = WORKER_PARAMS[step]
                self.assertIn(filename, self.staged)
                if moves_files:
                    params = {**params, "storage_env": storage}
                with open(os.path.join(self.key_dir, filename)) as f:
                    self.assertEqual(json.load(f), params)

    def test_a_plugin_job(self):
        """It finds its input and output at the same two paths in every storage mode."""
        staged = ("key-jid-1/incoming", "key-jid-1/outgoing")
        folders = {
            "fslink": ("key-jid-1/incoming", "home/foo/out"),
            "filesystem": ("home/foo/in", "home/foo/out"),
        }
        for storage in STORAGES:
            for volume in VOLUMES:
                with self.subTest(storage, volume=volume):
                    with self._mode(storage, volume):
                        job = self._scheduled("plugin")
                    if storage not in folders:
                        self.assertIn("outgoing", self.staged)
                    if storage == "zipfile":
                        self.assertIn("incoming/in.txt", self.staged)
                    self.assertEqual(
                        job,
                        {
                            "image": "fnndsc/pl-app",
                            "cmd": "python3 app --dir /share/incoming --level 1 "
                            "/share/incoming /share/outgoing".split(),
                            "name": "jid-1",
                            "resources": {
                                "number_of_workers": 2,
                                "cpu_limit": 1000,
                                "memory_limit": 200,
                                "gpu_limit": 1,
                            },
                            "env": ["A=1", "B=x=y"],
                            "uid": 1234,
                            "gid": 5678,
                            "mounts": _mounts(volume, *folders.get(storage, staged)),
                            "extra_labels": {"job_type": "plugin"},
                            "networks": None,
                            "restartable": False,
                        },
                    )

    def test_a_plugin_job_of_thousands_of_arguments(self):
        """The form is URL-encoded with fslink, and multipart with zipfile."""
        flags = [f"--flag{i}" for i in range(4998)]
        expected = "python3 app --dir /share/incoming".split()
        expected += [*flags, "/share/incoming", "/share/outgoing"]
        for storage in ("fslink", "zipfile"):
            with self.subTest(storage), self._mode(storage):
                job = self._scheduled("plugin", args=["--dir", "/a/path", *flags])
                self.assertEqual(job["cmd"], expected)

    def test_a_plugin_may_write_its_staged_output(self):
        """It runs as CONTAINER_USER, and pfcon made the folder."""
        for storage in ("swift", "s3"):
            with self.subTest(storage), self._mode(storage):
                self._scheduled("plugin")
                outgoing = os.path.join(self.key_dir, "outgoing")
                self.assertEqual(stat.S_IMODE(os.stat(outgoing).st_mode), 0o777)
                os.rmdir(outgoing)

    def test_a_plugin_that_comes_too_early_leaves_nothing_behind(self):
        for storage in ("swift", "s3"):
            with self.subTest(storage), self._mode(storage):
                self._jobs_there()
                self.assertEqual(self._post("plugin").status_code, 409)
                self.assertFalse(os.path.exists(self.key_dir))

    def test_an_op_job_needs_the_setting_of_its_image(self):
        """The answer names the setting that is missing."""
        self._write("key-jid-1/x")
        logging.disable(logging.CRITICAL)
        for step in ("copy", "upload", "delete"):
            self._jobs_there(plugin=JobStatus.finishedSuccessfully)
            with self.subTest(step), self._mode("swift", PFCON_OP_IMAGE=""):
                response = self._post(step)
                self.assertEqual(response.status_code, 500)
                self.assertIn("PFCON_OP_IMAGE", response.json()["message"])
                self.mgr.schedule_job.assert_not_called()

    def test_home_is_set_when_the_settings_say_so(self):
        with self._mode("fslink", ENABLE_HOME_WORKAROUND=True):
            self.assertEqual(
                self._scheduled("plugin")["env"], ["A=1", "B=x=y", "HOME=/tmp"]
            )

    def test_home_is_set_once_for_each_job_without_an_environment(self):
        with self._mode("fslink", ENABLE_HOME_WORKAROUND=True):
            for _ in range(3):
                job = self._scheduled("plugin", env=[])
                self.assertEqual(job["env"], ["HOME=/tmp"])


class TestServerInfo(JobStepsTestBase):
    """Tests that a client can rely on the server's info to know the steps it needs."""

    def test_every_list_tells_the_steps_and_the_service_of_the_storage(self):
        services = {
            "swift": {"swift_auth_url": "http://swift:8080/auth/v1.0"},
            "s3": {"s3_endpoint_url": "http://s3:9000"},
        }
        for storage, (copies, uploads) in STORAGES.items():
            for step, volume in zip(REQUESTS, (*VOLUMES, "host"), strict=True):
                with self.subTest(storage, step=step), self._mode(storage, volume):
                    url = self._url(f"{step}joblist")
                    info = self.client.get(url, headers=self.headers).json()
                    self.assertEqual(
                        info,
                        {
                            "server_version": self.app.state.config["SERVER_VERSION"],
                            "pfcon_innetwork": storage != "zipfile",
                            "storage_env": storage,
                            "requires_copy_job": copies,
                            "requires_upload_job": uploads,
                            "container_env": VOLUMES[volume],
                            "compute_volume_type": volume,
                            **services.get(storage, {}),
                        },
                    )

    def test_pfcon_skips_the_steps_that_it_does_not_require(self):
        """A skipped step succeeds at once, as a delete job without a folder does."""
        for storage, (copies, uploads) in STORAGES.items():
            for step, needed in (
                ("copy", copies),
                ("upload", uploads),
                ("delete", False),
            ):
                with self.subTest(storage, step=step), self._mode(storage):
                    if step == "upload" and needed:
                        os.makedirs(self.key_dir, exist_ok=True)
                    self._jobs_there(plugin=JobStatus.finishedSuccessfully)
                    response = self._post(step)
                    self.assertEqual(response.status_code, 201)
                    self.assertEqual(self.mgr.schedule_job.called, needed)
                    skipped = {
                        "jid": "jid-1",
                        "image": "",
                        "cmd": "",
                        "status": "finishedSuccessfully",
                        "message": f"{step}Skipped",
                        "timestamp": "",
                        "logs": "",
                    }
                    if not needed:
                        self.assertEqual(response.json(), {"compute": skipped})
                    shutil.rmtree(self.key_dir, ignore_errors=True)


class TestPluginOutput(JobStepsTestBase):
    """Tests of the output of a plugin job, as each storage mode sends it."""

    #: each storage, with the class that reads an output whose path the client gives
    STORAGE_CLASSES = {
        "fslink": "FSLinkStorage",
        "filesystem": "FileSystemStorage",
        "swift": "SwiftStorage",
        "s3": "S3Storage",
        "zipfile": "ZipFileStorage",
    }

    def test_a_list_of_the_files(self):
        """The client fetches them itself, from its own storage."""
        self._write("home/foo/out/sub/a.txt", "key-jid-1/outgoing/sub/a.txt")
        for storage in ("fslink", "filesystem", "swift", "s3"):
            with self.subTest(storage), self._mode(storage):
                response = self._get_output("/home/foo/out")
                self.assertEqual(response.status_code, 200)
                listing = {
                    "job_output_path": "home/foo/out",
                    "rel_file_paths": ["sub/a.txt"],
                }
                self.assertEqual(json.loads(response.content), listing)
                self._assert_sent_as(response, "json")

    def test_a_zip_of_the_files(self):
        """Swift and S3 send one when the client names no path."""
        self._write("key-jid-1/outgoing/sub/a.txt")
        for storage, path in (
            ("zipfile", None),
            ("zipfile", "home/foo/out"),
            ("swift", None),
            ("s3", ""),
        ):
            with self.subTest(storage, path=path), self._mode(storage):
                response = self._get_output(path)
                self.assertEqual(response.status_code, 200)
                with zipfile.ZipFile(io.BytesIO(response.content)) as job_zip:
                    self.assertEqual(job_zip.namelist(), ["sub/a.txt"])
                    self.assertEqual(job_zip.read("sub/a.txt"), b"data")
                self._assert_sent_as(response, "zip")

    def _assert_sent_as(self, response, extension):
        self.assertEqual(response.headers["content-type"], f"application/{extension}")
        self.assertEqual(
            response.headers["Content-Disposition"],
            f"attachment; filename=jid-1.{extension}",
        )

    def test_the_output_of_a_job_that_is_not_there(self):
        for storage, path in (
            ("fslink", "home/foo/out"),
            ("filesystem", "home/foo/out"),
            ("swift", None),
            ("swift", "home/foo/out"),
            ("s3", None),
            ("s3", "home/foo/out"),
            ("zipfile", None),
        ):
            with self.subTest(storage, path=path), self._mode(storage):
                self.assertEqual(self._get_output(path).status_code, 404)
                self.assertFalse(os.path.exists(self.key_dir))

    def test_a_job_that_wrote_nothing(self):
        """The folder of its output may not be there."""
        for storage, path in (("swift", "a/b"), ("s3", "a/b"), ("zipfile", None)):
            with self.subTest(storage), self._mode(storage):
                os.makedirs(self.key_dir, exist_ok=True)
                self.assertEqual(self._get_output(path).status_code, 200)
                os.rmdir(os.path.join(self.key_dir, "outgoing"))

    def test_an_error_of_the_storage(self):
        """Its own HTTP error goes through. Any other one is a 500 that says why."""
        self._write("home/foo/out/a.txt", "key-jid-1/outgoing/a.txt")
        errors = (
            (HTTPException(404, "gone"), 404, "gone"),
            (OSError("no disk"), 500, "no disk"),
        )
        logging.disable(logging.CRITICAL)
        for storage, class_name in self.STORAGE_CLASSES.items():
            for error, status, message in errors:
                broken = mock.MagicMock()
                broken.get_data.side_effect = error
                broken.get_output_metadata.side_effect = error
                with (
                    self.subTest(storage, status=status),
                    self._mode(storage),
                    mock.patch(f"pfcon.resources.{class_name}", return_value=broken),
                ):
                    response = self._get_output("home/foo/out")
                    self.assertEqual(response.status_code, status)
                    self.assertEqual(response.json()["message"], message)

    def test_an_error_of_the_storage_is_logged_with_its_traceback(self):
        self._write("key-jid-1/outgoing/a.txt")
        logging.disable(logging.NOTSET)
        broken = mock.MagicMock()
        broken.get_data.side_effect = OSError("no disk")
        with (
            self._mode("zipfile"),
            mock.patch("pfcon.resources.ZipFileStorage", return_value=broken),
            self.assertLogs("pfcon.resources", "ERROR") as logs,
        ):
            self.assertEqual(self._get_output().status_code, 500)
        self.assertIn("OSError: no disk", logs.output[0])


class TestSharedFolders(JobStepsTestBase):
    """Tests of the folders that a client shares with pfcon, in the storeBase itself."""

    NOT_PLAIN = ("/", "//", ".", "..", "../outside", "home/foo/../bar", "home//bar")

    def test_an_output_is_listed_at_a_plain_path_only(self):
        """An fslink list deletes links, and those outside a job's output are CUBE's."""
        self._write("home/bar/a.chrislink")
        for storage in ("fslink", "filesystem"):
            for path in self.NOT_PLAIN:
                with self.subTest(storage, path=path), self._mode(storage):
                    response = self._get_output(path)
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(
                        response.json()["message"],
                        f"job_output_path: Invalid path: {path}",
                    )
        self.assertTrue(os.path.exists(f"{self.tmpdir}/home/bar/a.chrislink"))

    def test_a_plugin_mounts_plain_paths_only(self):
        """With another path, it could write to every user's files, or read them."""
        for storage, field in (
            ("fslink", "output_dir"),
            ("filesystem", "output_dir"),
            ("filesystem", "input_dirs"),
        ):
            for path in ("", *self.NOT_PLAIN):
                self._jobs_there(copy=JobStatus.finishedSuccessfully)
                with self.subTest(storage, field=field, path=path), self._mode(storage):
                    response = self._post("plugin", **{field: path})
                    self.assertEqual(response.status_code, 400)
                    message = f"{field}: Invalid path: {path}"
                    if field == "output_dir" and not path:
                        # FastAPI takes an empty field of a form for a missing one
                        message = "output_dir: field is required"
                    self.assertEqual(response.json()["message"], message)
                    self.mgr.schedule_job.assert_not_called()

    def test_a_folder_may_have_dots_in_its_name(self):
        self._write("home/foo/.out/a..b/c.txt")
        with self._mode("fslink"):
            self.assertEqual(self._get_output("home/foo/.out/a..b").status_code, 200)

    def test_swift_and_s3_take_any_path(self):
        """It only names objects there: the plugin writes to the job's folder."""
        for storage in ("swift", "s3"):
            with self.subTest(storage), self._mode(storage):
                self._jobs_there(copy=JobStatus.finishedSuccessfully)
                response = self._post("plugin", output_dir="/")
                self.assertEqual(response.status_code, 201)
                mounts = self.mgr.schedule_job.call_args.args[7]
                outgoing = f"{HOST_STOREBASE}/key-jid-1/outgoing"
                self.assertEqual(mounts["outputdir_source"], outgoing)
                self.assertEqual(self._get_output("a/../b").status_code, 200)


class TestPluginRequest(JobStepsTestBase):
    """Tests of what the request of a plugin job must hold, and of its data."""

    def test_a_missing_folder_is_refused(self):
        for storage, field in (
            ("filesystem", "input_dirs"),
            ("filesystem", "output_dir"),
            ("fslink", "output_dir"),
            ("swift", "output_dir"),
        ):
            with self.subTest(storage, field=field), self._mode(storage):
                response = self._post("plugin", **{field: []})
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    response.json()["message"], f"{field}: field is required"
                )

    def test_an_env_without_a_value_is_refused(self):
        with self._mode("fslink"):
            self.assertEqual(self._post("plugin", env=["A"]).status_code, 400)

    def test_the_data_tells_the_input_that_pfcon_staged(self):
        self._write("home/foo/in/a.txt", "home/foo/in/b.txt")
        for storage, nfiles in (("filesystem", 2), ("zipfile", 1)):
            with self.subTest(storage), self._mode(storage):
                self._jobs_there()
                self.assertEqual(self._post("plugin").json()["data"]["nfiles"], nfiles)
                # the job is there by now, so nothing is staged again
                self.assertEqual(self._post("plugin").json()["data"], {})


class TestJobId(JobStepsTestBase):
    """Tests of the id that a client gives a run: it names a folder and the jobs."""

    def test_one_that_cannot_name_a_job_is_refused(self):
        """With a slash, pfcon would write to a folder that is not the run's."""
        for step in REQUESTS:
            for job_id in (
                "",
                "/",
                "..",
                ".x",
                "-x",
                "a/b",
                "x/../home",
                "a b",
                "a\n",
                "a/",
                "_x",
                "a:b",
                "é",
                "aé",
            ):
                self._jobs_there()
                with self.subTest(step, job_id=job_id), self._mode("fslink"):
                    response = self._post(step, jid=job_id)
                    self.assertEqual(response.status_code, 400)
                    # FastAPI takes an empty field of a form for a missing one
                    problem = f"Invalid job id: {job_id}" if job_id else MISSING
                    self.assertEqual(response.json()["message"], {"jid": problem})
                    self.assertEqual(os.listdir(self.tmpdir), [])
                    self.assertEqual(self.mgr.mock_calls, [])

    def test_a_request_without_a_jid_is_refused(self):
        for step in REQUESTS:
            with self.subTest(step), self._mode("fslink"):
                self.assertEqual(self._post(step, jid=[]).status_code, 400)

    def test_any_other_one_is_taken(self):
        """The slashes before it are dropped."""
        for sent, job_id in (
            ("chris-jid-12", "chris-jid-12"),
            ("7", "7"),
            ("A_b.c", "A_b.c"),
            ("a..b", "a..b"),
            ("//jid-1", "jid-1"),
        ):
            with self.subTest(sent), self._mode("fslink"):
                compute = self._post("copy", jid=sent).json()["compute"]
                self.assertEqual(compute["jid"], job_id)
                self.assertEqual(
                    self.mgr.schedule_job.call_args.args[2], f"{job_id}-copy"
                )

    def test_the_routes_of_one_run_take_no_slash(self):
        """They need no check: an encoded slash matches no route."""
        for url in (
            self._url("pluginjobfile", job_id="jid-1"),
            *(self._url(f"{step}job", job_id="jid-1") for step in REQUESTS),
        ):
            url = url.replace("jid-1", "x%2F..%2Fhome")
            for request in (self.client.get, self.client.delete):
                with self.subTest(url):
                    response = request(url, headers=self.headers)
                    self.assertEqual(response.status_code, 404)
        self.assertEqual(self.mgr.mock_calls, [])


class TestJobFolderRemoval(JobStepsTestBase):
    """Tests of the job's folder, which its delete job empties but cannot remove."""

    def _get_delete_job(self, status):
        self._jobs_there(delete=status)
        url = self._url("deletejob", job_id="jid-1")
        return self.client.get(url, headers=self.headers)

    def test_it_goes_once_the_delete_job_has_succeeded(self):
        for status in JobStatus:
            with self.subTest(status):
                os.makedirs(self.key_dir, exist_ok=True)
                response = self._get_delete_job(status)
                self.assertEqual(response.json()["compute"]["status"], status.value)
                there = os.path.exists(self.key_dir)
                self.assertEqual(there, status != JobStatus.finishedSuccessfully)

    def test_one_that_is_gone_already_is_no_failure(self):
        """A client can ask for the status again."""
        logging.disable(logging.NOTSET)
        self._jobs_there(delete=JobStatus.finishedSuccessfully)
        url = self._url("deletejob", job_id="jid-1")
        with self.assertNoLogs("pfcon", "WARNING"):
            self.assertEqual(
                self.client.get(url, headers=self.headers).status_code, 200
            )

    def test_one_that_still_holds_files_stays(self):
        """The client still gets the job's status, and pfcon logs a warning."""
        self._write("key-jid-1/a.txt")
        logging.disable(logging.NOTSET)
        with self.assertLogs("pfcon", "WARNING"):
            response = self._get_delete_job(JobStatus.finishedSuccessfully)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(os.path.exists(os.path.join(self.key_dir, "a.txt")))


class TestRefusedJob(JobStepsTestBase):
    def test_it_is_logged_once(self):
        """Even with a 404, as when the namespace of the jobs is not there."""
        self._write("key-jid-1/x")
        logging.disable(logging.NOTSET)
        for status in (403, 404, 503):
            for step, before in (
                ("copy", {}),
                ("plugin", {"copy": JobStatus.finishedSuccessfully}),
                ("upload", {"plugin": JobStatus.finishedSuccessfully}),
                ("delete", {}),
            ):
                self._jobs_there(**before)
                self.mgr.schedule_job.side_effect = ManagerException("why", status)
                with (
                    self.subTest(step, status=status),
                    self._mode("swift"),
                ):
                    with self.assertLogs("pfcon", "WARNING") as logs:
                        response = self._post(step)
                    self.assertEqual(response.status_code, status)
                    self.assertEqual(response.json(), {"message": "why"})
                    (line,) = logs.output
                    self.assertEqual(
                        line,
                        "WARNING:pfcon.base_resources:"
                        f"POST /api/v1/{step}jobs/ for 'jid-1' failed: why",
                    )


class TestFailedStatusRequest(JobStepsTestBase):
    """Tests of the log of a request for the status of a job."""

    def test_an_error_of_the_cluster_is_logged(self):
        logging.disable(logging.NOTSET)
        self.mgr.get_job.side_effect = ManagerException("why", 503)
        url = self._url("copyjob", job_id="jid-1")
        with self.assertLogs("pfcon", "WARNING") as logs:
            self.assertEqual(
                self.client.get(url, headers=self.headers).status_code, 503
            )
        self.assertEqual(len(logs.output), 1)

    def test_a_body_that_cannot_be_read_does_not_hide_the_error(self):
        """Only a POST names its job in a form, so pfcon reads no other form."""
        logging.disable(logging.NOTSET)
        self.mgr.get_job.side_effect = ManagerException("why", 503)
        url = self._url("copyjob", job_id="jid-1")
        headers = {**self.headers, "Content-Type": "multipart/form-data"}
        with self.assertLogs("pfcon", "WARNING") as logs:
            response = self.client.get(url, headers=headers)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(len(logs.output), 1)

    def test_a_head_request_for_a_missing_job_is_not_logged(self):
        """Like a GET: clients often ask for a job that is not there."""
        logging.disable(logging.NOTSET)
        for step in REQUESTS:
            url = self._url(f"{step}job", job_id="jid-1")
            with self.subTest(step), self.assertNoLogs("pfcon", "WARNING"):
                response = self.client.head(url, headers=self.headers)
                self.assertEqual(response.status_code, 404)
