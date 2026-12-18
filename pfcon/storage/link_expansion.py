"""The expansion of the ChRIS link files that a job's incoming folder holds.

zipfile storage runs it on an extracted zip, and fslink, Swift and S3 once their walk
has staged a job's input. The op-job images run this module, so it imports only the
standard library and the modules of pfcon/storage.
"""

import errno
import os
import shutil
import stat
from typing import List, Optional, Set, Tuple

from .plain_fs import FilesystemManager
from .storagemanager import in_tree, plain_path

#: a folder to expand, with the sources being expanded above it
Pending = Tuple[str, Tuple[str, ...]]


class LinkExpansion:
    """The expansion of the ChRIS link files in a job's incoming folder.

    The input's files are staged there. So is each file that a link led to, at its
    whole path. A link file gives way to a folder beside it, named after the source it
    links. That holds a copy of the source as it was staged, with the link files of its
    own, which are expanded in turn. A link to a file gives a copy of the file's folder.
    The top folders of the staged sources are then deleted.

    The expansion reads through no symbolic link. A link path that is not plain fails
    it, as it fails the walk. So does a cycle of links: a link inside a copy of the
    source it links, or a link to a folder that holds it. Its expansion would never end,
    and stopping it would still copy a group that all link one another in every order.
    """

    def __init__(self, incoming: str) -> None:
        self.incoming = incoming
        self.files = FilesystemManager(incoming)
        self.links = 0
        # The sources linked, which the clean-up deletes where they were staged. The
        # sources copied: their link files are expanded in the copies, not in place.
        self.linked: Set[str] = set()
        self.copied: Set[str] = set()

    def run(self) -> int:
        """Expand every link file, delete the staged sources, and count the links."""
        # A folder's link files come first, then the copies they made, then its
        # subfolders. The stack takes them in that order.
        pending: List[Pending] = [("", ())]
        while pending:
            folder, chain = pending.pop()
            pending.extend(reversed(self._expand_folder(folder, chain)))

        self._delete_staged_sources()
        return self.links

    def _expand_folder(self, folder: str, chain: Tuple[str, ...]) -> List[Pending]:
        """Expand the link files of a folder, and return the folders to expand next."""
        try:
            with os.scandir(os.path.join(self.incoming, folder)) as it:
                entries = sorted(it, key=lambda entry: entry.name)
        except (FileNotFoundError, NotADirectoryError):
            return []

        copies: List[Pending] = []
        subfolders: List[Pending] = []
        for entry in entries:
            path = f"{folder}/{entry.name}" if folder else entry.name

            if entry.is_dir(follow_symlinks=False):
                subfolders.append((path, chain))
            elif entry.name.endswith(".chrislink") and entry.is_file(
                follow_symlinks=False
            ):
                # the copy of a source holds its link files, which are expanded there
                if not any(in_tree(path, source) for source in self.copied):
                    copy = self._expand(folder, path, chain)
                    if copy is not None:
                        copies.append(copy)
        return copies + subfolders

    def _expand(
        self, folder: str, link_file: str, chain: Tuple[str, ...]
    ) -> Optional[Pending]:
        """Replace a link file with a copy of its source, and return the copy if new."""
        target = plain_path(self.files.download_obj(link_file).decode())
        source = os.path.dirname(target) if self.files.obj_exists(target) else target
        if not source:
            raise ValueError(
                f"The link {link_file} links {target}, a file at the top of storage, "
                f"which has no folder to copy"
            )

        if source in chain:
            raise ValueError(
                f"A cycle of links: {link_file} links {source}, a copy of which holds it"
            )
        # A link inside a staged source can be expanded before any link to that source,
        # when its folder sorts first. Its chain is then empty: its folder tells.
        if in_tree(folder, source):
            raise ValueError(
                f"A cycle of links: {link_file} links {source}, which holds it"
            )

        destination = os.path.join(folder, source.replace("/", "_"))
        copy = None
        # two links from one folder to one source share its copy
        if not self._is_folder(destination):
            self._copy(source, destination)
            self.copied.add(source)
            copy = (destination, (*chain, source))

        self.linked.add(source)
        os.remove(os.path.join(self.incoming, link_file))
        self.links += 1
        return copy

    def _copy(self, source: str, destination: str) -> None:
        """Copy the files staged under a source folder into a new folder."""
        for obj in self.files.tree(source):
            copy = os.path.join(self.incoming, destination, obj.path[len(source) + 1 :])
            os.makedirs(os.path.dirname(copy), exist_ok=True)
            self._link_or_copy(os.path.join(self.incoming, obj.path), copy)

    def _is_folder(self, path: str) -> bool:
        """Return whether a folder is at a path of the incoming folder."""
        try:
            return stat.S_ISDIR(os.lstat(os.path.join(self.incoming, path)).st_mode)
        except FileNotFoundError:
            return False

    def _delete_staged_sources(self) -> None:
        """Delete the top folder of each staged source, unless a link names it."""
        for top in {source.split("/", 1)[0] for source in self.linked} - self.linked:
            try:
                self._delete(os.path.join(self.incoming, top))
            except FileNotFoundError:
                pass

    @staticmethod
    def _link_or_copy(src: str, dst: str) -> None:
        """Hard-link a file, or copy its data if a link is cross-device or fails."""
        # both are in the incoming folder, so a link costs no copy of the data
        try:
            os.link(src, dst)
        except OSError:
            shutil.copy(src, dst)

    @staticmethod
    def _delete(path: str) -> None:
        """Delete a folder tree, or a file."""
        try:
            shutil.rmtree(path)
        except OSError as e:
            if e.errno in (errno.ENOTDIR, errno.EINVAL):
                os.remove(path)
            else:
                raise
