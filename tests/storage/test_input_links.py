"""Tests of how the storages stage a job's input.

The input is a plugin's output, which may hold .chrislink files: CUBE writes them in
pl-dircopy's output. Each test of store_data runs on fslink, Swift and S3, unless its
fixture names fewer. Swift and S3 run on an in-memory manager that lists by name prefix,
as both services do. The zipfile storage has no walk: it tests the link expansion alone.
"""

import io
import os
import zipfile
from abc import ABC, abstractmethod
from typing import Any, ClassVar
from unittest import mock

import pytest

from pfcon.storage.base_storage import BaseStorage
from pfcon.storage.fslink_storage import FSLinkStorage
from pfcon.storage.s3_storage import S3Storage
from pfcon.storage.swift_storage import SwiftStorage
from pfcon.storage.zip_file_storage import ZipFileStorage

JOB_ID = "chris-jid-1"
UPLOADS = "home/foo/uploads"
INPUT = "home/foo/feeds/feed_1/pl-dircopy_1/data"
OUTPUT = "home/foo/feeds/feed_1/pl-dircopy_1/pl-dsdircopy_2/data"

REAL_WALK = os.walk


def expanded(path):
    """Return the name of the folder that a link to a path expands to."""
    return path.replace("/", "_")


def files_under(folder):
    """Return the paths of the files below a folder, relative to it, sorted."""
    return sorted(str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file())


class StagingBackend(ABC):
    """A storage with its files, and the job's incoming dir that it stages them in."""

    storage: BaseStorage

    def __init__(self, tmp_path):
        self.incoming = tmp_path / f"key-{JOB_ID}" / "incoming"
        self.incoming.mkdir(parents=True)

    @abstractmethod
    def put(self, path, content):
        """Store a file of the given text at a storage path."""

    @property
    @abstractmethod
    def walked(self):
        """The storage paths that the walk read, in order."""

    def link(self, path, target):
        """Store a ChRIS link file at a path, which links a target path."""
        self.put(f"{path}.chrislink", target)

    def store(self, *inputs):
        """Stage the input paths in the incoming dir, and return store_data's answer."""
        return self.storage.store_data(
            JOB_ID, str(self.incoming), list(inputs), job_output_path=OUTPUT
        )

    def staged(self):
        """Return the staged files, by their paths in the incoming dir."""
        return files_under(self.incoming)


