"""Unit tests for what every storage manager shares.

They test the path helpers that pfcon's storage shares with CUBE's. On an object store
kept in memory, they test what Swift and S3 share: the operations on paths and the
transfers. The classes are CUBE's, with its test names, so that a test ports as a diff.
The tests of the transfers, functions at the end, are pfcon's own.
"""

import contextlib
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase, mock

import pytest

from path_contract import PathContractTests
from pfcon.storage.storagemanager import (
    ObjectStorageManager,
    each_at_once,
    in_tree,
    is_plain_path,
    plain_path,
    tree_relative,
)
from transfer_contract import TransferContractTests

from .helpers import local_files
from .memory_storage import MemoryStorage


@pytest.mark.parametrize(
    ("path", "folder", "expected"),
    [
        # CUBE's InTreeTests (core/tests/test_storagemanager.py)
        ("a/data", "a/data", True),
        ("a/data/", "a/data", True),
        ("a/data/x", "a/data/", True),
        ("a/data_2", "a/data", False),
        ("a/data-x/y", "a/data", False),
        ("a", "a/data", False),
        # the visited checks of #180
        ("a/x", "a/x/", True),
        ("a/x2/f.chrislink", "a/x", False),
    ],
)
def test_a_path_is_in_the_tree_of_its_folders_not_of_a_sibling_that_starts_alike(
    path, folder, expected
):
    assert in_tree(path, folder) is expected


@pytest.mark.parametrize(
    ("path", "folder", "expected"),
    [
        # CUBE's InTreeTests (core/tests/test_storagemanager.py)
        ("a/data/x", "a/data", "x"),
        ("a/data/x/y", "a/data/", "x/y"),
        ("a/data", "a/data", None),
        ("a/data/", "a/data", None),
        ("a/data_old/x", "a/data", None),
        ("b/a/data/x", "a/data", None),
    ],
)
def test_a_path_under_a_folder_is_relative_to_it_and_none_other_is(
    path, folder, expected
):
    assert tree_relative(path, folder) == expected


class IsPlainPathTests(TestCase):
    def test_a_path_is_plain_when_no_name_in_it_is_empty_dot_or_dot_dot(self):
        for path in ("home", "home/u/a.txt", "home/u/.hidden", "home/u/a..b"):
            with self.subTest(path=path):
                self.assertTrue(is_plain_path(path))
        for path in (
            "",
            "/home/u",
            "home/u/",
            "home//u",
            "home/./u",
            "home/u/..",
            "..",
        ):
            with self.subTest(path=path):
                self.assertFalse(is_plain_path(path))


class ObjectStoragePathTests(PathContractTests, TransferContractTests, TestCase):
    """The path contract on the code that Swift and S3 share.

    It also has the cases only an object store has, and pfcon's transfer contract.
    """

    def setUp(self):
        self.manager = MemoryStorage()

    def test_an_object_and_a_folder_of_one_name_are_one_path_a_slash_the_folder(self):
        self.upload("test/a", "test/a/x", "test/a-b")

        self.assertEqual(self.manager.ls("test/a"), ["test/a", "test/a/x"])
        self.assertEqual(self.manager.ls("test/a", limit=1), ["test/a"])
        self.assertEqual(self.manager.ls("test/a/"), ["test/a/x"])


class InterruptedWait(BaseException):
    """An exception raised in the calling thread while it waits, as by a signal."""


@contextlib.contextmanager
def released_at_shutdown(release: threading.Event):
    """Set ``release`` when ``each_at_once`` shuts its pool down.

    The calls under way wait for ``release``. It is set after ``each_at_once`` has
    cancelled the calls not started, and before the pool waits for those under way.
    """
    shutdown = ThreadPoolExecutor.shutdown

    def released(pool, *args, **kwargs):
        release.set()
        return shutdown(pool, *args, **kwargs)

    with mock.patch.object(
        ThreadPoolExecutor, "shutdown", autospec=True, side_effect=released
    ):
        yield


