"""Tests of how the storages stage a job's input.

The input is a plugin's output, which may hold .chrislink files: CUBE writes them in
pl-dircopy's output. Each test of store_data runs on fslink, Swift and S3, unless its
fixture names fewer. They share one walk, over their managers' trees. fslink runs on a
temporary storeBase. Swift and S3 run on an object store in memory, through the code
that lists a path's folder for both managers. The zipfile storage has no walk: it tests
the link expansion alone.
"""

import errno
import io
import os
import tracemalloc
import zipfile
from abc import ABC, abstractmethod
from typing import Any, ClassVar
from unittest import mock

import pytest

from pfcon.storage.base_storage import BaseStorage
from pfcon.storage.fslink_storage import FSLinkStorage
from pfcon.storage.input_walker import InputWalker
from pfcon.storage.link_expansion import LinkExpansion
from pfcon.storage.managed_storage import ManagedStorage
from pfcon.storage.plain_fs import FilesystemManager
from pfcon.storage.s3_storage import S3Storage
from pfcon.storage.storagemanager import StorageObject
from pfcon.storage.swift_storage import SwiftStorage
from pfcon.storage.zip_file_storage import ZipFileStorage

from .helpers import refusing_to_open
from .memory_storage import MemoryStorage

JOB_ID = "chris-jid-1"
UPLOADS = "home/foo/uploads"
INPUT = "home/foo/feeds/feed_1/pl-dircopy_1/data"
OUTPUT = "home/foo/feeds/feed_1/pl-dircopy_1/pl-dsdircopy_2/data"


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


class WalkedFilesystemManager(FilesystemManager):
    """A storeBase that records each path whose tree is listed."""

    def __init__(self, base):
        super().__init__(base)
        self.walked: list[str] = []

    def tree(self, path):
        self.walked.append(path)
        return super().tree(path)


class FSLinkBackend(StagingBackend):
    """fslink storage on a temporary storeBase."""

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.storebase = tmp_path / "storeBase"
        self.storage = FSLinkStorage({"STOREBASE_MOUNT": str(self.storebase)})
        self.storage.manager = WalkedFilesystemManager(str(self.storebase))

    def put(self, path, content):
        """Write a file of the given text at a path of the storeBase."""
        file = self.storebase / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(content)

    @property
    def walked(self):
        """The storage paths that the walk listed, in order."""
        return self.storage.manager.walked


class WalkedMemoryStorage(MemoryStorage):
    """An object store in memory that records each path whose tree is listed."""

    def __init__(self):
        super().__init__()
        self.walked: list[str] = []

    def tree(self, path):
        self.walked.append(path)
        return super().tree(path)


class ObjectBackend(StagingBackend):
    """Swift or S3 storage on an in-memory manager."""

    storage_class: ClassVar[type[ManagedStorage]]
    settings: ClassVar[dict[str, Any]]

    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.manager = WalkedMemoryStorage()
        self.storage = self.storage_class(self.settings)
        self.storage.manager = self.manager

    def put(self, path, content):
        """Store an object of the given text."""
        self.manager.upload_obj(path, content.encode())

    @property
    def walked(self):
        """The paths that the walk listed, in order."""
        return self.manager.walked


class SwiftBackend(ObjectBackend):
    """Swift storage on an in-memory manager."""

    storage_class = SwiftStorage
    settings = {"SWIFT_CONTAINER_NAME": "users", "SWIFT_CONNECTION_PARAMS": {}}


class S3Backend(ObjectBackend):
    """S3 storage on an in-memory manager."""

    storage_class = S3Storage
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


def stage_zip(tmp_path, files):
    """Stage a zip of files, by their paths, as zipfile storage does."""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as job_zip:
        for path, content in files.items():
            job_zip.writestr(path, content)
    data.seek(0)
    return ZipFileStorage({}).store_data(JOB_ID, str(tmp_path), data)


@pytest.mark.parametrize("target", ["/home/foo/x/", " home/foo/x\n"], ids=repr)
def test_a_link_path_loses_the_slashes_and_space_around_it(tmp_path, target):
    # with its leading slash, the clean-up deleted the whole input
    result = stage_zip(
        tmp_path,
        {"own.txt": "own", "x.chrislink": target, "home/foo/x/f.txt": "f"},
    )

    assert result["nfiles"] == 2
    assert files_under(tmp_path) == ["home_foo_x/f.txt", "own.txt"]


