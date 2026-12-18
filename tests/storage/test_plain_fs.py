"""Tests of FilesystemManager, on a temporary folder.

FilesystemManagerPathOpsTests runs CUBE's path contract. The functions are pfcon's own:
symbolic links, wherever they are and whenever they appear, are never followed.
"""

import os
import stat
import threading
import tracemalloc
from unittest import TestCase, mock

import pytest

from path_contract import PathContractTests
from pfcon.storage import plain_fs
from pfcon.storage.plain_fs import FilesystemManager, SymbolicLinkError

from .helpers import temporary_folder


class FilesystemManagerPathOpsTests(PathContractTests, TestCase):
    """The path contract on a temporary folder."""

    def setUp(self):
        self.manager = FilesystemManager(temporary_folder(self))

    def upload(self, *paths):
        # the manager reads only: the tests write the files themselves
        for path in paths:
            put(self.manager.base, path, path)


def put(base, path, text):
    """Write a file of the given text at a path under a base folder."""
    file = os.path.join(base, path)
    os.makedirs(os.path.dirname(file), exist_ok=True)
    with open(file, "w") as f:
        f.write(text)


@pytest.fixture
def storebase(tmp_path):
    """Return a storeBase with an input of user u, and a secret of user v beside it."""
    base = tmp_path / "storeBase"
    put(base, "home/u/in/a.txt", "a")
    put(base, "home/u/in/sub/b.txt", "b")
    put(base, "home/v/uploads/secret.txt", "v's")
    return base


def walked(base, path):
    """Return what a manager on a base lists at a path, with the sizes."""
    return list(FilesystemManager(str(base)).tree(path))


def test_a_tree_lists_a_folders_files_before_its_subfolders_in_name_order(storebase):
    put(storebase, "home/u/in/c.txt", "c")
    put(storebase, "home/u/in/sub/deeper/d.txt", "d")
    put(storebase, "home/u/in/0/e.txt", "e")

    assert [obj.path for obj in walked(storebase, "home/u/in")] == [
        "home/u/in/a.txt",
        "home/u/in/c.txt",
        "home/u/in/0/e.txt",
        "home/u/in/sub/b.txt",
        "home/u/in/sub/deeper/d.txt",
    ]


def test_a_symbolic_link_in_a_tree_is_left_out_with_a_warning(storebase, caplog):
    os.symlink("../../v/uploads/secret.txt", storebase / "home/u/in/file_link")
    os.symlink("../../../v/uploads", storebase / "home/u/in/sub/folder_link")
    os.symlink("nowhere", storebase / "home/u/in/dangling")
    assert (storebase / "home/u/in/file_link").read_text() == "v's"
    assert (storebase / "home/u/in/sub/folder_link/secret.txt").read_text() == "v's"

    objects = walked(storebase, "home/u/in")

    assert objects == [("home/u/in/a.txt", 1), ("home/u/in/sub/b.txt", 1)]
    warned = sorted(record.getMessage() for record in caplog.records)
    assert warned == [
        "Leaving home/u/in/dangling out: it is a symbolic link",
        "Leaving home/u/in/file_link out: it is a symbolic link",
        "Leaving home/u/in/sub/folder_link out: it is a symbolic link",
    ]


@pytest.mark.parametrize(
    "path", ["home/u/out", "home/u/out/secret.txt", "home/u/out/"], ids=str
)
def test_a_path_through_a_symbolic_link_lists_nothing(storebase, caplog, path):
    # a plugin replaced its output folder with a link to user v's uploads
    os.symlink("../v/uploads", storebase / "home/u/out")

    assert walked(storebase, path) == []
    assert "symbolic link" in caplog.text


def test_a_fifo_is_left_out_and_never_opened(storebase, caplog):
    os.mkfifo(storebase / "home/u/in/fifo")
    manager = FilesystemManager(str(storebase))

    assert [obj.path for obj in manager.tree("home/u/in")] == [
        "home/u/in/a.txt",
        "home/u/in/sub/b.txt",
    ]
    assert (
        "Leaving home/u/in/fifo out: it is neither a file nor a folder" in caplog.text
    )
    # A read without O_NONBLOCK would wait for a writer. The test gives it one rather
    # than hang the run.
    raised = []

    def download():
        try:
            manager.download_obj("home/u/in/fifo")
        except ValueError as e:
            raised.append(e)

    thread = threading.Thread(target=download, daemon=True)
    thread.start()
    thread.join(5)
    if thread.is_alive():
        os.close(os.open(storebase / "home/u/in/fifo", os.O_WRONLY | os.O_NONBLOCK))
        thread.join(5)
        pytest.fail("the open of the FIFO waited for a writer")
    assert "not a regular file" in str(raised[0])


def test_an_input_that_names_a_fifo_lists_nothing(storebase, caplog):
    os.mkfifo(storebase / "home/u/in/fifo")

    assert walked(storebase, "home/u/in/fifo") == []
    assert (
        "Leaving home/u/in/fifo out: it is neither a file nor a folder" in caplog.text
    )


