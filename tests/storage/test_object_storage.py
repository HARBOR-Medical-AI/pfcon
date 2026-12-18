"""Tests of how Swift and S3 storage send a job's output, on an object store in memory.

They are pfcon's own. Both storages run the code of ObjectStorage, with the manager
that their settings make.
"""

import itertools
import json
import os
import threading
import tracemalloc
from unittest import mock

import pytest

from pfcon.storage.s3_storage import S3Storage
from pfcon.storage.s3manager import S3Manager
from pfcon.storage.swift_storage import SwiftStorage
from pfcon.storage.swiftmanager import SwiftManager

from .helpers import refusing_to_open
from .memory_storage import MemoryStorage

OUTPUT = "home/foo/feeds/feed_1/pl-app_2/data"
SETTINGS = {
    SwiftStorage: {
        "SWIFT_CONTAINER_NAME": "users",
        "SWIFT_CONNECTION_PARAMS": {"user": "chris:chris1234"},
    },
    S3Storage: {
        "S3_BUCKET_NAME": "users",
        "S3_CONNECTION_PARAMS": {"endpoint_url": "http://minio:9000"},
    },
}


@pytest.fixture(params=[SwiftStorage, S3Storage], ids=["swift", "s3"])
def storage(request):
    """Return each object storage, on an object store in memory."""
    storage = request.param(SETTINGS[request.param])
    storage.manager = MemoryStorage()
    return storage


@pytest.fixture
def outgoing(tmp_path):
    """Return a job's outgoing folder with two files, two links and a ChRIS link."""
    folder = tmp_path / "key-chris-jid-2" / "outgoing"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.txt").write_text("a")
    (folder / "sub" / "b.txt").write_text("b")
    (folder / "x.chrislink").write_text("home/foo/uploads")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "secret.txt").write_text("not the job's")
    os.symlink(tmp_path / "other" / "secret.txt", folder / "leak")
    os.symlink(tmp_path / "other", folder / "linked_folder")
    return folder


def upload(storage, outgoing):
    """Upload a job's output, and return the metadata of its files."""
    data = storage.get_data("chris-jid-2", str(outgoing), job_output_path=OUTPUT)
    return json.loads(data.read())


@pytest.mark.parametrize(
    ("storage_class", "manager_class", "name"),
    [
        (SwiftStorage, SwiftManager, "container_name"),
        (S3Storage, S3Manager, "bucket_name"),
    ],
    ids=["swift", "s3"],
)
def test_the_settings_name_the_managers_container_and_connection(
    storage_class, manager_class, name
):
    settings = SETTINGS[storage_class]
    params = next(value for key, value in settings.items() if key.endswith("PARAMS"))

    manager = storage_class(settings).manager

    assert type(manager) is manager_class
    assert getattr(manager, name) == "users"
    assert manager.conn_params == params


def test_the_outputs_regular_files_go_up_and_are_listed_without_its_links(
    storage, outgoing
):
    metadata = upload(storage, outgoing)

    assert sorted(metadata["rel_file_paths"]) == ["a.txt", "sub/b.txt"]
    assert metadata["job_output_path"] == OUTPUT
    assert storage.manager.objects == {
        f"{OUTPUT}/a.txt": b"a",
        f"{OUTPUT}/sub/b.txt": b"b",
    }


def test_a_fifo_in_the_output_is_neither_listed_nor_opened(storage, outgoing):
    # its open would wait for a writer: the upload job would never end
    os.mkfifo(outgoing / "fifo")

    metadata = json.loads(
        storage.get_output_metadata(
            "chris-jid-2", str(outgoing), job_output_path=OUTPUT
        ).read()
    )

    assert sorted(metadata["rel_file_paths"]) == ["a.txt", "sub/b.txt"]


def test_an_upload_neither_sends_nor_opens_a_fifo_of_the_output(storage, outgoing):
    # its open would wait for a writer: the upload job would never end
    fifo = outgoing / "fifo"
    os.mkfifo(fifo)

    thread = threading.Thread(target=upload, args=(storage, outgoing), daemon=True)
    thread.start()
    thread.join(5)
    if thread.is_alive():
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))  # so that the read ends
        thread.join(5)
        pytest.fail("the upload opened the FIFO of the output")

    assert sorted(storage.manager.objects) == [f"{OUTPUT}/a.txt", f"{OUTPUT}/sub/b.txt"]