@pytest.mark.parametrize(
    "target", ["", "/", "home/foo/../bar/x", "home/./foo", "home//foo"], ids=repr
)
def test_a_link_path_that_is_not_plain_fails_the_expansion(tmp_path, target):
    # the empty path deleted the whole input, and '..' left the linked folder
    with pytest.raises(ValueError, match="Invalid input path"):
        stage_zip(tmp_path, {"own.txt": "own", "x.chrislink": target})


def test_a_link_to_a_file_at_the_top_fails_the_expansion(tmp_path):
    # the file has no folder to copy, and its copy deleted the whole input
    with pytest.raises(ValueError, match="top.txt, a file at the top of storage"):
        stage_zip(tmp_path, {"top.txt": "top", "x.chrislink": "top.txt"})


@pytest.mark.parametrize(
    ("folder", "error"),
    [
        ("", "a copy of which holds it"),
        ("a_dir/", "a copy of which holds it"),
        ("z_dir/", f"links {UPLOADS}/a, which holds it"),
    ],
    ids=repr,
)
def test_a_cycle_of_links_fails_the_expansion(tmp_path, folder, error):
    # a and b link each other: each copy held a link back, without end. In z_dir/ the
    # staged a is reached first, and its link to b is expanded where it is.
    with pytest.raises(ValueError, match=f"A cycle of links: .*{error}"):
        stage_zip(
            tmp_path,
            {
                f"{folder}a.chrislink": f"{UPLOADS}/a",
                f"{UPLOADS}/a/a.txt": "a",
                f"{UPLOADS}/a/b.chrislink": f"{UPLOADS}/b",
                f"{UPLOADS}/b/b.txt": "b",
                # in a subfolder, which must know the copies that it is in
                f"{UPLOADS}/b/sub/a.chrislink": f"{UPLOADS}/a",
            },
        )
    assert sum(len(files) for _, _, files in os.walk(tmp_path)) < 10


def test_a_link_to_a_folder_that_holds_it_fails_the_expansion(tmp_path):
    # its copy would go inside its own source, which the copy walks
    with pytest.raises(ValueError, match=f"links {UPLOADS}/a, which holds it"):
        stage_zip(
            tmp_path,
            {
                "z/a.chrislink": f"{UPLOADS}/a",
                f"{UPLOADS}/a/a.txt": "a",
                f"{UPLOADS}/a/sub/self.chrislink": f"{UPLOADS}/a",
            },
        )


def test_folders_that_all_link_one_another_fail_the_expansion_at_once(tmp_path):
    # stopped at each cycle, the expansion copied each folder in every order: n! copies
    names = [f"f{i}" for i in range(6)]
    files = {"f0.chrislink": f"{UPLOADS}/f0"}
    for name in names:
        files[f"{UPLOADS}/{name}/{name}.txt"] = name
        for other in names:
            if other != name:
                files[f"{UPLOADS}/{name}/{other}.chrislink"] = f"{UPLOADS}/{other}"

    with pytest.raises(ValueError, match="A cycle of links"):
        stage_zip(tmp_path, files)
    assert sum(len(dirs) for _, dirs, _ in os.walk(tmp_path)) < 20


def test_links_whose_sources_only_start_alike_are_no_cycle(tmp_path):
    # a2 links a: a cycle check that compared paths as strings would refuse it
    result = stage_zip(
        tmp_path,
        {
            "z/a2.chrislink": f"{UPLOADS}/a2",
            f"{UPLOADS}/a2/f2.txt": "2",
            f"{UPLOADS}/a2/x.chrislink": f"{UPLOADS}/a",
            f"{UPLOADS}/a/f.txt": "1",
        },
    )

    assert result["nfiles"] == 2
    assert files_under(tmp_path) == [
        f"z/{expanded(UPLOADS)}_a2/f2.txt",
        f"z/{expanded(UPLOADS)}_a2/{expanded(UPLOADS)}_a/f.txt",
    ]


def test_a_link_to_a_folder_below_it_is_no_cycle(tmp_path):
    # A links its own subfolder, which holds no link: master staged it, and so does this
    result = stage_zip(
        tmp_path,
        {
            "x.chrislink": f"{UPLOADS}/A",
            f"{UPLOADS}/A/f.txt": "A",
            f"{UPLOADS}/A/s.chrislink": f"{UPLOADS}/A/sub",
            f"{UPLOADS}/A/sub/g.txt": "sub",
        },
    )

    assert result["nfiles"] == 2
    assert files_under(tmp_path) == [
        f"{expanded(UPLOADS)}_A/f.txt",
        f"{expanded(UPLOADS)}_A/{expanded(UPLOADS)}_A_sub/g.txt",
        f"{expanded(UPLOADS)}_A/sub/g.txt",
    ]


