"""Tests of how Swift and S3 storage send a job's output, on an object store in memory.

They are pfcon's own. Both storages run the code of ObjectStorage, with the manager
that their settings make.
"""

import json
import os
import threading
from unittest import mock

import pytest

from pfcon.storage.s3_storage import S3Storage
from pfcon.storage.s3manager import S3Manager
from pfcon.storage.swift_storage import SwiftStorage
from pfcon.storage.swiftmanager import SwiftManager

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

    assert f"Leaving {outgoing}/fifo out: it is neither a file nor a folder" in (
        caplog.text
    )


def test_an_output_folder_that_cannot_be_read_is_left_out_with_a_warning(
    storage, outgoing, caplog
):
    # as root, which test-unit runs as, mode 000 forbids nothing: the error is given
    walk = os.walk

    def refusing(top, *args, onerror=None, **kwargs):
        onerror(PermissionError(13, "Permission denied", f"{top}/private"))
        return walk(top, *args, onerror=onerror, **kwargs)

    with mock.patch("pfcon.storage.base_storage.os.walk", refusing):
        metadata = upload(storage, outgoing)

    assert sorted(metadata["rel_file_paths"]) == ["a.txt", "sub/b.txt"]
    assert f"Leaving {outgoing}/private out: Permission denied" in caplog.text


def test_files_already_in_storage_are_not_sent_again(storage, outgoing):
    storage.manager.upload_obj(f"{OUTPUT}/a.txt", b"from an earlier upload job")
    sent = []
    upload_objs = storage.manager.upload_objs

    def recorded(pairs):
        pairs = list(pairs)
        sent.extend(obj_path for obj_path, _ in pairs)
        upload_objs(pairs)

    with mock.patch.object(storage.manager, "upload_objs", recorded):
        upload(storage, outgoing)

    assert sent == [f"{OUTPUT}/sub/b.txt"]
    assert storage.manager.objects[f"{OUTPUT}/a.txt"] == b"from an earlier upload job"


def test_an_output_with_nothing_to_send_makes_no_transfer(storage, tmp_path):
    outgoing = tmp_path / "outgoing"
    outgoing.mkdir()

    with mock.patch.object(storage.manager, "upload_objs") as upload_objs:
        metadata = upload(storage, outgoing)

    upload_objs.assert_not_called()
    assert metadata["rel_file_paths"] == []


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