class FilesystemManagerLargeOpsTests(TestCase):
    """CUBE's tests of walk, which test tree here."""

    def test_walk_skips_a_file_deleted_since_its_folder_was_read(self):
        base = temporary_folder(self)
        for path in ("home/u/in/a.txt", "home/u/in/c.txt", "home/u/in/sub/b.txt"):
            put(base, path, path)
        objects = FilesystemManager(base).tree("home/u/in")

        first = next(objects)  # the folder in/ is read, its other files not yet listed
        os.remove(os.path.join(base, "home/u/in/c.txt"))

        self.assertEqual(
            [first.path, *(obj.path for obj in objects)],
            ["home/u/in/a.txt", "home/u/in/sub/b.txt"],
        )


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a folder of mode 000")
def test_a_folder_that_cannot_be_read_is_left_out_with_a_warning(storebase, caplog):
    put(storebase, "home/u/in/locked/c.txt", "c")
    os.chmod(storebase / "home/u/in/locked", 0)

    try:
        objects = walked(storebase, "home/u/in")
    finally:
        os.chmod(storebase / "home/u/in/locked", 0o755)

    assert [obj.path for obj in objects] == ["home/u/in/a.txt", "home/u/in/sub/b.txt"]
    assert "Leaving a folder named locked, under home/u/in, out: Permission denied" in (
        caplog.text
    )


def test_a_folder_swapped_for_a_link_during_a_walk_is_not_walked(storebase):
    put(storebase, "home/u/in/sub/c.txt", "c")
    objects = FilesystemManager(str(storebase)).tree("home/u/in")

    first = next(objects)  # the folder in/ is read, sub/ is not yet
    os.rename(storebase / "home/u/in/sub", storebase / "home/u/moved")
    os.symlink("../../v/uploads", storebase / "home/u/in/sub")

    assert [first.path, *(obj.path for obj in objects)] == ["home/u/in/a.txt"]


def test_a_file_reached_through_a_link_after_the_walk_fails_its_download(
    storebase, tmp_path
):
    manager = FilesystemManager(str(storebase))
    objects = list(manager.tree("home/u/in"))
    # between the walk and the copy, the folder becomes a link to v's uploads
    os.rename(storebase / "home/u/in/sub", storebase / "home/u/moved")
    os.symlink("../../v/uploads", storebase / "home/u/in/sub")
    os.rename(
        storebase / "home/v/uploads/secret.txt", storebase / "home/v/uploads/b.txt"
    )
    # and the file a link to v's file
    os.remove(storebase / "home/u/in/a.txt")
    os.symlink("../../v/uploads/b.txt", storebase / "home/u/in/a.txt")

    for obj in objects:
        file_path = str(tmp_path / "incoming" / obj.path)
        with pytest.raises(SymbolicLinkError, match="goes through a symbolic link"):
            manager.download_objs([(obj.path, file_path)])
        assert not os.path.exists(file_path)


def test_a_path_below_a_file_lists_nothing(storebase):
    assert walked(storebase, "home/u/in/a.txt/x") == []
    assert not FilesystemManager(str(storebase)).obj_exists("home/u/in/a.txt/x")


@pytest.mark.parametrize(
    "path", ["home/u/../v/uploads", "home/./u/in", "home//u/in", ".."], ids=str
)
def test_a_path_that_is_not_plain_raises(storebase, path):
    manager = FilesystemManager(str(storebase))

    with pytest.raises(ValueError, match="empty, '.' or '..' name"):
        list(manager.tree(path))
    with pytest.raises(ValueError, match="empty, '.' or '..' name"):
        manager.download_obj(path)


def test_downloads_copy_files_whole_a_chunk_at_a_time_into_new_folders(
    storebase, tmp_path
):
    manager = FilesystemManager(str(storebase))
    manager.CHUNK_SIZE = 4
    put(storebase, "home/u/in/sub/long.txt", "several chunks of bytes")
    pairs = [
        (obj.path, str(tmp_path / "incoming" / obj.path))
        for obj in manager.tree("home/u/in")
    ]

    manager.download_objs(pairs)

    for obj_path, file_path in pairs:
        with open(file_path) as copy, open(storebase / obj_path) as original:
            assert copy.read() == original.read()


def test_a_folder_that_the_walk_cannot_open_is_warned_of(storebase, caplog):
    # as root, which test-unit runs as, mode 000 forbids nothing: the error is given
    walk = os.fwalk

    def refusing(top, *args, onerror=None, **kwargs):
        onerror(PermissionError(13, "Permission denied", "locked"))
        return walk(top, *args, onerror=onerror, **kwargs)

    with mock.patch("pfcon.storage.plain_fs.os.fwalk", refusing):
        objects = walked(storebase, "home/u/in")

    assert len(objects) == 2
    assert "Leaving a folder named locked, under home/u/in, out: Permission denied" in (
        caplog.text
    )