class EachAtOnceTests(TestCase):
    """Tests of ``each_at_once``, which object storage transfers many files with.

    It makes a bounded number of calls at once, and takes a bounded number of items
    ahead. A failure is raised once the calls under way end, those not started dropped.
    """

    def test_every_item_is_called_with_at_most_the_workers_at_once(self):
        lock, running, most, called = threading.Lock(), [0], [0], []

        def call(i):
            with lock:
                running[0] += 1
                most[0] = max(most[0], running[0])
            time.sleep(0.002)
            with lock:
                running[0] -= 1
                called.append(i)

        each_at_once(call, ((i,) for i in range(50)), 4)

        self.assertEqual(sorted(called), list(range(50)))
        self.assertLessEqual(most[0], 4)

    def test_the_first_failure_is_raised_and_the_items_after_are_not_taken(self):
        taken = []

        def items():
            for i in range(1000):
                taken.append(i)
                yield (i,)

        def call(i):
            if i == 0:
                raise OSError("refused")

        with self.assertRaisesRegex(OSError, "refused"):
            each_at_once(call, items(), 4)
        self.assertLessEqual(len(taken), 2 * 4 + 1)

    def test_a_failure_of_the_items_ends_it_with_the_calls_not_started_dropped(self):
        started, release, called = threading.Semaphore(0), threading.Event(), []

        def call(i):
            started.release()
            release.wait(5)
            called.append(i)

        def items():
            # two calls under way, two waiting for a thread, then the listing fails
            yield from ((i,) for i in range(4))
            for _ in range(2):
                started.acquire(timeout=5)
            raise RuntimeError("a listing failed")

        with (
            released_at_shutdown(release),
            self.assertRaisesRegex(RuntimeError, "a listing failed"),
        ):
            each_at_once(call, items(), 2)
        self.assertEqual(sorted(called), [0, 1])

    def test_a_failure_among_the_last_calls_drops_those_not_started(self):
        release, called = threading.Event(), []

        def call(i):
            if i == 0:
                raise OSError("refused")
            release.wait(5)
            called.append(i)

        # all four taken at once: the failure comes while the last ones are waited for
        with (
            released_at_shutdown(release),
            self.assertRaisesRegex(OSError, "refused"),
        ):
            each_at_once(call, ((i,) for i in range(4)), 2)
        self.assertNotIn(3, called)

    def test_an_exception_in_the_calling_thread_is_raised_once_the_calls_end(self):
        started, release, called = threading.Semaphore(0), threading.Event(), []

        def call(i):
            started.release()
            release.wait(5)
            called.append(i)

        def interrupted(*args, **kwargs):
            for _ in range(2):
                started.acquire(timeout=5)
            raise InterruptedWait()  # while it waits for a call to end

        with (
            mock.patch("pfcon.storage.storagemanager.wait", interrupted),
            released_at_shutdown(release),
            self.assertRaises(InterruptedWait),
        ):
            each_at_once(call, ((i,) for i in range(6)), 2)
        # the two under way ended before it was raised, the two waiting never ran
        self.assertEqual(sorted(called), [0, 1])


@pytest.mark.parametrize(
    ("path", "plain"),
    [("/home/u/x/", "home/u/x"), (" home/u/x\n", "home/u/x"), ("home", "home")],
)
def test_a_plain_path_loses_the_space_and_slashes_around_it(path, plain):
    assert plain_path(path) == plain


@pytest.mark.parametrize("path", ["", " / ", "home//u", "home/./u", "home/u/.."])
def test_a_path_that_is_not_plain_raises(path):
    with pytest.raises(ValueError, match="Invalid input path"):
        plain_path(path)


class ObjectStorageTreeTests(TestCase):
    def test_a_tree_leaves_out_the_markers_of_folders(self):
        storage = MemoryStorage("test/a/", "test/a/x", "test/a/sub/", "test/a/sub/y")

        self.assertEqual(
            [(obj.path, obj.size) for obj in storage.tree("test/a")],
            [("test/a/sub/y", 12), ("test/a/x", 8)],
        )
        self.assertIn("test/a/", storage.ls("test/a"))  # a listing has the markers


def test_the_transfers_of_many_files_go_out_several_at_once(tmp_path):
    storage = MemoryStorage()
    upload = storage._upload

    def slow_upload(client, obj_path, file_path):
        time.sleep(0.001)
        upload(client, obj_path, file_path)

    storage._upload = slow_upload
    paths = local_files(tmp_path, 40)
    storage.upload_objs((f"test/d/{i}", path) for i, path in enumerate(paths))

    assert sorted(storage.ls("test/d")) == sorted(f"test/d/{i}" for i in range(40))
    assert 1 < len(storage.clients) <= ObjectStorageManager.TRANSFER_THREADS


def test_each_thread_transfers_with_the_client_its_own(tmp_path):
    storage = MemoryStorage(*(f"test/s/{i}" for i in range(40)))
    seen = []
    download = storage._download

    def recorded(client, obj_path, file_path):
        seen.append((client, threading.get_ident()))
        time.sleep(0.001)
        download(client, obj_path, file_path)

    storage._download = recorded
    storage.download_objs((f"test/s/{i}", str(tmp_path / str(i))) for i in range(40))

    assert len(seen) == 40
    assert all(client == thread for client, thread in seen)


