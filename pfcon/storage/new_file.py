"""The local files that a job's transfers write.

They are pfcon's own: CUBE copies objects within storage instead. The op-job images run
this module, so it imports only the standard library.
"""

import os
from typing import BinaryIO, Self


class NewFile:
    """A local file that a transfer writes anew, in place of one that is there.

    It waits for the disk after each SYNC_SIZE bytes, and at its end. Data that is not
    on the disk yet counts in the memory of a job's container, and the kernel may kill
    the job for it. So the memory of a job does not depend on its files' sizes.
    """

    #: the most bytes of a file that wait for the disk
    SYNC_SIZE = 4 * 2**20

    def __init__(self, path: str) -> None:
        self._file = self._opened(path)
        self._waiting = 0  # the bytes written since the last wait

    @staticmethod
    def _opened(path: str) -> BinaryIO:
        """Open a new file, in place of one that is there."""
        # Never in that one, which may be read-only or in use. It may also be a hard
        # link to the file that the transfer reads, which would then lose its data.
        try:
            return open(path, "xb")
        except FileExistsError:
            os.remove(path)
            return open(path, "xb")

    def write(self, data: bytes) -> int:
        """Write data, then wait for the disk if enough of it is waiting."""
        self._waiting += len(data)
        written = self._file.write(data)
        if self._waiting >= self.SYNC_SIZE:
            self._sync()
        return written

    def _sync(self) -> None:
        self._file.flush()
        os.fdatasync(self._file.fileno())
        self._waiting = 0

    def fileno(self) -> int:
        """Return the descriptor of the file."""
        return self._file.fileno()

    def __enter__(self) -> Self:
        return self

    def __exit__(self, error: type[BaseException] | None, *_: object) -> None:
        with self._file:
            if error is None and self._waiting:  # small files too: many fill the memory
                self._sync()
