"""Path helpers of CUBE's core/storage/storagemanager.py that pfcon's storage uses.

Their names, signatures and docstrings are CUBE's, so that a fix ports as a diff. The
module imports only the standard library, since the op-job images run it.
"""


def in_tree(path: str, folder: str) -> bool:
    """Return whether a path is a given folder or a path under it."""
    # a/data/x is in the tree of a/data, but a/data_2/x is not
    folder = folder.rstrip("/")
    return path.rstrip("/") == folder or path.startswith(folder + "/")
