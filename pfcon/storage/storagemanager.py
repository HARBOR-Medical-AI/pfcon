"""Path helpers of CUBE's core/storage/storagemanager.py that pfcon's storage uses.

Their names, signatures and docstrings are CUBE's, so that a fix ports as a diff. The
module imports only the standard library, since the op-job images run it.
"""

from typing import Optional


def in_tree(path: str, folder: str) -> bool:
    """Return whether a path is a given folder or a path under it."""
    # a/data/x is in the tree of a/data, but a/data_2/x is not
    folder = folder.rstrip("/")
    return path.rstrip("/") == folder or path.startswith(folder + "/")


def tree_relative(path: str, folder: str) -> Optional[str]:
    """Return a path relative to a folder it is below, or None."""
    # x/y for a/data/x/y in a/data. None for the folder itself, and for a path outside
    # its tree such as a/data_old/x.
    folder, path = folder.rstrip("/"), path.rstrip("/")
    return path[len(folder) + 1 :] if path.startswith(folder + "/") else None
