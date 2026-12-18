"""The storage managers' base classes and path helpers, after CUBE's core/storage.

Their names, signatures and docstrings are those of CUBE's storagemanager.py, so that a
fix ports as a diff. They are what pfcon's storage uses, and what CUBE's path contract
tests. The transfers between storage and local files are pfcon's own: CUBE copies
objects within storage instead. The op-job images run this module, so it imports only
the standard library and retry.py.
"""

import abc
import contextlib
import os
import threading
from concurrent.futures import (
    FIRST_COMPLETED,
    FIRST_EXCEPTION,
    Future,
    ThreadPoolExecutor,
    wait,
)
from contextlib import AbstractContextManager
from itertools import chain
from typing import (
    AbstractSet,
    Any,
    AnyStr,
    Callable,
    Iterable,
    Iterator,
    List,
    NamedTuple,
    Optional,
    Set,
    Tuple,
    override,
)

from .retry import Retry


class StorageObject(NamedTuple):
    """An object in storage: its path and its size in bytes."""

    path: str
    size: int


def is_plain_path(path: str) -> bool:
    """Return whether a path is plain: no name in it is empty, '.' or '..'."""
    # So a plain path neither starts nor ends with a slash. It names the same place on
    # every storage, while '..' names the folder above only on a filesystem.
    return all(name not in ("", ".", "..") for name in path.split("/"))


def in_tree(path: str, folder: str) -> bool:
    """Return whether a path is a given folder or a path under it."""
    # a/data/x is in the tree of a/data, but a/data_2/x is not
    folder = folder.rstrip("/")
    return path.rstrip("/") == folder or path.startswith(folder + "/")


def in_a_tree(path: str, folders: AbstractSet[str]) -> bool:
    """Return whether a path is one of the given folders or a path under one."""
    # pfcon's own: in_tree for many folders, none ending with a slash. It looks up each
    # folder above the path, so its time does not grow with their number.
    while path and path not in folders:
        path = path.rpartition("/")[0]
    return bool(path)


def tree_relative(path: str, folder: str) -> Optional[str]:
    """Return a path relative to a folder it is below, or None."""
    # x/y for a/data/x/y in a/data. None for the folder itself, and for a path outside
    # its tree such as a/data_old/x.
    folder, path = folder.rstrip("/"), path.rstrip("/")
    return path[len(folder) + 1 :] if path.startswith(folder + "/") else None


def plain_path(path: str) -> str:
    """Return a path without the space and slashes around it, or raise ValueError."""
    # pfcon's own: CUBE checks each path it stores this way, but a link file may hold
    # any path.
    stripped = path.strip().strip("/")
    if not is_plain_path(stripped):
        raise ValueError(f"Invalid input path: {path}")
    return stripped


def each_at_once(function: Callable, items: Iterable[tuple], workers: int) -> None:
    """Call ``function(*item)`` for each of ``items``, on ``workers`` threads.

    ``items`` may be a generator of any length. At most twice as many items as threads
    are submitted and not done at any time. A call that raises stops it: the calls not
    started are cancelled, and those already running are waited for. Then its
    exception is raised. An exception raised by ``items``, or in the calling thread
    while it waits (a task's soft time limit), stops it the same way. It too is raised
    only once the running calls have ended, so that nothing they do comes after it.
    """
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending: Set[Future] = set()
        try:
            for item in items:
                if len(pending) >= 2 * workers:
                    done, pending = wait(pending, return_when=FIRST_COMPLETED)
                    _raise_failure(done)
                pending.add(pool.submit(function, *item))
            done, pending = wait(pending, return_when=FIRST_EXCEPTION)
            _raise_failure(done)
        except BaseException:
            for future in pending:
                future.cancel()
            raise


def _raise_failure(done: Set[Future]) -> None:
    """Raise the exception of a finished call that raised, if any did."""
    for future in done:
        future.result()


class _FileTurns:
    """Lets one transfer at a time write a local file, in the order of the pairs.

    It remembers only the files being written, however many pairs there are.
    """

    def __init__(self) -> None:
        self._busy: Set[str] = set()
        self._freed = threading.Condition()

    def take(self, pairs: Iterable[Tuple[str, str]]) -> Iterator[Tuple[str, str]]:
        """Yield each (object, local file) pair once no other transfer has its file."""
        for obj_path, file_path in pairs:
            with self._freed:
                while file_path in self._busy:
                    self._freed.wait()
                self._busy.add(file_path)
            yield obj_path, file_path

    def end(self, file_path: str) -> None:
        """Let the next pair of a file go, as its transfer has ended."""
        with self._freed:
            self._busy.remove(file_path)
            self._freed.notify()


