"""Unit tests of the copy, upload and delete workers, and of the storage they use.

Most run the workers' code in this process, on a temporary key dir and storeBase, and on
an object store in memory. Those of how a worker ends run it in a process of its own.
The integration suites run the workers as jobs.
"""

import contextlib
import json
import os
import subprocess
import sys
import time
import tracemalloc
from unittest import TestCase, mock

import pytest

import pfcon.copy_worker as cw
import pfcon.delete_worker as dw
import pfcon.upload_worker as uw
from pfcon.storage.s3_storage import S3Storage
from pfcon.storage.swift_storage import SwiftStorage
from pfcon.storage.worker_storage import SWIFT_TIMEOUT, object_storage_from_env
from pfcon.worker import TERMINATED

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


@pytest.fixture(autouse=True)
def no_end_on_sigterm():
    """Keep a worker that runs in this process from ending it on a SIGTERM."""
    with mock.patch("pfcon.worker._end_on_sigterm"):
        yield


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
    [
        (cw, "do_copy", "Copy"),
        (uw, "do_upload", "Upload"),
        (dw, "do_delete", "Delete"),
    ],
    ids=["copy", "upload", "delete"],
)
def test_a_worker_that_fails_exits_1_and_logs_why(worker, operation, name, caplog):
    # the job's logs then show which worker failed, and why
    with (
        mock.patch.object(worker, operation, side_effect=RuntimeError("boom")),
        mock.patch("sys.argv", ["worker", "/tmp/nonexistent"]),
        pytest.raises(SystemExit) as exited,
    ):
        worker.main()

    assert exited.value.code == 1
    assert f"{name} worker failed for /tmp/nonexistent" in caplog.text
    assert "RuntimeError: boom" in caplog.text


# a worker whose work is 8 transfers of a minute each, as many as a real one has at once
BUSY_WORKER = """
import os, sys, time
import pfcon.{step}_worker as worker
from pfcon.storage.storagemanager import each_at_once

def transfer(number):
    os.write(1, b"transfer\\n")
    time.sleep(60)

worker.do_{step} = lambda key_dir: each_at_once(transfer, ((n,) for n in range(8)), 8)
sys.argv = ["{step}_worker", "/share/outgoing"]
worker.main()
"""


