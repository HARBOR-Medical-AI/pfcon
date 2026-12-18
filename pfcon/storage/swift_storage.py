"""Handle Swift-based storage.

An in-network pfcon uses it to move a job's files between Swift and the storeBase.
"""

from collections.abc import Mapping
from typing import Any

from .object_storage import ObjectStorage
from .swiftmanager import SwiftManager


class SwiftStorage(ObjectStorage):
    """Swift storage, in the container that the settings name."""

    def __init__(self, config: Mapping[str, Any]) -> None:
        super().__init__(config)
        self.manager = SwiftManager(
            config["SWIFT_CONTAINER_NAME"], config["SWIFT_CONNECTION_PARAMS"]
        )
