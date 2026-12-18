"""Unit tests of the copy and upload workers, and of the storage their environment sets.

They run the workers' code in this process, on a temporary key dir and storeBase, and
on an object store in memory. The integration suites run them as jobs.
"""

import json
import os
from unittest import TestCase, mock

import pytest

import pfcon.copy_worker as cw
import pfcon.delete_worker as dw
import pfcon.upload_worker as uw
from pfcon.storage.s3_storage import S3Storage
from pfcon.storage.swift_storage import SwiftStorage
from pfcon.storage.worker_storage import SWIFT_TIMEOUT, object_storage_from_env

from storage.memory_storage import MemoryStorage

SWIFT_ENV = {
    "SWIFT_AUTH_URL": "http://swift:8080/auth/v1.0",
    "SWIFT_USERNAME": "chris:chris1234",
    "SWIFT_KEY": "testing",
    "SWIFT_CONTAINER_NAME": "users",
}
S3_ENV = {
    "S3_ENDPOINT_URL": "http://minio:9000",
    "S3_ACCESS_KEY": "minioadmin",
    "S3_SECRET_KEY": "minioadmin",
    "S3_BUCKET_NAME": "users",
}


class TestCopyWorkerExitOnFailure(TestCase):
    """Lock in copy_worker.main()'s contract: a failed copy exits with status 1.

    The compute manager then records finishedWithError, and CUBE refuses to schedule
    the plugin job. Since #191 the worker takes the key dir alone: its upload and
    delete subcommands and its copy keyword were removed. Since v6.0.0 pfcon has run
    only the bare copy_worker, upload_worker and delete_worker commands.
    """

    def run_main(self, *args):
        """Run the worker with the arguments given, and return its exit status."""
        with (
            mock.patch("sys.argv", ["copy_worker", *args]),
            self.assertRaises(SystemExit) as exited,
        ):
            cw.main()
        return exited.exception.code

    def test_a_copy_that_fails_exits_1(self):
        with mock.patch.object(cw, "do_copy", side_effect=RuntimeError("boom")):
            self.assertEqual(self.run_main("/tmp/nonexistent"), 1)

    def test_a_subcommand_or_no_key_dir_exits_1_without_a_copy(self):
        for args in (
            ("copy", "/tmp/x"),
            ("upload", "/tmp/x"),
            ("delete", "/tmp/x"),
            (),
        ):
            with (
                self.subTest(args=args),
                mock.patch.object(cw, "do_copy") as do_copy,
                mock.patch("sys.stderr"),
            ):
                self.assertEqual(self.run_main(*args), 1)
                do_copy.assert_not_called()


@pytest.mark.parametrize(
    ("worker", "operation", "name"),
    [(uw, "do_upload", "Upload"), (dw, "do_delete", "Delete")],
    ids=["upload", "delete"],
)
def test_an_upload_or_delete_that_fails_exits_1_and_logs_why(
    worker, operation, name, caplog
):
    # as a failed copy does: the job's logs then show which worker failed, and why
    with (
        mock.patch.object(worker, operation, side_effect=RuntimeError("boom")),
        mock.patch("sys.argv", ["worker", "/tmp/nonexistent"]),
        pytest.raises(SystemExit) as exited,
    ):
        worker.main()

    assert exited.value.code == 1
    assert f"{name} worker failed for /tmp/nonexistent" in caplog.text
    assert "RuntimeError: boom" in caplog.text


def write_params(key_dir, name, **params):
    """Write the parameters of an op job in its key dir."""
    key_dir.mkdir(parents=True, exist_ok=True)
    (key_dir / name).write_text(json.dumps(params))