@contextlib.contextmanager
def busy_worker(step):
    """Run a worker in a process of its own, until its 8 transfers are under way."""
    worker = subprocess.Popen(
        [sys.executable, "-c", BUSY_WORKER.format(step=step)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        for _ in range(8):
            assert worker.stdout.readline() == "transfer\n"
        yield worker
    finally:
        worker.kill()


@pytest.mark.parametrize("step", ["copy", "upload", "delete"])
def test_a_worker_ends_on_a_sigterm_without_waiting_for_its_transfers(step):
    with busy_worker(step) as worker:
        start = time.monotonic()
        worker.terminate()
        _, errors = worker.communicate(timeout=10)

    # a process that does nothing about the signal ends with -15, or not at all when it
    # is process 1 of a container
    assert worker.returncode == TERMINATED == 143
    assert time.monotonic() - start < 2
    assert errors.endswith("Ended by a SIGTERM\n")


def test_a_worker_whose_log_nobody_reads_ends_on_a_sigterm():
    with busy_worker("copy") as worker:
        worker.stderr.close()
        worker.terminate()
        assert worker.wait(timeout=10) == TERMINATED


@pytest.mark.parametrize("step", ["copy", "upload", "delete"])
def test_a_worker_ends_by_itself_and_logs(tmp_path, step):
    # its thread that waits for a SIGTERM must not keep the process
    done = subprocess.run(
        [sys.executable, "-m", f"pfcon.{step}_worker", str(tmp_path)],
        capture_output=True,
        text=True,
        timeout=20,
    )

    # in an empty folder nothing is left to delete, and the others miss their parameters
    code, log = (0, "[INFO] Nothing") if step == "delete" else (1, "[ERROR]")
    assert (done.returncode, log in done.stderr) == (code, True), done.stderr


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
        cw.do_copy(str(key_dir))  # tried again, it finds both folders there

    made.assert_called_with(storage_env)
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


@pytest.mark.parametrize("page_size", [1, 2, 10000])
def test_a_delete_job_empties_the_key_dir_a_page_of_names_at_a_time(
    tmp_path, page_size
):
    key_dir, kept = tmp_path / "key-jid-1", tmp_path / "kept"
    kept.mkdir()
    (kept / "f.txt").write_text("not the job's")
    for step in ("job", "upload", "delete"):
        write_params(key_dir, f"{step}_params.json", jid="jid-1")
    (key_dir / cw.UNFINISHED).touch()  # its copy was cut short
    for folder in ("incoming", "outgoing"):
        for i in range(5):
            (key_dir / folder / f"d{i}/sub").mkdir(parents=True)
            (key_dir / folder / f"d{i}/sub/f.txt").write_text("f")
            (key_dir / folder / f"{i}.txt").write_text("f")
    # a plugin may write symbolic links, which go without what they point to
    os.symlink(kept, key_dir / "outgoing/folder_link")
    os.symlink(kept / "f.txt", key_dir / "outgoing/file_link")
    os.symlink("nowhere", key_dir / "outgoing/dangling")

    with mock.patch("pfcon.storage.plain_fs.PAGE_SIZE", page_size):
        dw.do_delete(str(key_dir))

    assert list(key_dir.iterdir()) == []
    assert (kept / "f.txt").read_text() == "not the job's"


def test_an_upload_cut_short_is_started_again_without_what_is_stored(tmp_path):
    key_dir = tmp_path / "key-jid-1"
    (key_dir / "outgoing").mkdir(parents=True)
    for name in ("a.txt", "b.txt"):
        (key_dir / "outgoing" / name).write_text(name)
    params = {"jid": "jid-1", "job_output_path": "home/u/out", "storage_env": "s3"}
    write_params(key_dir, "upload_params.json", **params)
    storage = in_memory("s3", "home/u/out/a.txt")  # the first try sent this one

    with mock.patch.object(uw, "object_storage_from_env", return_value=storage):
        uw.do_upload(str(key_dir))
        uw.do_upload(str(key_dir))  # Kubernetes may start it again once it has ended

    assert storage.manager.objects == {
        "home/u/out/a.txt": b"home/u/out/a.txt",
        "home/u/out/b.txt": b"b.txt",
    }


@pytest.mark.parametrize("removals", range(7))
def test_a_delete_job_killed_at_any_step_is_started_again(tmp_path, removals):
    key_dir = tmp_path / "key-jid-1"
    for step in ("job", "upload", "delete"):
        write_params(key_dir, f"{step}_params.json", jid="jid-1")
    (key_dir / cw.UNFINISHED).touch()
    (key_dir / "incoming").mkdir()
    (key_dir / "outgoing").mkdir()
    done = []

    def killed_after(remove):
        def wrapper(path):
            if len(done) == removals:
                raise KeyboardInterrupt  # no handler of the worker catches it
            done.append(path)
            remove(path)

        return wrapper

    with (
        mock.patch.object(dw, "remove_tree", killed_after(dw.remove_tree)),
        mock.patch.object(dw.os, "remove", killed_after(os.remove)),
    ):
        try:
            dw.do_delete(str(key_dir))
        except KeyboardInterrupt:
            pass
    assert len(done) == min(removals, 6)

    dw.do_delete(str(key_dir))
    assert list(key_dir.iterdir()) == []


def test_a_delete_job_fails_on_data_without_its_parameters(tmp_path):
    (tmp_path / "incoming").mkdir()  # not a folder that an earlier try emptied
    with pytest.raises(FileNotFoundError):
        dw.do_delete(str(tmp_path))
    assert (tmp_path / "incoming").exists()


def test_a_delete_job_fails_on_a_file_that_it_cannot_remove(tmp_path):
    # the job's data would pass for deleted
    key_dir = tmp_path / "key-jid-1"
    write_params(key_dir, "delete_params.json", jid="jid-1")
    (key_dir / "incoming").mkdir()  # alone: an fslink job has no outgoing folder
    (key_dir / "incoming/a.txt").write_text("a")

    refused = PermissionError(13, "Permission denied")
    with mock.patch("os.unlink", side_effect=refused), pytest.raises(PermissionError):
        dw.do_delete(str(key_dir))

    dw.do_delete(str(key_dir))  # tried again, it ends what the first try left
    assert list(key_dir.iterdir()) == []


@pytest.mark.parametrize(
    "operation", [cw.do_copy, dw.do_delete], ids=["copy", "delete"]
)
def test_the_memory_of_a_removal_does_not_grow_with_the_number_of_files(
    tmp_path, operation
):
    # a delete job empties the key dir, and a copy the one before it, if cut short
    key_dir, peaks = tmp_path / "key-jid-1", []
    params = {"storage_env": "fslink", "input_dirs": [], "output_dir": "home/u/out"}
    with mock.patch("pfcon.storage.plain_fs.PAGE_SIZE", 100):
        for count in (500, 5000):
            for name in ("job_params.json", "delete_params.json"):
                write_params(key_dir, name, jid="jid-1", **params)
            (key_dir / cw.UNFINISHED).touch()
            (key_dir / "incoming").mkdir(exist_ok=True)
            for i in range(count):
                (key_dir / "incoming" / f"{'long' * 30}{i:06}").touch()
            tracemalloc.start()
            try:
                operation(str(key_dir))
                peaks.append(tracemalloc.get_traced_memory()[1])
            finally:
                tracemalloc.stop()
            assert not list(key_dir.glob("incoming/*"))

    assert peaks[1] < peaks[0] + 2**18  # holding the 4,500 paths takes 1 MiB or more


@pytest.fixture
def linked_copy(tmp_path):
    """Return the key dir of an fslink copy job whose input links two files."""
    storebase, key_dir = tmp_path / "storeBase", tmp_path / "key-jid-1"
    (storebase / "home/u/x").mkdir(parents=True)
    (storebase / "home/u/x/1.dcm").write_text("1")
    (storebase / "home/u/x/2.dcm").write_text("2")
    (storebase / "home/u/in").mkdir()
    (storebase / "home/u/in/x.chrislink").write_text("home/u/x")
    write_params(
        key_dir,
        "job_params.json",
        jid="jid-1",
        storage_env="fslink",
        input_dirs=["home/u/in"],
        output_dir="home/u/out",
    )
    with mock.patch.object(cw, "STOREBASE", str(storebase)):
        yield key_dir


@pytest.mark.parametrize(
    "end", [KeyboardInterrupt, RuntimeError], ids=["killed", "failed"]
)
def test_a_copy_cut_short_is_started_again_from_an_empty_folder(linked_copy, end):
    link, linked = os.link, []

    def cut_short(src, dst):
        if linked:
            raise end
        linked.append(dst)
        link(src, dst)

    with mock.patch("os.link", cut_short), pytest.raises(end):
        cw.do_copy(str(linked_copy))
    assert len(linked) == 1  # of the two files: a half-made copy of the linked folder
    incoming = linked_copy / "incoming"
    (incoming / "gone.txt").write_text("no longer in the input")

    cw.do_copy(str(linked_copy))

    staged = sorted(p.relative_to(incoming) for p in incoming.rglob("*") if p.is_file())
    assert [str(p) for p in staged] == ["home_u_x/1.dcm", "home_u_x/2.dcm"]


def test_a_copy_killed_once_it_had_removed_the_folder_is_started_again(linked_copy):
    (linked_copy / cw.UNFINISHED).touch()
    assert not (linked_copy / "incoming").exists()

    cw.do_copy(str(linked_copy))

    assert (linked_copy / "incoming/home_u_x/2.dcm").exists()


def test_a_finished_copy_is_not_emptied_by_another_one(linked_copy):
    # a plugin may be reading it
    cw.do_copy(str(linked_copy))
    assert not (linked_copy / cw.UNFINISHED).exists()
    read_by_a_plugin = linked_copy / "incoming/read_by_a_plugin"
    read_by_a_plugin.write_text("")

    cw.do_copy(str(linked_copy))

    assert read_by_a_plugin.exists()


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