def _unless_empty[T](items: Iterable[T]) -> Optional[Iterator[T]]:
    """Return an iterator of the items, or None when there is none."""
    iterator = iter(items)
    for first in iterator:
        return chain([first], iterator)
    return None


class StorageManager(abc.ABC):
    """Interface between ChRIS and its file storage backend.

    ``StorageManager`` methods implement helper functions for browsing stored files and
    retrieving file data. These functions are analogous to ``ls``, ``stat``, and
    ``cat`` commands.

    A path names an object or a folder on every backend, as on a filesystem. The
    operations on paths reach the object at the path and the objects under the folder
    it names. That holds for ls and path_exists. They never reach the objects of a
    sibling whose name only starts with it (``a/data_2`` beside ``a/data``). A path that
    ends with a slash names a folder only, and the empty path names nothing.
    """

    @abc.abstractmethod
    def create_container(self) -> None:
        """Create the container where all ChRIS file data is to be stored.

        For Swift, a container is... a container. For S3, a container is a bucket.

        For a plain filesystem, a container is simply the top-level/parent directory.
        """
        ...

    @abc.abstractmethod
    def ls(self, path: str, limit: Optional[int] = None) -> List[str]:
        """Return the object at ``path`` and the objects under the folder ``path``.

        With ``limit`` (1 or more), it returns that many at most, in no given order. The
        listing stops there, however many there are.
        """
        ...

    @abc.abstractmethod
    def tree(self, path: str) -> Iterator[StorageObject]:
        """Yield what ``ls(path)`` lists, with sizes, as the listing reads them.

        These are the object at ``path`` and the objects under the folder ``path``.
        Swift and S3 leave out every key that ends with a slash (the marker of a
        folder).
        """
        ...

    @abc.abstractmethod
    def path_exists(self, path: str) -> bool:
        """Return whether an object is at ``path`` or under the folder ``path``."""
        ...

    @abc.abstractmethod
    def obj_exists(self, file_path: str) -> bool:
        """Return whether the given path is an existing file."""
        ...

    def upload_obj(
        self, file_path: str, contents: AnyStr, content_type: Optional[str] = None
    ) -> None:
        """Upload file data to the storage service.

        :param file_path: file path to upload to
        :param contents: file data
        :param content_type: optional media type, e.g. "text/plain"
        """
        ...

    @abc.abstractmethod
    def download_obj(self, file_path: str) -> bytes:
        """Download file data from the storage service."""
        ...

    def delete_obj(self, file_path: str) -> None:
        """Delete the object at ``file_path``.

        One that is not there counts as deleted (by another task, say). That is no
        error, and no request is made again for it.
        """
        ...

    def is_missing(self, error: Exception) -> bool:
        """Return whether an error of this manager says that an object is not there."""
        # a filesystem's FileNotFoundError: Swift and S3 say it their own way
        return isinstance(error, FileNotFoundError)

    # pfcon's own: a copy job moves files from storage into the storeBase

    #: the folders that listings left out: they may not be read, or have changed
    left_out: AbstractSet[str] = frozenset()

    #: how many transfers ``download_objs`` and ``upload_objs`` make at once
    TRANSFER_THREADS = 8
    #: the most bytes of a file that a download holds at once
    CHUNK_SIZE = 2**20

    def download_objs(self, pairs: Iterable[Tuple[str, str]]) -> None:
        """Write the object of each (object, local file) pair to its file.

        ``pairs`` may be a generator of any length, which is read as the transfers go.
        With no pair, nothing is asked of the storage.

        A file's folders are made. Pairs with the same file are transferred one after
        the other, so the last one's object stays. A missing object raises an error that
        ``is_missing`` accepts, and the pairs not started are not transferred. A
        download that fails leaves no file at its path, not even one that was there.
        """
        some = _unless_empty(pairs)
        if some is None:
            return

        turns = _FileTurns()
        with self._downloader() as download:

            def run(obj_path: str, file_path: str) -> None:
                try:
                    os.makedirs(os.path.dirname(file_path) or ".", exist_ok=True)
                    download(obj_path, file_path)
                except BaseException:
                    # A part of the file would pass for the whole. A copy job tried
                    # again writes it anew. Should the removal fail, the error stays.
                    with contextlib.suppress(OSError):
                        os.remove(file_path)
                    raise
                finally:
                    turns.end(file_path)

            # A download waits on its storage most of the time, so several at once end
            # sooner.
            each_at_once(run, turns.take(some), self.TRANSFER_THREADS)

    @abc.abstractmethod
    def _downloader(self) -> AbstractContextManager[Callable[[str, str], None]]:
        """Return a context whose value writes an object to its file, in any thread."""
        ...


