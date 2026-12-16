"""Swift storage manager module."""

import logging
import os
from typing import Any

from swiftclient import Connection
from swiftclient.exceptions import ClientException

from .retry import Retry


logger = logging.getLogger(__name__)


class SwiftManager(object):
    retry = Retry(ClientException)

    def __init__(self, container_name: str, conn_params: dict[str, Any]) -> None:
        self.container_name = container_name
        # swift storage connection parameters dictionary
        self.conn_params = conn_params
        # swift storage connection object
        self._conn: Connection | None = None

    def get_connection(self) -> Connection:
        """Connect to swift storage and return the connection object."""
        if self._conn is None:
            self._conn = self.retry(lambda: Connection(**self.conn_params))
        return self._conn

    def create_container(self) -> None:
        """Create the storage container."""
        conn = self.get_connection()
        try:
            conn.put_container(self.container_name)
        except ClientException as e:
            logger.error(str(e))
            raise

    def ls(self, path: str, **kwargs: Any) -> list[str]:
        """Return a list of objects in the swift storage with the provided path
        as a prefix.
        """
        b_full_listing = kwargs.get("full_listing", True)
        if not path:
            return []
        conn = self.get_connection()
        _, ld_obj = self.retry(
            lambda: conn.get_container(
                self.container_name, prefix=path, full_listing=b_full_listing
            )
        )
        return [d_obj["name"] for d_obj in ld_obj]

    def path_exists(self, path: str) -> bool:
        """Return True/False if passed path exists in swift storage."""
        return len(self.ls(path, full_listing=False)) > 0

    def obj_exists(self, obj_path: str) -> bool:
        """Return True/False if passed object exists in swift storage."""
        conn = self.get_connection()

        def head() -> bool:
            try:
                conn.head_object(self.container_name, obj_path)
            except ClientException as e:
                if e.http_status == 404:
                    return False
                raise
            return True

        return self.retry(head)

    def upload_obj(self, swift_path: str, contents: str | bytes, **kwargs: Any) -> None:
        """Upload an object (a file contents) into swift storage."""
        conn = self.get_connection()
        self.retry(
            lambda: conn.put_object(
                self.container_name, swift_path, contents=contents, **kwargs
            )
        )

    def download_obj(self, obj_path: str, **kwargs: Any) -> bytes:
        """Download an object from swift storage."""
        conn = self.get_connection()
        _, obj_contents = self.retry(
            lambda: conn.get_object(self.container_name, obj_path, **kwargs)
        )
        contents: bytes = obj_contents
        return contents

    def copy_obj(self, obj_path: str, dest_path: str, **kwargs: Any) -> None:
        """Copy an object to a new destination in swift storage."""
        conn = self.get_connection()
        dest = os.path.join("/" + self.container_name, dest_path.lstrip("/"))
        self.retry(
            lambda: conn.copy_object(self.container_name, obj_path, dest, **kwargs)
        )

    def delete_obj(self, obj_path: str) -> None:
        """Delete an object from swift storage."""
        conn = self.get_connection()
        self.retry(lambda: conn.delete_object(self.container_name, obj_path))
