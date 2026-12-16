"""Call object storage again after an error, a few times, before giving up.

SwiftManager and S3Manager wrap each request in a Retry, but create_container's. The
op-job images copy pfcon/storage, so this module imports only the standard library.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Retry:
    """A policy of retries for the errors of one storage client.

    Each error is logged. After the last attempt, its error goes to the caller.
    """

    errors: type[Exception] | tuple[type[Exception], ...]
    attempts: int = 5
    delay: float = 0.4  # seconds between two attempts

    def __call__[T](self, request: Callable[[], T]) -> T:
        """Return what the request returns, sending it again after an error."""
        attempt = 1
        while True:
            try:
                return request()
            except self.errors as e:
                logger.error(str(e))
                if attempt >= self.attempts:
                    raise
            attempt += 1
            time.sleep(self.delay)