class ObjectStorageManager(StorageManager):
    """What Swift and S3 do alike.

    They list objects by a raw prefix of their names. So the listing of ``a/data``
    holds the objects of ``a/data_2`` too. The operations on paths list a path's
    objects with ``_tree``, which keeps to the path.
    """

    # pfcon's own: the retries of each request and transfer, which a missing object
    # ends at once
    retry: Retry

    @abc.abstractmethod
    def _objects(
        self, prefix: str, limit: Optional[int] = None
    ) -> Iterator[StorageObject]:
        """Yield every object whose name starts with ``prefix``, with its size.

        They come in the order of their names, ``limit`` of them at most when given. A
        page of a listing is read at a time.
        """
        ...

    def _tree(self, path: str, limit: Optional[int] = None) -> Iterator[StorageObject]:
        """Yield the object at ``path``, then the objects under the folder ``path``.

        It yields ``limit`` of them at most. Swift and S3 list names in their binary
        order, where a name comes before every longer name that starts with it. So a
        listing of one object by the prefix ``path`` holds the object at ``path`` when
        there is one. A ``path`` that ends with a slash names the folder only.
        """
        folder = path.rstrip("/")
        if not folder:
            return

        if path == folder:
            first = next(self._objects(folder, 1), None)

            if first is not None and first.path == folder:
                yield first
                if limit is not None:
                    limit -= 1

        if limit is None or limit > 0:
            yield from self._objects(folder + "/", limit)

    @override
    def ls(self, path: str, limit: Optional[int] = None) -> List[str]:
        return [obj.path for obj in self._tree(path, limit)]

    @override
    def tree(self, path: str) -> Iterator[StorageObject]:
        return (obj for obj in self._tree(path) if not obj.path.endswith("/"))

    @override
    def path_exists(self, path: str) -> bool:
        return next(self._tree(path, 1), None) is not None

    @override
    def _downloader(self) -> AbstractContextManager[Callable[[str, str], None]]:
        return self._transfers(self._download)

    def upload_objs(
        self, pairs: Iterable[Tuple[str, str]], skip_stored: bool = False
    ) -> None:
        """Store each pair's local file as its object, several at once.

        ``pairs`` is read as ``download_objs`` reads it. With ``skip_stored``, an object
        that is there already is left as it is, which costs a request for each file.
        """
        some = _unless_empty(pairs)
        if some is None:
            return

        transfer = self._upload_missing if skip_stored else self._upload
        with self._transfers(transfer) as upload:
            each_at_once(upload, some, self.TRANSFER_THREADS)

    def _upload_missing(self, client: Any, obj_path: str, file_path: str) -> None:
        """Send a file to an object unless one is there, in one try."""
        if not self._stored(client, obj_path):
            self._upload(client, obj_path, file_path)

    @contextlib.contextmanager
    def _transfers(
        self, transfer: Callable[[Any, str, str], None]
    ) -> Iterator[Callable[[str, str], None]]:
        """Yield what moves a file with its thread's client, under the retries."""
        # Each try moves the whole file from its start, so a body cut short is tried
        # again as a request that fails is.
        with self._clients() as client:

            def retried(obj_path: str, file_path: str) -> None:
                self.retry(lambda: transfer(client(), obj_path, file_path))

            yield retried

    @abc.abstractmethod
    def _clients(self) -> AbstractContextManager[Callable[[], Any]]:
        """Return a context whose value gives each thread of a transfer its client."""
        ...

    @abc.abstractmethod
    def _stored(self, client: Any, obj_path: str) -> bool:
        """Return whether an object is there, in one try."""
        ...

    @abc.abstractmethod
    def _download(self, client: Any, obj_path: str, file_path: str) -> None:
        """Write an object to a file from its start, a chunk at a time, in one try."""
        ...

    @abc.abstractmethod
    def _upload(self, client: Any, obj_path: str, file_path: str) -> None:
        """Send a file to an object from its start, in one try."""
        ...