def test_copies_are_expanded_before_the_folders_staged_beside_them(tmp_path):
    # t and w both link u, which links v. In the copies of t and w first, u's link is
    # counted twice, as at master. In the staged u first, it would be counted once.
    result = stage_zip(
        tmp_path,
        {
            "r1.chrislink": f"{UPLOADS}/t",
            "r2.chrislink": f"{UPLOADS}/w",
            f"{UPLOADS}/t/t.txt": "t",
            f"{UPLOADS}/w/w.txt": "w",
            f"{UPLOADS}/t/u.chrislink": f"{UPLOADS}/u",
            f"{UPLOADS}/w/u.chrislink": f"{UPLOADS}/u",
            f"{UPLOADS}/u/u.txt": "u",
            f"{UPLOADS}/u/v.chrislink": f"{UPLOADS}/v",
            f"{UPLOADS}/v/v.txt": "v",
        },
    )

    assert result["nfiles"] == 3
    assert len(files_under(tmp_path)) == 6


def test_a_linked_folder_is_copied_where_no_hard_link_can_be_made(tmp_path):
    files = {"x.chrislink": "home/x", "home/x/f.txt": "f"}

    with (
        mock.patch("os.link", side_effect=PermissionError(1, "Not permitted")),
        mock.patch("os.fdatasync") as fdatasync,
    ):
        stage_zip(tmp_path, files)

    assert files_under(tmp_path) == ["home_x/f.txt"]
    assert (tmp_path / "home_x/f.txt").read_text() == "f"
    # the copy waits for the disk, as a transfer does
    fdatasync.assert_called_once()


@pytest.mark.parametrize("error", [errno.EEXIST, errno.EIO])
def test_a_hard_link_made_though_an_error_came_back_loses_no_data(tmp_path, error):
    # NFS answers so when the reply to the first request is lost
    link = os.link

    def made_but_refused(src, dst):
        link(src, dst)
        raise OSError(error, os.strerror(error))

    with mock.patch("os.link", made_but_refused):
        stage_zip(tmp_path, {"x.chrislink": "home/x", "home/x/f.txt": "f"})

    assert (tmp_path / "home_x/f.txt").read_text() == "f"


def test_a_link_file_that_is_not_utf8_fails_the_expansion(tmp_path):
    with pytest.raises(UnicodeDecodeError):
        stage_zip(tmp_path, {"x.chrislink": b"home/\xff"})


def test_the_expansion_follows_no_symbolic_link_in_the_incoming_folder(tmp_path):
    # pfcon writes the incoming folder, so none is there: still, none is followed
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "x.chrislink").write_text(f"{UPLOADS}/x")
    incoming = tmp_path / "incoming"
    (incoming / "home/foo/uploads/x").mkdir(parents=True)
    (incoming / "home/foo/uploads/x/f.txt").write_text("f")
    os.symlink(tmp_path / "elsewhere", incoming / "linked_folder")
    os.symlink(tmp_path / "elsewhere" / "x.chrislink", incoming / "y.chrislink")

    links = ZipFileStorage({}).process_chrislink_files(str(incoming))

    assert links == 0
    assert (tmp_path / "elsewhere" / "x.chrislink").exists()
    assert not (incoming / f"{expanded(UPLOADS)}_x").exists()


def test_a_link_at_the_top_to_a_source_of_one_name_keeps_it(tmp_path):
    # the source is staged where its expansion goes: it is not deleted as staged
    result = stage_zip(
        tmp_path, {"SERVICES.chrislink": "SERVICES", "SERVICES/f.txt": "f"}
    )

    assert result["nfiles"] == 1
    assert files_under(tmp_path) == ["SERVICES/f.txt"]


@pytest.mark.parametrize("folder", ["", "z/"], ids=repr)
def test_a_cycle_of_links_fails_the_copy(backend, folder):
    backend.put(f"{UPLOADS}/a/a.txt", "a")
    backend.put(f"{UPLOADS}/b/b.txt", "b")
    backend.link(f"{UPLOADS}/a/b", f"{UPLOADS}/b")
    backend.link(f"{UPLOADS}/b/a", f"{UPLOADS}/a")
    backend.link(f"{INPUT}/{folder}a", f"{UPLOADS}/a")

    with pytest.raises(ValueError, match="A cycle of links"):
        backend.store(INPUT)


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