def test_a_download_reads_a_chunk_at_a_time(storebase, tmp_path):
    # a copy job needs memory for its threads' chunks, not for its largest file
    manager = FilesystemManager(str(storebase))
    manager.CHUNK_SIZE = 2**16
    with open(storebase / "home/u/in/big.dat", "wb") as f:
        f.write(os.urandom(8 * 2**20))

    tracemalloc.start()
    try:
        manager.download_objs([("home/u/in/big.dat", str(tmp_path / "big.dat"))])
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()

    assert peak < 2**20
    assert (tmp_path / "big.dat").stat().st_size == 8 * 2**20


def test_a_download_keeps_the_files_rwx_bits_but_no_others(storebase, tmp_path):
    # a plugin may run a script of its input, as shutil.copy allowed
    manager = FilesystemManager(str(storebase))
    os.chmod(storebase / "home/u/in/a.txt", 0o7755)  # setuid, setgid and sticky
    os.chmod(storebase / "home/u/in/sub/b.txt", 0o444)

    manager.download_objs(
        [
            ("home/u/in/a.txt", str(tmp_path / "a.txt")),
            ("home/u/in/sub/b.txt", str(tmp_path / "b.txt")),
        ]
    )

    assert stat.S_IMODE((tmp_path / "a.txt").stat().st_mode) == 0o755
    assert stat.S_IMODE((tmp_path / "b.txt").stat().st_mode) == 0o444


@pytest.mark.skipif(not os.path.isdir("/proc/self/fd"), reason="needs /proc")
def test_no_descriptor_is_left_open(storebase, tmp_path):
    manager = FilesystemManager(str(storebase))
    os.mkfifo(storebase / "home/u/in/fifo")
    os.symlink("../v", storebase / "home/u/link")
    before = len(os.listdir("/proc/self/fd"))

    list(manager.tree("home/u/in"))
    list(manager.tree("home/u/link/uploads"))
    manager.ls("home/u/in", 1)
    manager.path_exists("home/u/in")
    manager.obj_exists("home/u/in/a.txt")
    manager.download_obj("home/u/in/a.txt")
    manager.download_objs([("home/u/in/a.txt", str(tmp_path / "a.txt"))])
    for refused in (
        "home/u/in/fifo",
        "home/u/in/sub",
        "home/u/link/uploads/secret.txt",
    ):
        with pytest.raises(ValueError):
            manager.download_obj(refused)

    assert len(os.listdir("/proc/self/fd")) == before


def test_a_download_writes_its_file_anew(storebase, tmp_path):
    # a copy job scheduled again finds the files of its earlier try
    file_path = tmp_path / "a.txt"
    file_path.write_text("longer than the file, from another try")

    FilesystemManager(str(storebase)).download_objs(
        [("home/u/in/a.txt", str(file_path))]
    )

    assert file_path.read_text() == "a"


def test_the_copies_go_8_at_once(storebase):
    # on NFS, where production storeBases are, they overlap their round trips
    assert FilesystemManager(str(storebase)).TRANSFER_THREADS == 8


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="Linux's O_PATH")
def test_the_folders_above_a_walked_path_are_opened_for_their_path_alone():
    # O_PATH needs search permission only, as resolving a path does: test-unit runs as
    # root, which the test below cannot be
    assert plain_fs._FOLDER & os.O_PATH
    assert plain_fs._FOLDER & os.O_NOFOLLOW


@pytest.mark.skipif(os.geteuid() == 0, reason="root lists a folder of mode 0311")
def test_a_folder_that_can_be_searched_but_not_listed_is_gone_through(storebase):
    # only the folders under the walked path are read: master needed search alone
    os.chmod(storebase / "home/u", 0o311)
    try:
        objects = walked(storebase, "home/u/in")
    finally:
        os.chmod(storebase / "home/u", 0o755)

    assert [obj.path for obj in objects] == ["home/u/in/a.txt", "home/u/in/sub/b.txt"]


def test_an_input_that_cannot_be_read_fails_the_walk(storebase):
    # the job named it, so a silently empty input would be worse than a failed copy
    def refusing(top, *args, **kwargs):
        raise PermissionError(13, "Permission denied", top)

    with (
        mock.patch("pfcon.storage.plain_fs.os.fwalk", refusing),
        pytest.raises(PermissionError),
    ):
        walked(storebase, "home/u/in")


def test_a_download_of_a_missing_file_leaves_no_file(storebase, tmp_path):
    manager = FilesystemManager(str(storebase))
    file_path = tmp_path / "incoming" / "none.txt"
    file_path.parent.mkdir()
    file_path.write_text("from another try")

    with pytest.raises(FileNotFoundError) as missing:
        manager.download_objs([("home/u/in/none.txt", str(file_path))])

    assert manager.is_missing(missing.value)
    assert not file_path.exists()


def test_a_link_file_is_read_and_a_link_is_not(storebase):
    manager = FilesystemManager(str(storebase))
    os.symlink("../../v/uploads/secret.txt", storebase / "home/u/in/x.chrislink")

    assert manager.download_obj("home/u/in/a.txt") == b"a"
    with pytest.raises(SymbolicLinkError):
        manager.download_obj("home/u/in/x.chrislink")
    assert manager.obj_exists("home/u/in/a.txt")
    assert not manager.obj_exists("home/u/in/x.chrislink")
    assert not manager.obj_exists("home/u/in/sub")
