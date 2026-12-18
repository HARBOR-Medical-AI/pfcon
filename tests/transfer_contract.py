"""The contract of pfcon's transfers between storage and local files.

It is mixed into the tests of each manager that transfers files, beside CUBE's path
contract (path_contract.py). They give it ``self.manager``, and delete what it leaves
under ``test/``.
"""

import os
import tempfile
from unittest import mock

from pfcon.storage.new_file import NewFile


class TransferContractTests:
    """A file comes down as its object holds it, and goes up as it is."""

    def local_folder(self):
        """Return a new local folder, removed after the test."""
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        return folder.name

    def test_files_go_up_and_come_down_whole(self):
        self.manager.CHUNK_SIZE = 4  # each download but the empty one takes several
        contents = {
            "test/xfer/a.txt": b"several chunks of bytes",
            "test/xfer/sub/empty": b"",
            "test/xfer/sub/a b,ü#?%20.txt": b"an odd name",
        }
        sent = os.path.join(self.local_folder(), "sent")
        os.mkdir(sent)
        uploads = []
        for i, (obj_path, data) in enumerate(contents.items()):
            file_path = os.path.join(sent, str(i))
            with open(file_path, "wb") as f:
                f.write(data)
            uploads.append((obj_path, file_path))

        self.manager.upload_objs(uploads)
        received = self.local_folder()
        downloads = [(obj, os.path.join(received, obj)) for obj in contents]
        self.manager.download_objs(downloads)  # each file's folders are made

        self.assertEqual(
            sorted(self.manager.tree("test/xfer")),
            sorted((obj_path, len(data)) for obj_path, data in contents.items()),
        )
        for obj_path, file_path in downloads:
            with self.subTest(obj_path=obj_path), open(file_path, "rb") as f:
                self.assertEqual(f.read(), contents[obj_path])

    def test_a_download_writes_its_file_anew(self):
        self.manager.upload_obj("test/anew.txt", b"test/anew.txt")
        file_path = os.path.join(self.local_folder(), "anew.txt")
        with open(file_path, "wb") as f:  # as an earlier transfer may have left it
            f.write(b"longer than the object, from another try")

        self.manager.download_objs([("test/anew.txt", file_path)])

        with open(file_path, "rb") as f:
            self.assertEqual(f.read(), b"test/anew.txt")

    def test_a_download_takes_the_place_of_a_file_rather_than_write_in_it(self):
        # The file of an earlier transfer may be read-only, which no open could write.
        # As root, which may write it, the test tells by a second name of the old file.
        self.manager.upload_obj("test/anew.txt", b"test/anew.txt")
        folder = self.local_folder()
        file_path, other = os.path.join(folder, "anew.txt"), os.path.join(folder, "old")
        with open(file_path, "wb") as f:
            f.write(b"old")
        os.chmod(file_path, 0o444)
        os.link(file_path, other)

        self.manager.download_objs([("test/anew.txt", file_path)])

        with open(file_path, "rb") as f, open(other, "rb") as old:
            self.assertEqual((f.read(), old.read()), (b"test/anew.txt", b"old"))

    def test_a_download_waits_for_the_disk_rather_than_fill_the_jobs_memory(self):
        self.manager.upload_obj("test/large", b"x" * 2**20)
        file_path = os.path.join(self.local_folder(), "large")
        self.manager.CHUNK_SIZE = 2**18

        with (
            mock.patch.object(NewFile, "SYNC_SIZE", 2**19),
            mock.patch("os.fdatasync") as fdatasync,
        ):
            self.manager.download_objs([("test/large", file_path)])

        self.assertEqual(fdatasync.call_count, 2)

    def test_of_several_pairs_with_one_file_the_last_one_stays(self):
        names = [f"test/one/{i}" for i in range(20)]
        for name in names:
            self.manager.upload_obj(name, name.encode())
        file_path = os.path.join(self.local_folder(), "one.txt")

        self.manager.download_objs((name, file_path) for name in names)

        with open(file_path, "rb") as f:
            self.assertEqual(f.read(), names[-1].encode())

    def test_an_upload_may_leave_what_is_stored_as_it_is(self):
        self.manager.upload_obj("test/stored/a", b"old")
        pairs = []
        for name in "ab":
            file_path = os.path.join(self.local_folder(), name)
            with open(file_path, "wb") as f:
                f.write(b"new")
            pairs.append((f"test/stored/{name}", file_path))

        self.manager.upload_objs(pairs, skip_stored=True)

        self.assertEqual(self.manager.download_obj("test/stored/a"), b"old")
        self.assertEqual(self.manager.download_obj("test/stored/b"), b"new")

    def test_a_missing_object_raises_an_error_that_says_so_and_leaves_no_file(self):
        file_path = os.path.join(self.local_folder(), "none.txt")
        with open(file_path, "wb") as f:  # as an earlier transfer may have left it
            f.write(b"from another try")

        for name, download in (
            ("download_obj", lambda: self.manager.download_obj("test/none.txt")),
            (
                "download_objs",
                lambda: self.manager.download_objs([("test/none.txt", file_path)]),
            ),
        ):
            with self.subTest(name), self.assertRaises(Exception) as missing:
                download()
            self.assertTrue(self.manager.is_missing(missing.exception))
        self.assertFalse(os.path.exists(file_path))