def test_a_link_to_the_output_given_with_slashes_around_it_fails_the_copy(backend):
    # CUBE's output_dir reaches the copy worker as CUBE gives it
    backend.link(f"{INPUT}/out", os.path.dirname(OUTPUT))

    with pytest.raises(ValueError, match="Invalid input path"):
        backend.storage.store_data(
            JOB_ID, str(backend.incoming), [INPUT], job_output_path=f"/{OUTPUT}/"
        )


def test_an_input_with_slashes_around_it_stages_its_files_below_it(backend):
    backend.put(f"{UPLOADS}/x/sub/a.txt", "a")

    result = backend.store(f"/{UPLOADS}/x/")

    assert result["nfiles"] == 1
    assert backend.staged() == ["sub/a.txt"]


def test_a_key_with_dot_dot_names_is_staged_inside_the_incoming_dir(object_backend):
    # another tool may write any key: a '..' name went outside the incoming dir
    object_backend.put(f"{UPLOADS}/x/../../escape.txt", "e")

    result = object_backend.store(f"{UPLOADS}/x")

    assert result["nfiles"] == 1
    assert object_backend.staged() == ["escape.txt"]
    assert sorted(p.name for p in object_backend.incoming.parent.iterdir()) == [
        "incoming"
    ]


def test_a_link_to_a_folder_that_the_output_path_extends_is_followed(backend):
    # the output's parent, pl-dsdircopy_2, extends this folder's path but is not in it
    near = os.path.dirname(OUTPUT).removesuffix("_2")
    backend.put(f"{near}/f.txt", "f")
    backend.link(f"{INPUT}/near", near)

    result = backend.store(INPUT)

    assert result["nfiles"] == 1
    assert backend.staged() == [f"{expanded(near)}/f.txt"]


@pytest.fixture
def fslink(tmp_path):
    """Return fslink storage on a temporary storeBase."""
    return FSLinkBackend(tmp_path)


def put_secret(backend):
    """Store a file of user v, which no input of user foo holds."""
    backend.put("home/v/uploads/secret.txt", "v's")


def test_a_symbolic_link_to_a_file_in_an_input_is_left_out(fslink, caplog):
    put_secret(fslink)
    fslink.put(f"{INPUT}/own.txt", "own")
    # a plugin wrote it in its output, which is this job's input
    os.symlink(
        "/".join([".."] * 5) + "/v/uploads/secret.txt", fslink.storebase / INPUT / "s"
    )
    assert (fslink.storebase / INPUT / "s").read_text() == "v's"

    result = fslink.store(INPUT)

    assert result["nfiles"] == 1
    assert fslink.staged() == ["own.txt"]
    assert f"Leaving {INPUT}/s out: it is a symbolic link" in caplog.text


def test_a_link_to_an_output_replaced_by_a_symbolic_link_stages_none_of_it(
    fslink, caplog
):
    put_secret(fslink)
    replaced = "home/foo/feeds/feed_2/pl-evil_3/data"
    (fslink.storebase / replaced).parent.mkdir(parents=True)
    os.symlink("../../../../v/uploads", fslink.storebase / replaced)
    assert (fslink.storebase / replaced / "secret.txt").read_text() == "v's"
    fslink.link(f"{INPUT}/evil", replaced)

    result = fslink.store(INPUT)

    assert result["nfiles"] == 0
    assert fslink.staged() == []
    assert "symbolic link" in caplog.text


@pytest.mark.parametrize(
    "target", ["home/foo/../v/uploads", "home/./v/uploads", "home//v", ""], ids=repr
)
def test_a_link_path_that_is_not_plain_fails_the_copy(backend, target):
    # fslink staged user v's files for '..' and the whole storeBase for an empty one
    put_secret(backend)
    backend.link(f"{INPUT}/x", target)

    with pytest.raises(ValueError, match="Invalid input path"):
        backend.store(INPUT)
    assert "secret.txt" not in str(backend.staged())


@pytest.mark.parametrize("path", ["home/foo/../v/uploads", "", "/"], ids=repr)
def test_an_input_path_that_is_not_plain_fails_the_copy(backend, path):
    put_secret(backend)

    with pytest.raises(ValueError, match="Invalid input path"):
        backend.store(path)
    assert backend.staged() == []


