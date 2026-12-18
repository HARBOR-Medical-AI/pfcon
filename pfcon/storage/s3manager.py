"""S3-compatible storage manager module.

It supports any S3-compatible backend, such as AWS S3, MinIO or Ceph RGW. SeaweedFS
works too, and Azure Blob Storage through an S3Proxy gateway.

NOTE on boto3 >= 1.36.0 (January 2025): AWS enabled automatic CRC checksums on
PutObject and checksum validation on GetObject by default. S3-compatible services such
as Ceph and S3Proxy do not all support them. So the botocore.config.Config below asks
for checksums only when an operation requires one.
"""

import contextlib
import logging
from typing import Any, AnyStr, Callable, Iterator, List, Optional, override

import boto3
from botocore.client import BaseClient
from botocore.config import Config
from botocore.exceptions import (
    ClientError,
    IncompleteReadError,
    ReadTimeoutError,
    ResponseStreamingError,
)

from .new_file import NewFile
from .retry import Retry
from .storagemanager import ObjectStorageManager, StorageObject


logger = logging.getLogger(__name__)


# boto3 config for S3-compatible backends:
# - path addressing: required for non-AWS endpoints (no virtual-hosted bucket DNS)
# - checksum disabled: boto3 >= 1.36.0 auto-CRC breaks non-AWS S3 implementations
_S3_CLIENT_CONFIG = Config(
    s3={"addressing_style": "path"},
    request_checksum_calculation="when_required",
    response_checksum_validation="when_required",
)


@contextlib.contextmanager
def _stalls_cut_short() -> Iterator[None]:
    """Raise a body read that times out as a body cut short, which is tried again."""
    # botocore tries again a request that stalls, then raises ReadTimeoutError. A body
    # that stalls raises it too, untried, as a read a few tries may mend.
    try:
        yield
    except ReadTimeoutError as e:
        raise ResponseStreamingError(error=e) from e


