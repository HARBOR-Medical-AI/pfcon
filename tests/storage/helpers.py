"""Helpers that the tests of the storage managers share."""

import dataclasses
import os
import tempfile
from unittest import mock

from pfcon.storage import plain_fs
from pfcon.storage.plain_fs import FilesystemManager


def without_waits(manager):
    """Return a manager whose retries do not wait."""
    manager.retry = dataclasses.replace(manager.retry, delay=0)
    return manager


def temporary_folder(test):
    """Return a new local folder, which is removed after the test."""
    folder = tempfile.TemporaryDirectory()
    test.addCleanup(folder.cleanup)
    return folder.name


def local_files(folder, count):
    """Write small files of distinct text to upload, and return their paths."""
    paths = [os.path.join(folder, str(i)) for i in range(count)]
    for i, path in enumerate(paths):
        with open(path, "w") as f:
            f.write(f"file {i}")
    return paths


def refusing_to_open(
    folder, error=PermissionError(13, "Permission denied"), manager=FilesystemManager
):
    """Return a patch under which no walk may list a folder of the given name.

    It holds for every filesystem manager, or for the one given.
    """
    # as root, which test-unit runs as, mode 000 forbids nothing: the error is given
    open_at = FilesystemManager._open_at

    def refusing(fd, name, flags, path):
        if name == folder and flags == plain_fs._LISTED:
            raise error
        return open_at(fd, name, flags, path)

    for_all = manager is FilesystemManager
    return mock.patch.object(
        manager, "_open_at", staticmethod(refusing) if for_all else refusing
    )
