"""Swift storage manager module."""

import contextlib
import logging
import os
import threading
from typing import Any, AnyStr, Callable, Iterator, List, Optional, override

from swiftclient import Connection
from swiftclient.exceptions import ClientException
from urllib3.exceptions import HTTPError

from .new_file import NewFile
from .retry import Retry
from .storagemanager import ObjectStorageManager, StorageObject


logger = logging.getLogger(__name__)


class SwiftManager(ObjectStorageManager):
    #: Swift's default listing limit: the most objects a listing request may ask for
    PAGE_SIZE = 10000

    def __init__(self, container_name: str, conn_params: dict[str, Any]) -> None:
        self.container_name = container_name
        # swift storage connection parameters dictionary
        self.conn_params = conn_params
        # swift storage connection object
        self._conn: Connection | None = None
        # Each request but create_container's, though not a missing object's again.
        # Also each body cut short: urllib3's error, which swiftclient lets through once
        # it stops resuming a body. requests wraps a request's errors, tried already.
        self.retry = Retry((ClientException, HTTPError), gives_up_on=self.is_missing)

    def __get_connection(self) -> Connection:
        """Return the manager's connection to swift storage, made at the first call."""
        if self._conn is None:
            self._conn = self._new_connection()
        return self._conn

    def _new_connection(self, **params: Any) -> Connection:
        """Return a new connection with the manager's parameters and the ones given."""
        # The ones given may be a storage URL and a token to start with. Making the
        # connection sends no request: it authenticates at its first one, where a
        # failure surfaces.
        return Connection(**self.conn_params, **params)

    @override
    def create_container(self) -> None:
        """Create the storage container."""
        conn = self.__get_connection()
        try:
            conn.put_container(self.container_name)
        except ClientException as e:
            logger.error(str(e))
            raise

    @override
    def _objects(
        self, prefix: str, limit: Optional[int] = None
    ) -> Iterator[StorageObject]:
        for page in self._pages(prefix, limit):
            for obj in page:
                yield StorageObject(obj["name"], obj["bytes"])

    def _pages(self, prefix: str, limit: Optional[int] = None) -> Iterator[List[dict]]:
        """Yield the objects whose names start with ``prefix``, a page at a time.

        Each object has its ``name``, ``bytes`` and so on. Each page is that of a
        listing request after the last one's last name. With ``limit`` there are that
        many objects in all at most.

        - Without ``limit`` a request takes a page of Swift's own size (its listing
          limit), and the listing ends with an empty page.
        - With ``limit`` a request asks for what is left of it, 10,000 at most. That is
          Swift's default listing limit: it refuses more than its own with a 412. The
          listing ends with a page shorter than asked.

        A request that fails is made again on its own, up to 5 tries in all, so nothing
        is listed twice.
        """
        conn = self.__get_connection()
        marker, left = "", limit

        while left is None or left > 0:
            asked = self.PAGE_SIZE if left is None else min(left, self.PAGE_SIZE)
            page = self._list(conn, prefix, marker, None if left is None else asked)
            if not page:
                return
            yield page
            if left is not None:
                if len(page) < asked:
                    return
                left -= len(page)
            marker = page[-1]["name"]

    def _list(
        self, conn: Connection, prefix: str, marker: str, limit: Optional[int]
    ) -> List[dict]:
        """Return one page of a listing, in up to 5 tries of its request."""
        page: List[dict] = self.retry(
            lambda: conn.get_container(
                self.container_name, prefix=prefix, marker=marker, limit=limit
            )[1]
        )
        return page

    @override
    def obj_exists(self, obj_path: str) -> bool:
        """Return True/False if passed object exists in swift storage."""
        conn = self.__get_connection()
        return self.retry(lambda: self._stored(conn, obj_path))

    @override
    def _stored(self, client: Connection, obj_path: str) -> bool:
        try:
            client.head_object(self.container_name, obj_path)
        except ClientException as e:
            if self.is_missing(e):
                return False
            raise
        return True

    @override
    def upload_obj(
        self, swift_path: str, contents: AnyStr, content_type: Optional[str] = None
    ) -> None:
        """Upload an object (a file contents) into swift storage."""
        conn = self.__get_connection()
        self.retry(
            lambda: conn.put_object(
                self.container_name,
                swift_path,
                contents=contents,
                content_type=content_type,
            )
        )

    @override
    def download_obj(self, obj_path: str) -> bytes:
        """Download an object from swift storage."""
        conn = self.__get_connection()
        _, obj_contents = self.retry(
            lambda: conn.get_object(self.container_name, obj_path)
        )
        contents: bytes = obj_contents
        return contents

    @override
    def delete_obj(self, obj_path: str) -> None:
        """Delete an object from swift storage.

        One that is not there (404) counts as deleted.
        """
        conn = self.__get_connection()
        try:
            self.retry(lambda: conn.delete_object(self.container_name, obj_path))
        except ClientException as e:
            if not self.is_missing(e):
                raise

    @override
    def is_missing(self, error: Exception) -> bool:
        return isinstance(error, ClientException) and error.http_status == 404

    @contextlib.contextmanager
    @override
    def _clients(self) -> Iterator[Callable[[], Connection]]:
        """Yield what gives each thread of the transfers a connection of its own.

        Threads may not share a swiftclient ``Connection``. So each thread makes its own
        at its first transfer, and all are closed when the transfers end. They start
        with the storage URL and the token of the manager's connection, so that the
        threads do not each ask Swift for one.

        A manager's connection with no token gets one with a HEAD of the account, under
        the manager's retries. The library tries that request again too, as it would not
        a bare ``get_auth``. When Swift refuses an expired token, swiftclient
        authenticates that connection again and makes the request once more.
        """
        conn = self.__get_connection()
        if not (conn.url and conn.token):
            self.retry(conn.head_account)
        auth = {"preauthurl": conn.url, "preauthtoken": conn.token}
        local, connections = threading.local(), []

        def client() -> Connection:
            thread_conn = getattr(local, "conn", None)
            if thread_conn is None:
                thread_conn = local.conn = self._new_connection(**auth)
                connections.append(thread_conn)
            return thread_conn

        try:
            yield client
        finally:
            for thread_conn in connections:
                thread_conn.close()

    @override
    def _download(self, client: Connection, obj_path: str, file_path: str) -> None:
        # swiftclient resumes a body cut short a few times. The file opens once Swift
        # has the object, and the body closes even when a write fails.
        _, body = client.get_object(
            self.container_name, obj_path, resp_chunk_size=self.CHUNK_SIZE
        )
        with contextlib.closing(body), NewFile(file_path) as f:
            for chunk in body:
                f.write(chunk)

    @override
    def _upload(self, client: Connection, obj_path: str, file_path: str) -> None:
        # swiftclient sends the file a block at a time
        with open(file_path, "rb") as f:
            client.put_object(
                self.container_name,
                obj_path,
                contents=f,
                content_length=os.fstat(f.fileno()).st_size,
            )