class S3Manager(ObjectStorageManager):
    #: the most keys S3 returns in one listing request
    PAGE_SIZE = 1000

    def __init__(self, bucket_name: str, conn_params: dict[str, Any]) -> None:
        self.bucket_name = bucket_name
        self.conn_params = conn_params
        self._client: BaseClient | None = None
        # Each request but create_container's, though not a missing object's again,
        # and each body cut short. botocore tries a request's own errors again itself.
        self.retry = Retry(
            (ClientError, ResponseStreamingError, IncompleteReadError),
            gives_up_on=self.is_missing,
        )

    def __get_client(self) -> BaseClient:
        """Connect to S3-compatible storage and return the client object."""
        if self._client is None:
            self._client = self.retry(
                lambda: boto3.client(
                    "s3",
                    endpoint_url=self.conn_params.get("endpoint_url"),
                    aws_access_key_id=self.conn_params.get("access_key"),
                    aws_secret_access_key=self.conn_params.get("secret_key"),
                    region_name=self.conn_params.get("region_name", "us-east-1"),
                    config=_S3_CLIENT_CONFIG,
                )
            )
        return self._client

    @override
    def create_container(self) -> None:
        """Create the S3 bucket if it does not already exist."""
        client = self.__get_client()
        try:
            client.head_bucket(Bucket=self.bucket_name)
        except ClientError as e:
            error_code = int(e.response["Error"]["Code"])
            if error_code == 404:
                create_kwargs: dict[str, Any] = {"Bucket": self.bucket_name}
                region = self.conn_params.get("region_name")
                if region and region != "us-east-1":
                    create_kwargs["CreateBucketConfiguration"] = {
                        "LocationConstraint": region
                    }
                client.create_bucket(**create_kwargs)
            else:
                logger.error(str(e))
                raise

    @override
    def _objects(
        self, prefix: str, limit: Optional[int] = None
    ) -> Iterator[StorageObject]:
        for page in self._pages(prefix, limit):
            for obj in page:
                yield StorageObject(obj["Key"], obj["Size"])

    def _pages(self, prefix: str, limit: Optional[int] = None) -> Iterator[List[dict]]:
        """Yield the objects whose keys start with ``prefix``, a page at a time.

        Each object has its ``Key``, ``Size`` and so on. Each page is that of a listing
        request. With ``limit`` there are that many objects in all at most. A request
        that fails is made again on its own (up to 5 tries), so nothing is listed twice.
        """
        client = self.__get_client()
        request: dict = {"Bucket": self.bucket_name, "Prefix": prefix}
        left = limit

        while left is None or left > 0:
            request["MaxKeys"] = (
                self.PAGE_SIZE if left is None else min(left, self.PAGE_SIZE)
            )
            resp = self._list(client, request)
            page = resp.get("Contents", [])
            if left is not None:
                left -= len(page)
            if page:
                yield page
            if not resp.get("IsTruncated"):
                return
            if not resp.get("NextContinuationToken"):
                raise ValueError(
                    f"The listing of {prefix} in bucket {self.bucket_name} "
                    f"is cut short without a continuation token"
                )
            request["ContinuationToken"] = resp["NextContinuationToken"]

    def _list(self, client: BaseClient, request: dict) -> dict:
        """Return the response to one listing request, tried up to 5 times."""
        response: dict = self.retry(lambda: client.list_objects_v2(**request))
        return response

    @override
    def obj_exists(self, file_path: str) -> bool:
        """Return True if an object exists at the exact key."""
        client = self.__get_client()
        return self.retry(lambda: self._stored(client, file_path))

    @override
    def _stored(self, client: BaseClient, obj_path: str) -> bool:
        try:
            client.head_object(Bucket=self.bucket_name, Key=obj_path)
        except ClientError as e:
            if self.is_missing(e):
                return False
            raise
        return True

    @override
    def upload_obj(
        self, file_path: str, contents: AnyStr, content_type: Optional[str] = None
    ) -> None:
        """Upload data to S3 at the given key."""
        body = contents.encode("utf-8") if isinstance(contents, str) else contents
        client = self.__get_client()
        put_kwargs: dict[str, Any] = {
            "Bucket": self.bucket_name,
            "Key": file_path,
            "Body": body,
        }
        if content_type:
            put_kwargs["ContentType"] = content_type
        self.retry(lambda: client.put_object(**put_kwargs))

    @override
    def download_obj(self, file_path: str) -> bytes:
        """Download object data from S3."""
        client = self.__get_client()

        def download() -> bytes:
            resp = client.get_object(Bucket=self.bucket_name, Key=file_path)
            with _stalls_cut_short():
                data: bytes = resp["Body"].read()
            return data

        return self.retry(download)

    @override
    def delete_obj(self, file_path: str) -> None:
        """Delete an object from S3.

        One that is not there counts as deleted. S3 itself answers so, and some
        S3-compatible services answer 404.
        """
        client = self.__get_client()
        try:
            self.retry(
                lambda: client.delete_object(Bucket=self.bucket_name, Key=file_path)
            )
        except ClientError as e:
            if not self.is_missing(e):
                raise

    @override
    def is_missing(self, error: Exception) -> bool:
        return isinstance(error, ClientError) and error.response.get("Error", {}).get(
            "Code"
        ) in ("404", "NoSuchKey")

    @contextlib.contextmanager
    @override
    def _clients(self) -> Iterator[Callable[[], BaseClient]]:
        """Yield what gives each thread of the transfers the manager's client."""
        # A boto3 client may be shared by threads, but not made by several at once. So
        # it is made here, in the calling thread, before any transfer.
        client = self.__get_client()
        yield lambda: client

    @override
    def _download(self, client: BaseClient, obj_path: str, file_path: str) -> None:
        # The file opens once S3 has the object, and the body closes even when a write
        # fails.
        body = client.get_object(Bucket=self.bucket_name, Key=obj_path)["Body"]
        with contextlib.closing(body), NewFile(file_path) as f, _stalls_cut_short():
            for chunk in body.iter_chunks(self.CHUNK_SIZE):
                f.write(chunk)

    @override
    def _upload(self, client: BaseClient, obj_path: str, file_path: str) -> None:
        # botocore sends the file a block at a time
        with open(file_path, "rb") as f:
            client.put_object(Bucket=self.bucket_name, Key=obj_path, Body=f)
