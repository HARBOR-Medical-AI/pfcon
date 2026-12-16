"""S3-compatible storage manager module.

It supports any S3-compatible backend, such as AWS S3, MinIO or Ceph RGW. SeaweedFS
works too, and Azure Blob Storage through an S3Proxy gateway.

NOTE on boto3 >= 1.36.0 (January 2025): AWS enabled automatic CRC checksums on
PutObject and checksum validation on GetObject by default. The ETags of other services
are not MD5 hashes. So this breaks S3-compatible services such as MinIO, Ceph and
S3Proxy. We disable it with botocore.config.Config below.
"""

import logging
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from .retry import Retry


logger = logging.getLogger(__name__)


# boto3 config for S3-compatible backends:
# - path addressing: required for non-AWS endpoints (no virtual-hosted bucket DNS)
# - checksum disabled: boto3 >= 1.36.0 auto-CRC breaks non-AWS S3 implementations
_S3_CLIENT_CONFIG = Config(
    s3={"addressing_style": "path"},
    request_checksum_calculation="when_required",
    response_checksum_validation="when_required",
)


class S3Manager(object):
    retry = Retry(ClientError)

    def __init__(self, bucket_name: str, conn_params: dict[str, Any]) -> None:
        self.bucket_name = bucket_name
        self.conn_params = conn_params
        self._client: Any = None

    def get_client(self) -> Any:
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

    def create_container(self) -> None:
        """Create the S3 bucket if it does not already exist."""
        client = self.get_client()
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

    def ls(self, path: str) -> list[str]:
        """Return a list of object keys in the bucket with the given path as prefix."""
        if not path:
            return []
        client = self.get_client()

        # each attempt lists from the first page: a page that fails lists no key twice
        def list_keys() -> list[str]:
            paginator = client.get_paginator("list_objects_v2")
            pages = paginator.paginate(Bucket=self.bucket_name, Prefix=path)
            return [obj["Key"] for page in pages for obj in page.get("Contents", [])]

        return self.retry(list_keys)

    def path_exists(self, path: str) -> bool:
        """Return True if any objects exist under the given path prefix."""
        client = self.get_client()
        resp = self.retry(
            lambda: client.list_objects_v2(
                Bucket=self.bucket_name, Prefix=path, MaxKeys=1
            )
        )
        count: int = resp.get("KeyCount", 0)
        return count > 0

    def obj_exists(self, file_path: str) -> bool:
        """Return True if an object exists at the exact key."""
        client = self.get_client()

        def head() -> bool:
            try:
                client.head_object(Bucket=self.bucket_name, Key=file_path)
            except ClientError as e:
                if e.response["Error"]["Code"] == "404":
                    return False
                raise
            return True

        return self.retry(head)

    def upload_obj(
        self, file_path: str, contents: str | bytes, content_type: str | None = None
    ) -> None:
        """Upload data to S3 at the given key."""
        body = contents.encode("utf-8") if isinstance(contents, str) else contents
        client = self.get_client()
        put_kwargs: dict[str, Any] = {
            "Bucket": self.bucket_name,
            "Key": file_path,
            "Body": body,
        }
        if content_type:
            put_kwargs["ContentType"] = content_type
        self.retry(lambda: client.put_object(**put_kwargs))

    def download_obj(self, file_path: str) -> bytes:
        """Download object data from S3."""
        client = self.get_client()

        def get() -> bytes:
            resp = client.get_object(Bucket=self.bucket_name, Key=file_path)
            contents: bytes = resp["Body"].read()
            return contents

        return self.retry(get)

    def copy_obj(self, src: str, dst: str) -> None:
        """Copy an object within the same bucket."""
        client = self.get_client()
        copy_source = {"Bucket": self.bucket_name, "Key": src}
        self.retry(
            lambda: client.copy_object(
                Bucket=self.bucket_name, Key=dst, CopySource=copy_source
            )
        )

    def delete_obj(self, file_path: str) -> None:
        """Delete an object from S3."""
        client = self.get_client()
        self.retry(lambda: client.delete_object(Bucket=self.bucket_name, Key=file_path))
