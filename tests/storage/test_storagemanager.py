"""Tests of the path helpers that pfcon's storage shares with CUBE's."""

import pytest

from pfcon.storage.storagemanager import in_tree


@pytest.mark.parametrize(
    ("path", "folder", "expected"),
    [
        # CUBE's InTreeTests (core/tests/test_storagemanager.py)
        ("a/data", "a/data", True),
        ("a/data/", "a/data", True),
        ("a/data/x", "a/data/", True),
        ("a/data_2", "a/data", False),
        ("a/data-x/y", "a/data", False),
        ("a", "a/data", False),
        # the visited checks of #180
        ("a/x", "a/x/", True),
        ("a/x2/f.chrislink", "a/x", False),
    ],
)
def test_a_path_is_in_the_tree_of_its_folders_not_of_a_sibling_that_starts_alike(
    path, folder, expected
):
    assert in_tree(path, folder) is expected
