"""A storage manager of the files under a folder, which follows no symbolic link.

It comes after CUBE's plain_fs.py, for what a copy job does on a filesystem. That is to
list a path's files, read a link file and copy files out. The op-job images run this
module, so it imports only the standard library and the modules of pfcon/storage.
"""

import contextlib
import errno
import logging
import os
import shutil
import stat
from itertools import islice
from typing import Callable, Generator, Iterator, List, Optional, override

from .storagemanager import StorageManager, StorageObject, is_plain_path


logger = logging.getLogger(__name__)

# A folder above a walked path is opened for its path alone (Linux's O_PATH), which
# needs search permission, not read permission. It is never opened through a link.
_PATH = getattr(os, "O_PATH", os.O_RDONLY)
_FOLDER = _PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# A file is opened the same way. O_NONBLOCK keeps the open of a FIFO from waiting for
# a writer, and a regular file ignores it.
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


class SymbolicLinkError(ValueError):
    """A path goes through a symbolic link, which the manager never follows."""


class FilesystemManager(StorageManager):
    """The regular files under a base folder, reached through no symbolic link.

    An object is a regular file. A symbolic link is never one, whatever it points to. A
    plugin can write one pointing anywhere, another user's files included. A FIFO, a
    socket or a device is no object either. A listing leaves them out with a warning.

    Each name of a path is opened relative to the folder above it, with O_NOFOLLOW. A
    tree is walked with ``os.fwalk``. It opens each folder relative to its parent, and
    walks it only if ``lstat`` found that folder there. So no symbolic link is followed,
    even one that a running plugin puts in place of a folder during a walk.
    CUBE checks the names with ``lstat`` instead, since it reads no output that may
    still be written. pfcon cannot tell such an output.
    """

    def __init__(self, base: str) -> None:
        self.base = base

    @override
    def create_container(self) -> None:
        os.makedirs(self.base, exist_ok=True)

    @override
    def ls(self, path: str, limit: Optional[int] = None) -> List[str]:
        with contextlib.closing(self.tree(path)) as objects:
            return [obj.path for obj in islice(objects, limit)]

    @override
    def tree(self, path: str) -> Generator[StorageObject, None, None]:
        """Yield the file at ``path`` or the files under the folder, with their sizes.

        They come in name order, a folder's files before its subfolders. A path with an
        empty, '.' or '..' name raises ValueError. A symbolic link at the path or above
        it gives nothing, with a warning.
        """
        relative = path.strip("/")
        if not relative:
            return

        folder, _, name = self._checked(relative).rpartition("/")
        try:
            parent = self._open_folder(folder)
        except (FileNotFoundError, NotADirectoryError):
            return
        except SymbolicLinkError as e:
            logger.warning("Leaving %s out: %s", relative, e)
            return

        try:
            yield from self._tree_at(parent, name, relative, path.endswith("/"))
        finally:
            os.close(parent)

    @override
    def path_exists(self, path: str) -> bool:
        with contextlib.closing(self.tree(path)) as objects:
            return next(objects, None) is not None

    @override
    def obj_exists(self, file_path: str) -> bool:
        """Return whether a regular file is at a path, reached through no link."""
        with contextlib.closing(self.tree(file_path)) as objects:
            first = next(objects, None)
        return first is not None and first.path == file_path.strip("/")

    @override
    def download_obj(self, file_path: str) -> bytes:
        """Return the contents of the regular file at a path."""
        with open(self._open_file(file_path), "rb") as f:
            return f.read()

    @contextlib.contextmanager
    @override
    def _downloader(self) -> Iterator[Callable[[str, str], None]]:
        yield self._copy

    def _copy(self, obj_path: str, file_path: str) -> None:
        """Copy a file of the base to a local file, a chunk at a time, with its mode."""
        with (
            open(self._open_file(obj_path), "rb") as src,
            open(file_path, "wb") as dst,
        ):
            shutil.copyfileobj(src, dst, self.CHUNK_SIZE)
            # A plugin may run a script of its input. The bits beyond rwx stay behind:
            # the copy is the copy job's file, which a plugin's setuid bit would run as.
            mode = stat.S_IMODE(os.fstat(src.fileno()).st_mode)
            os.fchmod(dst.fileno(), mode & 0o777)

    def _tree_at(
        self, parent: int, name: str, path: str, folder_only: bool
    ) -> Iterator[StorageObject]:
        """Yield what ``tree`` yields for a path whose folder is open."""
        try:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return

        if stat.S_ISDIR(info.st_mode):
            yield from self._walk(parent, name, path)
        elif stat.S_ISREG(info.st_mode):
            if not folder_only:
                yield StorageObject(path, info.st_size)
        else:
            self._leave_out(path, info.st_mode)

    def _walk(self, parent: int, name: str, path: str) -> Iterator[StorageObject]:
        """Yield the regular files under the folder ``name`` of an open folder.

        ``os.fwalk`` opens each folder relative to its parent, and walks it only if it
        is the folder that its ``lstat`` found. It puts a link to a folder with the
        folders, so those are checked here. A folder below ``name`` that cannot be read
        is left out with a warning, as a link is. ``name`` itself raises.
        """
        above = path[: len(path) - len(name)]

        for root, folders, files, fd in os.fwalk(
            name,
            dir_fd=parent,
            follow_symlinks=False,
            onerror=lambda e: logger.warning(
                "Leaving a folder named %s, under %s, out: %s",
                e.filename,
                path,
                e.strerror,
            ),
        ):
            folder = above + root
            # os.fwalk then walks the folders kept, in that order
            folders[:] = sorted(
                f for f in folders if self._is_folder(fd, f, f"{folder}/{f}")
            )

            for file in sorted(files):
                try:
                    info = os.stat(file, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:  # deleted since its folder was read
                    continue

                if stat.S_ISREG(info.st_mode):
                    yield StorageObject(f"{folder}/{file}", info.st_size)
                else:
                    self._leave_out(f"{folder}/{file}", info.st_mode)

    def _is_folder(self, fd: int, name: str, path: str) -> bool:
        """Return whether a name in an open folder is a folder, warning of a link."""
        try:
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return False

        if not stat.S_ISDIR(info.st_mode):
            self._leave_out(path, info.st_mode)
        return stat.S_ISDIR(info.st_mode)

    @staticmethod
    def _leave_out(path: str, mode: int) -> None:
        """Warn that what is at a path is no object: a symbolic link, say."""
        kind = (
            "a symbolic link" if stat.S_ISLNK(mode) else "neither a file nor a folder"
        )
        logger.warning("Leaving %s out: it is %s", path, kind)

    @staticmethod
    def _checked(path: str) -> str:
        """Return a path of the base, or raise ValueError if it is not plain."""
        if not is_plain_path(path):
            raise ValueError(f"The path '{path}' has an empty, '.' or '..' name.")
        return path

    def _open_folder(self, folder: str) -> int:
        """Return a descriptor of a folder under the base, opened through no link.

        A name of the folder that is not there raises FileNotFoundError, and one that
        is no folder NotADirectoryError. A symbolic link raises SymbolicLinkError.
        """
        fd = os.open(self.base, _PATH | os.O_DIRECTORY | os.O_CLOEXEC)
        opened = ""
        try:
            for name in folder.split("/") if folder else ():
                opened = f"{opened}/{name}" if opened else name
                child = self._open_at(fd, name, _FOLDER, opened)
                os.close(fd)
                fd = child
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _open_file(self, file_path: str) -> int:
        """Return a descriptor of the regular file at a path, opened through no link.

        A symbolic link at the path or above it raises SymbolicLinkError. Anything but
        a regular file raises ValueError: a folder, or a FIFO, which would block a read.
        """
        relative = self._checked(file_path.strip("/"))
        folder, _, name = relative.rpartition("/")
        parent = self._open_folder(folder)
        try:
            fd = self._open_at(parent, name, _FILE, relative)
        finally:
            os.close(parent)

        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            raise ValueError(f"The path '{relative}' is not a regular file.")
        return fd

    @staticmethod
    def _open_at(fd: int, name: str, flags: int, path: str) -> int:
        """Open a name in an open folder, raising SymbolicLinkError for a link."""
        try:
            return os.open(name, flags, dir_fd=fd)
        except OSError as e:
            # A link opened with O_NOFOLLOW fails with ELOOP, or ENOTDIR as a folder
            if e.errno != errno.ENOENT and FilesystemManager._is_link(fd, name):
                raise SymbolicLinkError(
                    f"The path '{path}' goes through a symbolic link."
                ) from e
            raise

    @staticmethod
    def _is_link(fd: int, name: str) -> bool:
        """Return whether a name in an open folder is a symbolic link."""
        try:
            return stat.S_ISLNK(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode)
        except OSError:
            return False
