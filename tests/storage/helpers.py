"""Helpers that the tests of the storage managers share."""

import dataclasses
import os
import tempfile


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