def test_a_link_path_loses_the_slashes_around_it_before_it_is_walked(backend):
    # fslink walked a leading slash from the filesystem's root, and the expansion
    # then deleted the whole input
    backend.put(f"{INPUT}/own.txt", "own")
    backend.put(f"{UPLOADS}/x/f.txt", "f")
    backend.link(f"{INPUT}/x", f"/{UPLOADS}/x/")

    result = backend.store(INPUT)

    assert result["nfiles"] == 2
    assert backend.staged() == [f"{expanded(UPLOADS)}_x/f.txt", "own.txt"]


def test_two_inputs_whose_files_land_at_one_place_stage_the_last_one(backend):
    # as the extraction of CUBE's zip does, which writes both
    backend.put(f"{UPLOADS}/a/f.txt", "of a")
    backend.put(f"{UPLOADS}/b/f.txt", "of b")

    result = backend.store(f"{UPLOADS}/a", f"{UPLOADS}/b")

    assert result["nfiles"] == 2  # both are fetched, one after the other
    assert backend.staged() == ["f.txt"]
    assert (backend.incoming / "f.txt").read_text() == "of b"


def test_a_file_that_two_inputs_reach_is_staged_once_for_the_first(backend):
    # as CUBE's zip adds a file once, under the first input that reaches it
    backend.put(f"{UPLOADS}/x/a.txt", "a")
    backend.put(f"{UPLOADS}/b.txt", "b")

    result = backend.store(f"{UPLOADS}/x", UPLOADS)

    assert result["nfiles"] == 2
    assert backend.staged() == ["a.txt", "b.txt"]


def test_an_input_with_nothing_to_fetch_makes_no_transfer(backend):
    # Swift would still be asked for a token
    with mock.patch.object(backend.storage.manager, "_downloader") as downloader:
        result = backend.store(f"{UPLOADS}/none")

    downloader.assert_not_called()
    assert result["nfiles"] == 0


def test_an_input_inside_one_walked_before_is_staged_once(backend):
    backend.put(f"{UPLOADS}/x/a.txt", "a")
    backend.put(f"{UPLOADS}/b.txt", "b")

    result = backend.store(UPLOADS, f"{UPLOADS}/x")

    assert result["nfiles"] == 2
    assert backend.staged() == ["b.txt", "x/a.txt"]


@pytest.mark.parametrize("linked", [False, True], ids=["an input", "a link"])
def test_a_folder_that_a_walk_left_out_fails_the_copy_that_names_it(fslink, linked):
    # the first input's walk may leave x out, but what comes next names x
    fslink.put(f"{UPLOADS}/x/a.txt", "a")
    fslink.link(f"{INPUT}/x", f"{UPLOADS}/x")

    with refusing_to_open("x"), pytest.raises(PermissionError):
        fslink.store(UPLOADS, INPUT if linked else f"{UPLOADS}/x")


@pytest.mark.parametrize("path", ["x/scan.dcm", "x/deep"])
@pytest.mark.parametrize("linked", [False, True], ids=["an input", "a link"])
def test_what_is_named_in_a_folder_that_a_walk_left_out_is_staged(fslink, path, linked):
    # x may be searched but not listed: its files can be read by whoever names them
    fslink.put(f"{UPLOADS}/a.txt", "a")
    fslink.put(f"{UPLOADS}/x/scan.dcm", "scan")
    fslink.put(f"{UPLOADS}/x/deep/scan.dcm", "scan")
    fslink.link(f"{INPUT}/x", f"{UPLOADS}/{path}")

    # in the storeBase alone: the copy of x in the incoming folder is the job's own
    with refusing_to_open("x", manager=fslink.storage.manager):
        fslink.store(UPLOADS, INPUT if linked else f"{UPLOADS}/{path}")

    names = sorted(os.path.basename(staged) for staged in fslink.staged())
    assert names == ["a.txt", "scan.dcm"]