def test_a_fifo_of_the_output_is_left_out_with_a_warning(storage, outgoing, caplog):
    os.mkfifo(outgoing / "fifo")

    upload(storage, outgoing)

    warned = {record.getMessage() for record in caplog.records}
    # and none for the symbolic links, of which a plugin may write any number
    assert warned == {"Leaving fifo out: it is neither a file nor a folder"}


def test_an_output_folder_that_cannot_be_read_is_left_out_with_a_warning(
    storage, outgoing, caplog
):
    (outgoing / "private").mkdir()
    (outgoing / "private" / "c.txt").write_text("c")

    with refusing_to_open("private"):
        metadata = upload(storage, outgoing)

    assert sorted(metadata["rel_file_paths"]) == ["a.txt", "sub/b.txt"]
    assert "Leaving the folder private out: [Errno 13] Permission denied" in caplog.text


def test_an_outgoing_folder_that_cannot_be_read_fails_the_upload(storage, outgoing):
    # the job would succeed having sent nothing
    with refusing_to_open("."), pytest.raises(PermissionError):
        upload(storage, outgoing)


def test_an_output_folder_that_is_not_there_holds_no_file(storage, tmp_path, caplog):
    metadata = upload(storage, tmp_path / "none")

    assert metadata["rel_file_paths"] == []
    assert f"Leaving {tmp_path}/none out: No such file or directory" in caplog.text


def test_files_already_in_storage_are_not_sent_again(storage, outgoing):
    storage.manager.upload_obj(f"{OUTPUT}/a.txt", b"from an earlier upload job")

    upload(storage, outgoing)

    assert storage.manager.objects == {
        f"{OUTPUT}/a.txt": b"from an earlier upload job",
        f"{OUTPUT}/sub/b.txt": b"b",
    }


def test_a_first_upload_asks_storage_for_none_of_its_files(storage, outgoing):
    # a request for each file would make every upload slower, for the few tried again
    with mock.patch.object(storage.manager, "_stored") as stored:
        upload(storage, outgoing)

    stored.assert_not_called()
    assert len(storage.manager.objects) == 2


def test_an_output_with_nothing_to_send_makes_no_transfer(storage, tmp_path):
    outgoing = tmp_path / "outgoing"
    outgoing.mkdir()

    with mock.patch.object(storage.manager, "_clients") as clients:
        metadata = upload(storage, outgoing)

    clients.assert_not_called()
    assert metadata["rel_file_paths"] == []


# both storages run the same code
@pytest.mark.parametrize("storage", [SwiftStorage], indirect=True)
def test_the_memory_of_an_upload_does_not_grow_with_the_number_of_files(
    storage, tmp_path
):
    # a job of a million files must fit in the memory that every job gets (#173)
    outgoing = tmp_path / "outgoing"
    outgoing.mkdir()
    peaks, sent = [], itertools.count()
    with (
        mock.patch("pfcon.storage.plain_fs.PAGE_SIZE", 100),
        # a mock would hold the paths of its calls
        mock.patch.object(storage.manager, "_upload", lambda *args: next(sent)),
    ):
        for count in (500, 5000):
            for i in range(count):
                (outgoing / f"{'long' * 30}{i:06}").touch()
            tracemalloc.start()
            try:
                storage.upload_data("jid-1", str(outgoing), job_output_path=OUTPUT)
                peaks.append(tracemalloc.get_traced_memory()[1])
            finally:
                tracemalloc.stop()

    assert next(sent) == 5500
    assert peaks[1] < peaks[0] + 2**18  # holding the 4,500 paths takes 2 MiB or more


def test_the_files_go_up_several_at_once(storage, tmp_path):
    outgoing = tmp_path / "outgoing"
    outgoing.mkdir()
    for i in range(40):
        (outgoing / f"{i}.txt").write_text(str(i))

    upload(storage, outgoing)

    assert len(storage.manager.objects) == 40
    assert 1 < len(storage.manager.clients) <= storage.manager.TRANSFER_THREADS


def test_an_upload_that_fails_is_logged_and_raised(storage, outgoing, caplog):
    with (
        mock.patch.object(
            storage.manager, "upload_objs", side_effect=ConnectionError("refused")
        ),
        pytest.raises(ConnectionError),
    ):
        upload(storage, outgoing)

    assert f"Error while uploading the output of job chris-jid-2 to {OUTPUT}" in (
        caplog.text
    )
