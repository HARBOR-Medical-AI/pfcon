"""Tests of the path helpers that pfcon's storage shares with CUBE's."""

import pytest

from pfcon.storage.storagemanager import in_tree, tree_relative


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


@pytest.mark.parametrize(
    ("path", "folder", "expected"),
    [
        # CUBE's InTreeTests (core/tests/test_storagemanager.py)
        ("a/data/x", "a/data", "x"),
        ("a/data/x/y", "a/data/", "x/y"),
        ("a/data", "a/data", None),
        ("a/data/", "a/data", None),
        ("a/data_old/x", "a/data", None),
        ("b/a/data/x", "a/data", None),
    ],
)
def test_a_path_under_a_folder_is_relative_to_it_and_none_other_is(
    path, folder, expected
):
    assert tree_relative(path, folder) == expected