@pytest.mark.parametrize("many", ["files", "subfolders", "links"])
def test_the_memory_of_a_copy_with_a_link_does_not_grow_with_what_it_holds(
    fslink, many
):
    # the expansion copies the linked folder, then deletes it where it was staged
    fslink.storage.manager.CHUNK_SIZE = 2**10  # or the threads' chunks hide the rest
    name = "long" * 55
    peaks = []
    with mock.patch("pfcon.storage.plain_fs.PAGE_SIZE", 100):
        for count in (300, 1500):
            job_input, folder = f"{INPUT}_{count}", f"{UPLOADS}/{count}"
            fslink.put(f"{folder}/f", "")
            fslink.link(f"{job_input}/x", folder)
            for i in range(count):
                if many == "files":
                    fslink.put(f"{folder}/{name}{i:06}", "")
                elif many == "subfolders":
                    fslink.put(f"{folder}/{name}{i:06}/f", "")
                else:
                    fslink.link(f"{job_input}/{name}{i:06}", folder)
            tracemalloc.start()
            try:
                fslink.store(job_input)
                peaks.append(tracemalloc.get_traced_memory()[1])
            finally:
                tracemalloc.stop()

    assert peaks[1] < peaks[0] + 2**17  # holding the 1,200 names takes 280 KiB or more


def test_links_and_subfolders_are_expanded_in_name_order_whatever_the_page(tmp_path):
    # What a link gives depends on what was expanded before it. So an order that
    # follows the disk's would change the job's input from one run to the next.
    expected = None
    for page_size in (10000, 1, 2, 3):
        incoming = tmp_path / str(page_size)
        for folder in ("a", "b", "home/u/x/s", "home/u/y", "home/u/z"):
            (incoming / folder).mkdir(parents=True)
            (incoming / folder / "f.txt").write_text(folder)
        for link_file, target in (
            ("a/1", "home/u/x/s"),
            ("a/2", "home/u/x"),
            ("b/1", "home/u/y"),
            ("home/u/x/s/1", "home/u/z"),
            ("home/u/x/s/2", "home/u/y"),
            ("home/u/y/1", "home/u/z"),
        ):
            (incoming / f"{link_file}.chrislink").write_text(target)
        with (
            mock.patch("pfcon.storage.plain_fs.PAGE_SIZE", page_size),
            mock.patch.object(
                LinkExpansion,
                "_expand",
                autospec=True,
                side_effect=LinkExpansion._expand,
            ) as expand,
        ):
            links = LinkExpansion(str(incoming)).run()

        order = [call.args[2] for call in expand.call_args_list]
        result = (links, order, files_under(incoming))
        expected = expected or result
        assert result == expected
    assert order[:2] == ["a/1.chrislink", "a/2.chrislink"]


def test_a_folder_that_many_links_lead_to_is_walked_once(backend):
    backend.put(f"{UPLOADS}/x/f.txt", "f")
    for name in "abc":
        backend.link(f"{INPUT}/{name}/x", f"{UPLOADS}/x")

    result = backend.store(INPUT)

    assert backend.walked == [INPUT, f"{UPLOADS}/x"]
    assert result["nfiles"] == 1
    assert backend.staged() == [f"{name}/{expanded(UPLOADS)}_x/f.txt" for name in "abc"]


def test_a_link_file_too_large_to_hold_a_path_fails_the_copy_unread(backend):
    # its contents would be held whole: 64 KiB is far more than any path
    backend.link(f"{INPUT}/x", "x" * (InputWalker.LINK_SIZE + 1))

    with (
        mock.patch.object(InputWalker, "read") as read,
        pytest.raises(ValueError, match="Too large for a link file"),
    ):
        backend.store(INPUT)
    read.assert_not_called()


def test_an_input_without_links_is_not_read_again_to_expand_them(backend):
    # on NFS that second walk costs a request per folder
    backend.put(f"{UPLOADS}/x/a.txt", "a")

    with mock.patch.object(backend.storage, "process_chrislink_files") as expand:
        backend.store(f"{UPLOADS}/x")

    expand.assert_not_called()


def test_a_link_of_the_first_input_is_expanded_though_the_last_has_none(backend):
    link_folders(backend, "x")
    backend.put(f"{UPLOADS}/y/own.txt", "own")

    backend.store(INPUT, f"{UPLOADS}/y")

    assert backend.staged() == [f"{expanded(UPLOADS)}_x/f0.txt", "own.txt"]


def test_an_input_path_that_is_not_plain_fails_before_any_file_is_fetched(backend):
    backend.put(f"{UPLOADS}/x/a.txt", "a")

    with pytest.raises(ValueError, match="Invalid input path"):
        backend.store(f"{UPLOADS}/x", "home/../v")
    assert backend.staged() == []


