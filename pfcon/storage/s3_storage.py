"""Handle S3-based storage.

An in-network pfcon uses it to move a job's files between S3 and the storeBase.
"""

from collections.abc import Mapping
from typing import Any

from .object_storage import ObjectStorage
from .s3manager import S3Manager


class S3Storage(ObjectStorage):
    """S3 storage, in the bucket that the settings name."""

    def __init__(self, config: Mapping[str, Any]) -> None:
        super().__init__(config)
        self.manager = S3Manager(
            config["S3_BUCKET_NAME"], config["S3_CONNECTION_PARAMS"]
        )
