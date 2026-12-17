"""Call object storage again after an error, a few times, before giving up.

SwiftManager and S3Manager wrap each request and transfer in a Retry, but
create_container's. The op-job images copy pfcon/storage, so this module imports only
the standard library.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass


logger = logging.getLogger(__name__)


def _never(error: Exception) -> bool:
    """Give up on no error, so that each one is tried again."""
    return False


@dataclass(frozen=True)
class Retry:
    """A policy of retries for the errors of one storage client.

    Each error is logged. After the last attempt, its error goes to the caller. An error
    that ``gives_up_on`` accepts goes to the caller at once, unlogged: no try mends it.
    """

    errors: type[Exception] | tuple[type[Exception], ...]
    attempts: int = 5
    delay: float = 0.4  # seconds between two attempts
    gives_up_on: Callable[[Exception], bool] = _never  # a manager's is_missing, say

    def __call__[T](self, request: Callable[[], T]) -> T:
        """Return what the request returns, sending it again after an error."""
        attempt = 1
        while True:
            try:
                return request()
            except self.errors as e:
                if self.gives_up_on(e):
                    raise
                logger.error(str(e))
                if attempt >= self.attempts:
                    raise
            attempt += 1
            time.sleep(self.delay)
