"""The contract of the operations on paths that every storage manager keeps.

It is mixed into each manager's tests. They give it ``self.manager``, and delete what it
leaves under ``test/``. Its tests are CUBE's, for the operations that pfcon keeps. The
tests of pfcon's transfers are in transfer_contract.py.
"""


class PathContractTests:
    """A path names an object or a folder, and what is not there counts as deleted.

    It never names the objects of a sibling whose name only starts with it.
    """

    def upload(self, *paths):
        for path in paths:
            self.manager.upload_obj(path, path.encode())

    def delete_test_objects(self):
        """Delete what the tests put under test/: a real service keeps it."""
        for path in self.manager.ls("test/"):
            self.manager.delete_obj(path)

    def test_a_path_keeps_to_the_object_or_the_folder_it_names(self):
        manager = self.manager
        self.upload(
            "test/sib/feed_1/a.txt",
            "test/sib/feed_1/sub/b.txt",
            "test/sib/feed_10/c.txt",
            "test/sib/feed_1-x.txt",
        )

        self.assertEqual(
            sorted(manager.ls("test/sib/feed_1")),
            ["test/sib/feed_1/a.txt", "test/sib/feed_1/sub/b.txt"],
        )
        self.assertEqual(manager.ls("test/sib/feed_1-x.txt"), ["test/sib/feed_1-x.txt"])
        self.assertTrue(manager.path_exists("test/sib/feed_1"))
        self.assertTrue(manager.path_exists("test/sib/feed_1-x.txt"))
        # the start of names only
        self.assertFalse(manager.path_exists("test/sib/feed"))

    def test_the_empty_path_names_nothing_and_a_slash_names_a_folder_only(self):
        manager = self.manager
        self.upload("test/f.txt", "test/d/x")

        self.assertEqual(manager.ls(""), [])
        self.assertFalse(manager.path_exists(""))
        self.assertEqual(manager.ls("test/f.txt/"), [])
        self.assertFalse(manager.path_exists("test/f.txt/"))
        self.assertEqual(manager.ls("test/d/"), ["test/d/x"])
        self.assertTrue(manager.path_exists("test/d/"))

    def test_deleting_what_is_not_there_is_no_error(self):
        self.upload("test/kept.txt")

        self.manager.delete_obj("test/none/a.txt")

        self.assertFalse(self.manager.obj_exists("test/none/a.txt"))
        self.assertTrue(self.manager.obj_exists("test/kept.txt"))

    def test_a_tree_lists_what_ls_lists_with_the_sizes(self):
        self.upload("test/tree/a.txt", "test/tree/sub/b.txt", "test/tree-x.txt")

        self.assertEqual(
            sorted(self.manager.tree("test/tree")),
            [("test/tree/a.txt", 15), ("test/tree/sub/b.txt", 19)],
        )
        self.assertEqual(
            sorted(self.manager.tree("test/tree/")),
            [("test/tree/a.txt", 15), ("test/tree/sub/b.txt", 19)],
        )
        self.assertEqual(
            list(self.manager.tree("test/tree/a.txt")), [("test/tree/a.txt", 15)]
        )
        for path in ("test/tree/a.txt/", "test/none", ""):
            with self.subTest(path=path):
                self.assertEqual(list(self.manager.tree(path)), [])
