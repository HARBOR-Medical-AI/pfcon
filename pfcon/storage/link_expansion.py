"""The expansion of the ChRIS link files that a job's incoming folder holds.

zipfile storage runs it on an extracted zip. fslink, Swift and S3 run it after a walk
that met a link. The op-job images run this module, so it imports only the standard
library and the modules of pfcon/storage.
"""

import heapq
import os
import stat
from typing import Callable, Iterator, List, Optional, Set, Tuple

from . import plain_fs
from .plain_fs import FilesystemManager, remove_tree
from .storagemanager import in_a_tree, in_tree, plain_path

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
        # One iterator of folders for each level, down to the folder being expanded. So
        # a folder's subfolders are read as they are reached, never all at once.
        levels: List[Iterator[Pending]] = [iter([("", ())])]
        while levels:
            pending = next(levels[-1], None)
            if pending is None:
                levels.pop()
            else:
                levels.append(self._expand_folder(*pending))

        self._delete_staged_sources()
        return self.links

    def _expand_folder(self, folder: str, chain: Tuple[str, ...]) -> Iterator[Pending]:
        """Expand the link files of a folder, then yield the folders to expand next.

        The copies that its link files made come first, then its subfolders.
        """
        copies: List[Pending] = []
        # the copy of a source holds its link files, which are expanded there
        if not in_a_tree(folder, self.copied):
            for link_file in self._entries(folder, self._is_link_file):
                copy = self._expand(folder, link_file, chain)
                if copy is not None:
                    copies.append(copy)
        yield from copies

        made = {path for path, _ in copies}
        for subfolder in self._entries(folder, self._is_subfolder):
            if subfolder not in made:
                yield subfolder, chain

    def _entries(
        self, folder: str, wanted: Callable[[os.DirEntry[str]], bool]
    ) -> Iterator[str]:
        """Yield the paths of a folder's wanted entries, in name order."""
        # What the expansion gives depends on the order. So each page holds the names
        # that come next in the whole folder, which is read again for each page.
        page = [""]
        while page:
            last = page[-1]
            try:
                with os.scandir(os.path.join(self.incoming, folder)) as entries:
                    names = (e.name for e in entries if e.name > last and wanted(e))
                    page = heapq.nsmallest(plain_fs.PAGE_SIZE, names)
            except (FileNotFoundError, NotADirectoryError):
                return
            for name in page:
                yield f"{folder}/{name}" if folder else name
            if len(page) < plain_fs.PAGE_SIZE:
                return

    @staticmethod
    def _is_link_file(entry: os.DirEntry[str]) -> bool:
        return entry.name.endswith(".chrislink") and entry.is_file(
            follow_symlinks=False
        )

    @staticmethod
    def _is_subfolder(entry: os.DirEntry[str]) -> bool:
        return entry.is_dir(follow_symlinks=False)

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
            self._link_or_copy(obj.path, copy)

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

    def _link_or_copy(self, path: str, copy: str) -> None:
        """Hard-link a staged file, or copy its data if the link fails."""
        # both are in the incoming folder, so a link costs no copy of the data
        try:
            os.link(os.path.join(self.incoming, path), copy)
        except OSError:
            self.files.copy(path, copy)

    @staticmethod
    def _delete(path: str) -> None:
        """Delete a folder tree, or a file."""
        try:
            remove_tree(path)
        except NotADirectoryError:
            os.remove(path)
