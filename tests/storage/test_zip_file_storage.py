"""Tests of how zipfile storage zips a job's output, on a temporary folder.

They are pfcon's own. The staging of a zip's input is tested in test_input_links.py.
"""

import io
import os
import threading
import zipfile

import pytest

from pfcon.storage.zip_file_storage import ZipFileStorage


def test_the_output_zip_holds_its_regular_files_without_links(tmp_path):
    outgoing = tmp_path / "outgoing"
    (outgoing / "sub").mkdir(parents=True)
    (outgoing / "a.txt").write_text("a")
    (outgoing / "sub" / "b.txt").write_text("b")
    (outgoing / "x.chrislink").write_text("home/foo/uploads")
    (tmp_path / "other").mkdir()
    (tmp_path / "other" / "secret.txt").write_text("not the job's")
    os.symlink(tmp_path / "other" / "secret.txt", outgoing / "leak")
    os.symlink(tmp_path / "other", outgoing / "linked_folder")
    # its read would wait for a writer, and hold one of pfcon's workers
    fifo = outgoing / "fifo"
    os.mkfifo(fifo)

    zipped = []
    thread = threading.Thread(
        target=lambda: zipped.append(
            ZipFileStorage({}).get_data("chris-jid-3", str(outgoing))
        ),
        daemon=True,
    )
    thread.start()
    thread.join(5)
    if thread.is_alive():
        os.close(os.open(fifo, os.O_WRONLY | os.O_NONBLOCK))  # so that the read ends
        thread.join(5)
        pytest.fail("the FIFO of the output was read")

    with zipfile.ZipFile(io.BytesIO(zipped[0].read())) as job_zip:
        assert sorted(job_zip.namelist()) == ["a.txt", "sub/b.txt"]
        assert job_zip.read("sub/b.txt") == b"b"