class FSLinkBackend(StagingBackend):
    """fslink storage on a temporary storeBase."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.storebase = tmp_path / "storeBase"
        self.storage = FSLinkStorage({"STOREBASE_MOUNT": str(self.storebase)})
        self._walked: list[str] = []

    def put(self, path, content):
        """Write a file of the given text at a path of the storeBase."""
        file = self.storebase / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)

    @property
    def walked(self):
        """The storage paths that os.walk read, in order."""
        return self._walked

    def store(self, *inputs):
        """Stage the input paths, with each folder walked in name order."""
        # os.walk follows the filesystem's order. In name order x.chrislink comes
        # before x2.chrislink, which exposes a check that compares paths as strings.
        with mock.patch("os.walk", side_effect=self._sorted_walk):
            return super().store(*inputs)

    def _sorted_walk(self, top, *args, **kwargs):
        """Walk a tree as os.walk does, in name order, and record the path walked."""
        self._walked.append(os.path.relpath(top, self.storebase))
        return self._in_name_order(REAL_WALK(top, *args, **kwargs))

    @staticmethod
    def _in_name_order(walk):
        """Yield the steps of a walk with their folders and files sorted."""
        for root, dirs, files in walk:
            dirs.sort()
            yield root, dirs, sorted(files)


class PrefixListingManager:
    """An in-memory object storage manager that lists by name prefix.

    Swift and S3 list that way. It records each prefix that it lists.
    """

    def __init__(self):
        self.objects: dict[str, bytes] = {}
        self.listed: list[str] = []

    def upload_obj(self, obj_path, contents, **kwargs):
        """Store an object."""
        self.objects[obj_path] = contents

    def ls(self, path, **kwargs):
        """List the objects whose names start with a prefix."""
        self.listed.append(path)
        return sorted(name for name in self.objects if name.startswith(path))

    def download_obj(self, obj_path, **kwargs):
        """Return the contents of an object."""
        return self.objects[obj_path]


class ObjectBackend(StagingBackend):
    """Swift or S3 storage on an in-memory manager."""

    storage_class: ClassVar[type[BaseStorage]]
    manager_attribute: ClassVar[str]
    settings: ClassVar[dict[str, Any]]

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.manager = PrefixListingManager()
        self.storage = self.storage_class(self.settings)
        setattr(self.storage, self.manager_attribute, self.manager)

    def put(self, path, content):
        """Store an object of the given text."""
        self.manager.upload_obj(path, content.encode())

    @property
    def walked(self):
        """The prefixes that the walk listed, in order."""
        return self.manager.listed


class SwiftBackend(ObjectBackend):
    """Swift storage on an in-memory manager."""

    storage_class = SwiftStorage
    manager_attribute = "swift_manager"
    settings = {"SWIFT_CONTAINER_NAME": "users", "SWIFT_CONNECTION_PARAMS": {}}


class S3Backend(ObjectBackend):
    """S3 storage on an in-memory manager."""

    storage_class = S3Storage
    manager_attribute = "s3_manager"
    settings = {"S3_BUCKET_NAME": "users", "S3_CONNECTION_PARAMS": {}}


@pytest.fixture(params=[FSLinkBackend, SwiftBackend, S3Backend])
def backend(request, tmp_path):
    """Return each in-network storage that follows ChRIS links."""
    return request.param(tmp_path)


@pytest.fixture(params=[SwiftBackend, S3Backend])
def object_backend(request, tmp_path):
    """Return each object storage."""
    return request.param(tmp_path)


def link_folders(backend, *folders):
    """Put a file in each upload folder, and link each from the input, in order."""
    for i, folder in enumerate(folders):
        backend.put(f"{UPLOADS}/{folder}/f{i}.txt", folder)
        backend.link(f"{INPUT}/{expanded(folder)}", f"{UPLOADS}/{folder}")


def test_a_linked_folder_whose_path_extends_one_linked_before_is_staged(backend):
    link_folders(backend, "x", "x2")

    result = backend.store(INPUT)

    assert result["nfiles"] == 2
    assert backend.staged() == [
        f"{expanded(UPLOADS)}_x/f0.txt",
        f"{expanded(UPLOADS)}_x2/f1.txt",
    ]


def test_linked_folders_neither_of_which_extends_the_other_are_staged(backend):
    link_folders(backend, "x1", "x2")

    result = backend.store(INPUT)

    assert result["nfiles"] == 2
    assert backend.staged() == [
        f"{expanded(UPLOADS)}_x1/f0.txt",
        f"{expanded(UPLOADS)}_x2/f1.txt",
    ]


def test_a_linked_folder_inside_one_linked_before_is_staged_at_its_link(backend):
    link_folders(backend, "x", "x/sub")

    result = backend.store(INPUT)

    assert result["nfiles"] == 2
    assert backend.staged() == [
        f"{expanded(UPLOADS)}_x/f0.txt",
        f"{expanded(UPLOADS)}_x/sub/f1.txt",
        f"{expanded(UPLOADS)}_x_sub/f1.txt",
    ]


def test_a_linked_folder_around_one_linked_before_is_staged_whole(backend):
    backend.put(f"{UPLOADS}/x/f0.txt", "x")
    backend.put(f"{UPLOADS}/x/sub/f1.txt", "sub")
    # in name order, the link to x/sub is followed before the link to x
    backend.link(f"{INPUT}/a", f"{UPLOADS}/x/sub")
    backend.link(f"{INPUT}/b", f"{UPLOADS}/x")

    result = backend.store(INPUT)

    assert result["nfiles"] == 2
    assert backend.staged() == [
        f"{expanded(UPLOADS)}_x/f0.txt",
        f"{expanded(UPLOADS)}_x/sub/f1.txt",
        f"{expanded(UPLOADS)}_x_sub/f1.txt",
    ]


def test_a_linked_folder_whose_path_extends_one_walked_before_is_walked(backend):
    link_folders(backend, "x", "x2")

    backend.store(INPUT)

    # x2 is walked on its own, not through what a listing of x by prefix returns
    assert backend.walked == [INPUT, f"{UPLOADS}/x", f"{UPLOADS}/x2"]


def test_a_linked_folder_inside_one_walked_before_is_not_walked_again(backend):
    link_folders(backend, "x", "x/sub")

    backend.store(INPUT)

    assert backend.walked == [INPUT, f"{UPLOADS}/x"]


def test_a_link_inside_a_linked_folder_is_expanded_once(backend):
    backend.put(f"{UPLOADS}/x/f.txt", "f")
    backend.put(f"{UPLOADS}/y/g.txt", "g")
    backend.link(f"{UPLOADS}/x/inner", f"{UPLOADS}/y")
    backend.link(f"{INPUT}/x", f"{UPLOADS}/x")

    result = backend.store(INPUT)

    # the link is expanded in the copy of x, not again where x was staged
    assert result["nfiles"] == 2
    assert backend.staged() == [
        f"{expanded(UPLOADS)}_x/f.txt",
        f"{expanded(UPLOADS)}_x/{expanded(UPLOADS)}_y/g.txt",
    ]


@pytest.mark.parametrize("first", ["x", "x1"], ids=["extends", "control"])
def test_a_link_in_a_folder_whose_path_extends_a_copied_one_is_expanded(
    tmp_path, first
):
    """Check the expansion of the links, which zipfile storage runs alone.

    The link to the first folder is expanded first: the expansion takes a folder's link
    files before its subfolders. A link in the staged x2 is then expanded too, whatever
    the first folder's name. Only nfiles shows it, since the clean-up then deletes the
    home folder with x2's expansion in it.
    """
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as job_zip:
        job_zip.writestr(f"{first}.chrislink", f"{UPLOADS}/{first}")
        job_zip.writestr(f"{UPLOADS}/{first}/f1.txt", "1")
        job_zip.writestr(f"{UPLOADS}/x2/inner.chrislink", f"{UPLOADS}/y")
        job_zip.writestr(f"{UPLOADS}/y/f3.txt", "3")
    data.seek(0)

    result = ZipFileStorage({}).store_data(JOB_ID, str(tmp_path), data)

    assert result["nfiles"] == 2
    assert files_under(tmp_path) == [f"{expanded(UPLOADS)}_{first}/f1.txt"]


@pytest.mark.parametrize("other", ["foo2", "bar"], ids=["extends", "control"])
def test_a_linked_folder_whose_path_extends_the_input_is_staged_at_its_link(
    backend, other
):
    backend.put("home/foo/uploads/own.txt", "own")
    backend.put(f"home/{other}/uploads/f/a.txt", "a")
    backend.link(f"home/foo/SHARED/home_{other}_uploads_f", f"home/{other}/uploads/f")

    result = backend.store("home/foo")

    assert result["nfiles"] == 2
    assert backend.staged() == [
        f"SHARED/home_{other}_uploads_f/a.txt",
        "uploads/own.txt",
    ]


def test_an_input_that_names_a_file_is_staged_at_its_name(backend):
    backend.put(f"{UPLOADS}/scan.dcm", "scan")
    backend.put(f"{UPLOADS}/scan.dcm.bak", "a sibling whose name starts alike")

    result = backend.store(f"{UPLOADS}/scan.dcm")

    assert result["nfiles"] == 1
    assert backend.staged() == ["scan.dcm"]


def test_a_key_with_a_double_slash_is_staged_inside_the_incoming_dir(object_backend):
    # Swift and S3 take any key, such as one written by another tool
    object_backend.put(f"{UPLOADS}/x//b.txt", "b")

    result = object_backend.store(f"{UPLOADS}/x")

    assert result["nfiles"] == 1
    assert object_backend.staged() == ["b.txt"]


def test_inputs_whose_paths_start_alike_are_each_staged_at_their_own_paths(backend):
    backend.put(f"{UPLOADS}/x/a.txt", "a")
    backend.put(f"{UPLOADS}/x2/b.txt", "b")

    result = backend.store(f"{UPLOADS}/x", f"{UPLOADS}/x2")

    assert result["nfiles"] == 2
    assert backend.staged() == ["a.txt", "b.txt"]


def test_folder_markers_are_left_out(object_backend):
    # some tools mark a folder with an empty object whose name ends with a slash
    object_backend.put(f"{UPLOADS}/x/", "")
    object_backend.put(f"{UPLOADS}/x/a.txt", "a")
    object_backend.put(f"{UPLOADS}/x/empty/", "")

    result = object_backend.store(f"{UPLOADS}/x")

    assert result["nfiles"] == 1
    assert object_backend.staged() == ["a.txt"]


def test_a_link_to_a_file_stages_the_file_alone(backend):
    backend.put(f"{UPLOADS}/x/scan.dcm", "scan")
    backend.put(f"{UPLOADS}/x/scan.dcm.bak", "a sibling whose name starts alike")
    backend.link(f"{INPUT}/scan", f"{UPLOADS}/x/scan.dcm")

    result = backend.store(INPUT)

    # the link expands to the file's folder, which holds the linked file only
    assert result["nfiles"] == 1
    assert backend.staged() == [f"{expanded(UPLOADS)}_x/scan.dcm"]


@pytest.mark.parametrize(
    "target", [OUTPUT, os.path.dirname(OUTPUT)], ids=["output", "parent"]
)
def test_a_link_to_the_output_or_a_folder_above_it_fails_the_copy(backend, target):
    # the plugin writes its output there, so its input may not hold it
    backend.link(f"{INPUT}/out", target)

    with pytest.raises(ValueError, match="Invalid input path"):
        backend.store(INPUT)


def test_a_link_to_a_folder_that_the_output_path_extends_is_followed(backend):
    # the output's parent, pl-dsdircopy_2, extends this folder's path but is not in it
    near = os.path.dirname(OUTPUT).removesuffix("_2")
    backend.put(f"{near}/f.txt", "f")
    backend.link(f"{INPUT}/near", near)

    result = backend.store(INPUT)

    assert result["nfiles"] == 1
    assert backend.staged() == [f"{expanded(near)}/f.txt"]
