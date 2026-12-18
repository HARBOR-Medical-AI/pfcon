"""The Swift or S3 storage of an op job, from the settings in its environment.

pfcon gives each Swift or S3 copy job and upload job the settings of its storage, as
environment variables (``BaseJobList._build_swift_env`` and ``_build_s3_env``). The
workers build their storage here. The op-job images run this module, so it imports a
mode's storage client only when that mode is asked for.
"""

import os
from typing import Any

from .object_storage import ObjectStorage

#: the seconds a Swift connection waits on its socket, as botocore does by default
SWIFT_TIMEOUT = 60


def object_storage_from_env(storage_env: str) -> ObjectStorage:
    """Return the Swift or S3 storage that the job's environment sets."""
    if storage_env == "swift":
        from .swift_storage import SwiftStorage

        return SwiftStorage(swift_settings())

    if storage_env == "s3":
        from .s3_storage import S3Storage

        return S3Storage(s3_settings())

    raise ValueError(f"Unsupported storage_env: {storage_env}")


def swift_settings() -> dict[str, Any]:
    """Return the settings of Swift storage, from the job's environment."""
    # swiftclient has no timeout of its own: one hung transfer would hang the job
    return {
        "SWIFT_CONTAINER_NAME": os.environ["SWIFT_CONTAINER_NAME"],
        "SWIFT_CONNECTION_PARAMS": {
            "user": os.environ["SWIFT_USERNAME"],
            "key": os.environ["SWIFT_KEY"],
            "authurl": os.environ["SWIFT_AUTH_URL"],
            "timeout": SWIFT_TIMEOUT,
        },
    }


def s3_settings() -> dict[str, Any]:
    """Return the settings of S3 storage, from the job's environment."""
    return {
        "S3_BUCKET_NAME": os.environ["S3_BUCKET_NAME"],
        "S3_CONNECTION_PARAMS": {
            "endpoint_url": os.environ["S3_ENDPOINT_URL"],
            "access_key": os.environ["S3_ACCESS_KEY"],
            "secret_key": os.environ["S3_SECRET_KEY"],
            "region_name": os.environ.get("S3_REGION_NAME", "us-east-1"),
        },
    }
