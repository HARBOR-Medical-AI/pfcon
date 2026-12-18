"""A storage manager of the files under a folder, which follows no symbolic link.

It comes after CUBE's plain_fs.py, for what a copy job does on a filesystem. That is to
list a path's files, read a link file and copy files out. ``remove_tree`` deletes a
job's own folders. The op-job images run this module, so it imports only the standard
library and the modules of pfcon/storage.
"""

import contextlib
import errno
import logging
import os
import shutil
import stat
from collections import deque
from itertools import islice
from typing import Callable, Deque, Generator, Iterator, List, Optional, Set, override

from .new_file import NewFile
from .storagemanager import StorageManager, StorageObject, is_plain_path


logger = logging.getLogger(__name__)

# A folder above a walked path is opened for its path alone (Linux's O_PATH), which
# needs search permission, not read permission. It is never opened through a link.
_PATH = getattr(os, "O_PATH", os.O_RDONLY)
_FOLDER = _PATH | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# A folder that a walk lists is opened to be read, through no link either.
_LISTED = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# A file is opened the same way. O_NONBLOCK keeps the open of a FIFO from waiting for
# a writer, and a regular file ignores it.
_FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


#: The most names of a folder that are read at once. So the memory of a walk or of a
#: removal does not grow with the number of files, even when one folder holds them all.
PAGE_SIZE = 10000


class SymbolicLinkError(ValueError):
    """A path goes through a symbolic link, which the manager never follows."""


def remove_tree(path: str) -> None:
    """Delete a folder of a job with all it holds, following no symbolic link.

    It deletes by full paths. ``shutil.rmtree`` deletes relative to open folders, which
    can fail on Docker bind mounts, and reads all the names of a folder at once.
    """
    if os.path.islink(path):
        raise NotADirectoryError(errno.ENOTDIR, "Is a symbolic link", path)

    folders = [path]
    while folders:
        folder = folders[-1]
        try:
            # The page is read before any deletion, which could make scandir skip names.
            with os.scandir(folder) as entries:
                page = [
                    (entry.path, entry.is_dir(follow_symlinks=False))
                    for entry in islice(entries, PAGE_SIZE)
                ]
        except PermissionError:
            page = []  # rmdir below removes it if it is empty, and raises if not

        if not page:
            os.rmdir(folder)
            folders.pop()
        for entry_path, is_folder in page:
            if is_folder:
                folders.append(entry_path)
            else:  # a symbolic link too, wherever it points
                os.unlink(entry_path)


class _OpenFolder:
    """A folder that a walk is in: its descriptor, its names and its path.

    ``subfolders`` are those of the page read last that are still to walk.
    """

    def __init__(self, fd: int, path: str) -> None:
        self.fd = fd
        self.path = path
        self.subfolders: Deque[str] = deque()
        try:
            self._entries = os.scandir(fd)
        except BaseException:
            os.close(fd)
            raise

    def page(self, size: int) -> List[str]:
        """Return the next names of the folder in order, or none at its end."""
        return sorted(entry.name for entry in islice(self._entries, size))

    def child(self, name: str) -> str:
        """Return the path of a name in the folder."""
        return f"{self.path}/{name}" if self.path else name

    def close(self) -> None:
        """Close the folder."""
        self._entries.close()
        os.close(self.fd)


class FilesystemManager(StorageManager):
    """The regular files under a base folder, reached through no symbolic link.

    An object is a regular file. A symbolic link is never one, whatever it points to. A
    plugin can write one pointing anywhere, another user's files included. A FIFO, a
    socket or a device is no object either. A listing leaves them out with a warning.

    Each name of a path is opened relative to the folder above it, with O_NOFOLLOW. Each
    folder that a walk enters is opened the same way. So no symbolic link is followed,
    even one that a running plugin puts in place of a folder during a walk.
    CUBE checks the names with ``lstat`` instead, since it reads no output that may
    still be written. pfcon cannot tell such an output.
    """

    def __init__(self, base: str) -> None:
        self.base = base
        self.left_out: Set[str] = set()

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

        They come in name order, a folder's files before its subfolders. A folder of
        more than PAGE_SIZE names is read a page at a time, and only each page is in
        order. A path with an empty, '.' or '..' name raises ValueError. A symbolic link
        at the path or above it gives nothing, with a warning.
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

    def files(self) -> Iterator[StorageObject]:
        """Yield every file under the base folder, as ``tree`` does for a path."""
        base = self._open_folder("")
        try:
            yield from self._walk(base, ".", "")
        finally:
            os.close(base)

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
        yield self.copy

    def copy(self, obj_path: str, file_path: str) -> None:
        """Copy a file of the base to a local file, a chunk at a time, with its mode."""
        with (
            open(self._open_file(obj_path), "rb") as src,
            NewFile(file_path) as dst,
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

        ``path`` is the folder's, which the paths of its files start with. A folder
        below it that may not be read is left out with a warning, as a link is. The
        folder itself raises.
        """
        # The folders from that one down to where the walk is. A list, not recursion,
        # whose depth Python limits.
        opened = [self._listed(parent, name, path)]
        try:
            while opened:
                folder = opened[-1]
                if folder.subfolders:
                    name = folder.subfolders.popleft()
                    try:
                        opened.append(self._listed(folder.fd, name, folder.child(name)))
                    except (
                        PermissionError,
                        FileNotFoundError,
                        NotADirectoryError,
                        SymbolicLinkError,
                    ) as e:
                        # It may not be read, or it changed after its name was read.
                        # Any other error, such as a disk's, fails the walk: the files
                        # would go missing unseen.
                        self.left_out.add(folder.child(name))
                        logger.warning(
                            "Leaving the folder %s out: %s", folder.child(name), e
                        )
                elif page := folder.page(PAGE_SIZE):
                    yield from self._files(folder, page)
                else:
                    opened.pop().close()
        finally:
            for folder in opened:
                folder.close()

    def _listed(self, parent: int, name: str, path: str) -> _OpenFolder:
        """Open a folder of an open folder to list it, through no link."""
        return _OpenFolder(self._open_at(parent, name, _LISTED, path), path)

    def _files(self, folder: _OpenFolder, names: List[str]) -> Iterator[StorageObject]:
        """Yield the files among some names of a folder, and note its subfolders."""
        for name in names:
            try:
                info = os.stat(name, dir_fd=folder.fd, follow_symlinks=False)
            except FileNotFoundError:  # deleted since its folder was read
                continue
            except PermissionError as e:  # the folder may be listed, but not searched
                raise PermissionError(e.errno, e.strerror, folder.child(name)) from e

            if stat.S_ISREG(info.st_mode):
                yield StorageObject(folder.child(name), info.st_size)
            elif stat.S_ISDIR(info.st_mode):
                folder.subfolders.append(name)
            else:
                self._leave_out(folder.child(name), info.st_mode)

    def _leave_out(self, path: str, mode: int) -> None:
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