def test_the_memory_of_a_copy_does_not_grow_with_the_number_of_files(fslink):
    # a job of a million files must fit in the memory that every job gets (#173)
    folder = f"{UPLOADS}/{'long' * 30}"
    peaks = []
    for count in (500, 5000):
        # a generator: a list would hold every path itself, and hide what the walk holds
        listing = (StorageObject(f"{folder}/{i:06}", 1) for i in range(count))
        with (
            mock.patch.object(fslink.storage.manager, "tree", return_value=listing),
            mock.patch.object(fslink.storage.manager, "_downloader") as downloader,
        ):
            downloader().__enter__.return_value = lambda obj_path, file_path: None
            tracemalloc.start()
            try:
                result = fslink.store(UPLOADS)
                peaks.append(tracemalloc.get_traced_memory()[1])
            finally:
                tracemalloc.stop()
        assert result["nfiles"] == count

    assert peaks[1] < peaks[0] + 2**18  # holding the 4,500 paths takes over 1 MiB


def test_links_to_a_folder_and_to_a_file_in_it_expand_once(backend):
    backend.put(f"{UPLOADS}/x/scan.dcm", "scan")
    backend.put(f"{UPLOADS}/x/other.dcm", "other")
    backend.link(f"{INPUT}/a", f"{UPLOADS}/x")
    backend.link(f"{INPUT}/b", f"{UPLOADS}/x/scan.dcm")

    result = backend.store(INPUT)

    # both expand to the folder x, which is copied once
    assert result["nfiles"] == 2
    assert backend.staged() == [
        f"{expanded(UPLOADS)}_x/other.dcm",
        f"{expanded(UPLOADS)}_x/scan.dcm",
    ]


def test_a_link_file_met_twice_is_read_once(backend):
    backend.put(f"{UPLOADS}/y/f.txt", "f")
    backend.link(f"{UPLOADS}/x/sub/y", f"{UPLOADS}/y")
    # x/sub is walked first, then x, whose listing holds the link file again
    backend.link(f"{INPUT}/a", f"{UPLOADS}/x/sub")
    backend.link(f"{INPUT}/b", f"{UPLOADS}/x")

    with mock.patch.object(
        InputWalker, "read", autospec=True, side_effect=InputWalker.read
    ) as read:
        backend.store(INPUT)

    read_paths = [c.args[1] for c in read.call_args_list]
    assert read_paths.count(f"{UPLOADS}/x/sub/y.chrislink") == 1


def test_a_download_that_fails_fails_the_copy(backend, caplog):
    backend.put(f"{UPLOADS}/x/a.txt", "a")
    missing = FileNotFoundError("gone since its listing")

    with (
        mock.patch.object(
            backend.storage.manager, "download_objs", side_effect=missing
        ),
        pytest.raises(FileNotFoundError),
    ):
        backend.store(f"{UPLOADS}/x")
    assert f"Error while fetching the input files of job {JOB_ID}" in caplog.text


def test_a_listing_that_fails_fails_the_copy(backend, caplog):
    backend.put(f"{UPLOADS}/x/a.txt", "a")
    tree = backend.storage.manager.tree

    def cut_short(path):
        yield from tree(path)
        raise ValueError("The listing is cut short without a continuation token")

    with (
        mock.patch.object(backend.storage.manager, "tree", cut_short),
        pytest.raises(ValueError, match="cut short"),
    ):
        backend.store(f"{UPLOADS}/x")
    assert f"Error while listing storage files in {UPLOADS}/x" in caplog.text


def test_of_two_keys_of_one_file_the_last_one_listed_stays(object_backend):
    object_backend.put(f"{UPLOADS}/x/f.txt", "listed last")
    object_backend.put(f"{UPLOADS}/x/./f.txt", "listed first")

    object_backend.store(f"{UPLOADS}/x")

    assert object_backend.staged() == ["f.txt"]
    assert (object_backend.incoming / "f.txt").read_text() == "listed last"


def test_a_key_that_names_no_file_below_its_input_is_left_out(object_backend, caplog):
    object_backend.put(f"{UPLOADS}/x/a.txt", "a")
    object_backend.put(f"{UPLOADS}/x/..", "its names all go")

    result = object_backend.store(f"{UPLOADS}/x")

    assert result["nfiles"] == 1
    assert object_backend.staged() == ["a.txt"]
    assert f"Leaving {UPLOADS}/x/.. out: it names no file" in caplog.text