def test_an_fslink_copy_fetches_the_input_from_the_storebase(tmp_path):
    storebase, key_dir = tmp_path / "storeBase", tmp_path / "key-jid-1"
    (storebase / "home/u/in/sub").mkdir(parents=True)
    (storebase / "home/u/in/sub/a.txt").write_text("a")
    write_params(
        key_dir,
        "job_params.json",
        jid="jid-1",
        storage_env="fslink",
        input_dirs=["home/u/in"],
        output_dir="/home/u/out/",
    )

    with mock.patch.object(cw, "STOREBASE", str(storebase)):
        cw.do_copy(str(key_dir))

    assert (key_dir / "incoming/sub/a.txt").read_text() == "a"
    assert not (key_dir / "outgoing").exists()  # the plugin writes the output in place


@pytest.mark.parametrize("storage_env", ["swift", "s3"])
def test_an_object_storage_copy_fetches_the_input_and_makes_the_outgoing_folder(
    tmp_path, storage_env
):
    key_dir = tmp_path / "key-jid-1"
    write_params(
        key_dir,
        "job_params.json",
        jid="jid-1",
        storage_env=storage_env,
        input_dirs=["home/u/in"],
        output_dir="home/u/out",
    )
    storage = in_memory(storage_env, "home/u/in/a.txt")

    with mock.patch.object(cw, "object_storage_from_env", return_value=storage) as made:
        cw.do_copy(str(key_dir))

    made.assert_called_once_with(storage_env)
    assert (key_dir / "incoming/a.txt").read_text() == "home/u/in/a.txt"
    assert (key_dir / "outgoing").is_dir()


@pytest.mark.parametrize("storage_env", ["swift", "s3"])
def test_the_upload_worker_sends_the_output_to_the_storage_its_environment_sets(
    tmp_path, storage_env
):
    key_dir = tmp_path / "key-jid-1"
    (key_dir / "outgoing").mkdir(parents=True)
    (key_dir / "outgoing/a.txt").write_text("a")
    write_params(
        key_dir,
        "upload_params.json",
        jid="jid-1",
        job_output_path="home/u/out",
        storage_env=storage_env,
    )
    storage = in_memory(storage_env)

    with (
        mock.patch("sys.argv", ["upload_worker", str(key_dir)]),
        mock.patch.object(uw, "object_storage_from_env", return_value=storage) as made,
    ):
        uw.main()

    made.assert_called_once_with(storage_env)
    assert storage.manager.objects == {"home/u/out/a.txt": b"a"}


def in_memory(storage_env, *paths):
    """Return the storage that a job's environment sets, on a store in memory."""
    env = SWIFT_ENV if storage_env == "swift" else S3_ENV
    with mock.patch.dict(os.environ, env, clear=True):
        storage = object_storage_from_env(storage_env)
    storage.manager = MemoryStorage(*paths)
    return storage


def test_the_swift_settings_come_from_the_environment_with_a_timeout():
    with mock.patch.dict(os.environ, SWIFT_ENV, clear=True):
        storage = object_storage_from_env("swift")

    assert type(storage) is SwiftStorage
    assert storage.manager.container_name == "users"
    assert storage.manager.conn_params == {
        "user": "chris:chris1234",
        "key": "testing",
        "authurl": "http://swift:8080/auth/v1.0",
        "timeout": SWIFT_TIMEOUT,
    }
    assert SWIFT_TIMEOUT == 60


def test_the_s3_settings_come_from_the_environment_in_us_east_1_by_default():
    with mock.patch.dict(os.environ, S3_ENV, clear=True):
        storage = object_storage_from_env("s3")
    with mock.patch.dict(os.environ, {**S3_ENV, "S3_REGION_NAME": "eu-west-1"}):
        in_region = object_storage_from_env("s3")

    assert type(storage) is S3Storage
    assert storage.manager.bucket_name == "users"
    assert storage.manager.conn_params == {
        "endpoint_url": "http://minio:9000",
        "access_key": "minioadmin",
        "secret_key": "minioadmin",
        "region_name": "us-east-1",
    }
    assert in_region.manager.conn_params["region_name"] == "eu-west-1"


@pytest.mark.parametrize("storage_env", ["fslink", "zipfile", ""])
def test_a_mode_without_object_storage_is_refused(storage_env):
    with pytest.raises(ValueError, match="Unsupported storage_env"):
        object_storage_from_env(storage_env)
