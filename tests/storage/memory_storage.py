"""An object store kept in memory: CUBE's MemoryStorage, with pfcon's transfers."""

import contextlib
import threading
from itertools import islice
from typing import AnyStr, Iterator, Optional

from pfcon.storage.new_file import NewFile
from pfcon.storage.retry import Retry
from pfcon.storage.storagemanager import (
    ObjectStorageManager,
    StorageObject,
)


class MemoryStorage(ObjectStorageManager):
    """Objects in a dict: an object store as Swift and S3 are.

    Its listing of a prefix holds the names that start with it, in their order. A
    transfer moves a chunk at a time, and its client is the thread that makes it. A
    ConnectionError is its error that a try may mend.
    """

    def __init__(self, *paths):
        self.objects = {path: path.encode() for path in paths}
        self.clients = set()  # the clients that transfers had: one per thread
        self.retry = Retry(ConnectionError, delay=0, gives_up_on=self.is_missing)

    def create_container(self) -> None:
        pass

    def _objects(
        self, prefix: str, limit: Optional[int] = None
    ) -> Iterator[StorageObject]:
        names = (name for name in sorted(self.objects) if name.startswith(prefix))
        for name in islice(names, limit):
            yield StorageObject(name, len(self.objects[name]))

    def obj_exists(self, file_path: str) -> bool:
        return file_path in self.objects

    def _stored(self, client, obj_path):
        return self.obj_exists(obj_path)

    def upload_obj(
        self, file_path: str, contents: AnyStr, content_type: Optional[str] = None
    ):
        data = contents.encode() if isinstance(contents, str) else contents
        self.objects[file_path] = data

    def download_obj(self, file_path: str) -> bytes:
        if file_path not in self.objects:
            raise FileNotFoundError(file_path)
        return self.objects[file_path]

    def delete_obj(self, file_path: str) -> None:
        self.objects.pop(file_path, None)

    @contextlib.contextmanager
    def _clients(self):
        yield threading.get_ident

    def _download(self, client, obj_path, file_path):
        data = self.download_obj(obj_path)
        self.clients.add(client)
        with NewFile(file_path) as f:
            for start in range(0, len(data), self.CHUNK_SIZE):
                f.write(data[start : start + self.CHUNK_SIZE])

    def _upload(self, client, obj_path, file_path):
        self.clients.add(client)
        with open(file_path, "rb") as f:
            chunks = iter(lambda: f.read(self.CHUNK_SIZE), b"")
            self.objects[obj_path] = b"".join(chunks)