def test_a_failed_transfer_is_raised_once_the_others_end_and_the_clients_go(tmp_path):
    storage = MemoryStorage(*(f"test/s/{i}" for i in range(40)))
    del storage.objects["test/s/7"]
    events = []
    clients, download = storage._clients, storage._download

    @contextlib.contextmanager
    def recorded_clients():
        events.append("open")
        try:
            with clients() as client:
                yield client
        finally:
            events.append("closed")

    def slow_download(client, obj_path, file_path):
        events.append("start")
        try:
            time.sleep(0.01)  # so that some are under way when the failure comes
            download(client, obj_path, file_path)
        finally:
            events.append("end")

    storage._clients, storage._download = recorded_clients, slow_download
    with pytest.raises(FileNotFoundError, match="test/s/7"):
        storage.download_objs(
            (f"test/s/{i}", str(tmp_path / str(i))) for i in range(40)
        )

    assert events[0] == "open" and events[-1] == "closed"
    assert events.count("start") == events.count("end") < 40


def test_the_transfers_move_8_files_at_once_and_download_1_mib_at_a_time():
    # the bounds of the issue: memory for 8 chunks, not for 8 files
    assert ObjectStorageManager.TRANSFER_THREADS == 8
    assert ObjectStorageManager.CHUNK_SIZE == 2**20


def test_as_many_transfers_as_threads_are_under_way_together(tmp_path):
    storage = MemoryStorage()
    together = threading.Barrier(ObjectStorageManager.TRANSFER_THREADS, timeout=5)
    upload = storage._upload

    def upload_together(client, obj_path, file_path):
        together.wait()  # it breaks unless that many transfers wait at once
        upload(client, obj_path, file_path)

    storage._upload = upload_together
    paths = local_files(tmp_path, 2 * ObjectStorageManager.TRANSFER_THREADS)
    storage.upload_objs((f"test/d/{i}", path) for i, path in enumerate(paths))

    assert len(storage.objects) == len(paths)


def cut_after_a_chunk(storage, times):
    """Make the store's downloads write a chunk, then fail, that many times."""
    download, tries = storage._download, []

    def cut(client, obj_path, file_path):
        tries.append(obj_path)
        if len(tries) <= times:
            with open(file_path, "wb") as f:
                f.write(storage.objects[obj_path][: storage.CHUNK_SIZE])
            raise ConnectionError(f"{obj_path} cut short")
        download(client, obj_path, file_path)

    storage._download = cut
    return tries


def test_a_download_cut_short_is_tried_again_and_written_whole(tmp_path):
    storage = MemoryStorage("test/a.txt")
    storage.CHUNK_SIZE = 4
    tries = cut_after_a_chunk(storage, times=1)

    storage.download_objs([("test/a.txt", str(tmp_path / "a.txt"))])

    assert tries == ["test/a.txt", "test/a.txt"]
    assert (tmp_path / "a.txt").read_bytes() == b"test/a.txt"


def test_a_download_cut_short_at_each_try_leaves_no_part_of_its_file(tmp_path, caplog):
    storage = MemoryStorage("test/a.txt")
    storage.CHUNK_SIZE = 4
    tries = cut_after_a_chunk(storage, times=5)

    with pytest.raises(ConnectionError, match="cut short"):
        storage.download_objs([("test/a.txt", str(tmp_path / "a.txt"))])

    assert len(tries) == storage.retry.attempts == 5
    assert not (tmp_path / "a.txt").exists()
    assert len(caplog.records) == 5  # Retry logs each error


def test_an_upload_that_fails_is_tried_again(tmp_path):
    storage = MemoryStorage()
    upload, tries = storage._upload, []

    def fails_once(client, obj_path, file_path):
        tries.append(obj_path)
        if len(tries) == 1:
            raise ConnectionError("refused")
        upload(client, obj_path, file_path)

    storage._upload = fails_once
    [path] = local_files(tmp_path, 1)
    storage.upload_objs([("test/up.txt", path)])

    assert tries == ["test/up.txt", "test/up.txt"]
    assert storage.objects["test/up.txt"] == b"file 0"


def test_as_many_downloads_as_threads_are_under_way_together(tmp_path):
    count = 2 * ObjectStorageManager.TRANSFER_THREADS
    storage = MemoryStorage(*(f"test/s/{i}" for i in range(count)))
    together = threading.Barrier(ObjectStorageManager.TRANSFER_THREADS, timeout=5)
    download = storage._download

    def download_together(client, obj_path, file_path):
        together.wait()  # it breaks unless that many downloads wait at once
        download(client, obj_path, file_path)

    storage._download = download_together
    storage.download_objs((f"test/s/{i}", str(tmp_path / str(i))) for i in range(count))

    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(map(str, range(count)))
