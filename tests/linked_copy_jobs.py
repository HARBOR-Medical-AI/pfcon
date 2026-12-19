"""Copy jobs that follow ChRIS links, run by each in-network suite.

The integration suites of fslink, Swift and S3 mix LinkedFolderCopyJobs into a test
case of their own. Swift and S3 mix in ObjectCopyJobs, which extends it. CopyJobs holds
what any test of a copy job needs. The jobs run in the op-job images, through the
stack's compute.
"""

import os
import shutil
import time

from flask_like import url_for

ROOT = "home/linkedcopy"
UPLOADS = f"{ROOT}/uploads"
INPUT = f"{ROOT}/feed/input"
OUTPUT = f"{ROOT}/feed/output"
ENDED = ("finishedSuccessfully", "finishedWithError")


def expanded(path):
    """Return the name of the folder that a link to a path expands to."""
    return path.replace("/", "_")


class CopyJobs:
    """What a test of a copy job needs: to post it, wait for it and see its files.

    The test case that mixes it in derives from a suite's base test case. That supplies:

    - app, client and headers, to call pfcon;
    - storebase_mount, where the job's input is staged;
    - _remove_container and assertJobSucceeded.

    The test case adds put_file and remove_tree for its storage.
    """

    def put_file(self, path, content):
        """Store a file of the given text at a storage path."""
        raise NotImplementedError

    def remove_tree(self, path):
        """Delete a storage path and every file under it."""
        raise NotImplementedError

    def link(self, path, target):
        """Store a ChRIS link file at a path, which links a target path."""
        self.put_file(f"{path}.chrislink", target)

    def new_job(self, name):
        """Return a copy job's id, with its clean-up, and clear what is there of it."""
        job_id = f"{self.app.config['STORAGE_ENV']}-{name}"
        key_dir = os.path.join(self.storebase_mount, f"key-{job_id}")
        for step in (
            lambda: self._remove_container(f"{job_id}-copy"),
            lambda: shutil.rmtree(key_dir, ignore_errors=True),
            lambda: self.remove_tree(ROOT),
        ):
            step()  # a run that was killed can have left them
            # each step apart, so that one that fails leaves the others to run
            self.addCleanup(step)
        return job_id

    def copy(self, job_id, *input_paths):
        """Run a copy job of input paths to its end, and return its staged files."""
        self.assertJobSucceeded(self.run_copy(job_id, *input_paths))
        return self.staged(job_id)

    def run_copy(self, job_id, *input_paths):
        """Run a copy job of input paths to its end, and return its last status."""
        self.assertEqual(self.post_copy(job_id, *input_paths).status_code, 201)
        return self.wait_for_copy(job_id)

    def post_copy(self, job_id, *input_paths):
        """Post a copy job of input paths, and return pfcon's answer."""
        with self.app.test_request_context():
            url = url_for("api.copyjoblist")
        data = {"jid": job_id, "input_dirs": list(input_paths), "output_dir": OUTPUT}
        return self.client.post(url, data=data, headers=self.headers)

    def request_copy(self, method, job_id):
        """Send a GET or a DELETE of a copy job, and return pfcon's answer."""
        with self.app.test_request_context():
            url = url_for("api.copyjob", job_id=job_id)
        return self.client.open(url, method=method, headers=self.headers)

    def wait_for_copy(self, job_id):
        """Wait until a copy job has ended, and return its last status."""
        for _ in range(90):
            time.sleep(1)
            response = self.request_copy("GET", job_id)
            self.assertEqual(response.status_code, 200, response.data)
            if response.json["compute"]["status"] in ENDED:
                break
        return response

    def assertCopyFailedWith(self, response, error):
        """Assert that a copy job failed, with an error in its logs."""
        compute = response.json["compute"]
        self.assertEqual(compute["status"], "finishedWithError", compute.get("logs"))
        # the worker logs the traceback, so a crash for another reason fails here
        self.assertIn(error, compute["logs"])

    def staged(self, job_id):
        """Return the paths of the files that a copy job staged, sorted."""
        incoming = os.path.join(self.storebase_mount, f"key-{job_id}", "incoming")
        return sorted(
            os.path.relpath(os.path.join(root, name), incoming)
            for root, _, files in os.walk(incoming)
            for name in files
        )


class LinkedFolderCopyJobs(CopyJobs):
    """Tests of copy jobs that follow ChRIS links, or refuse them."""

    def test_copy_stages_a_linked_folder_whose_path_extends_one_linked_before(self):
        job_id = self.new_job("links-alike")
        # Before the fix a listing of x on Swift or S3 held x2's objects too, so this
        # case failed on fslink only.
        self.put_file(f"{UPLOADS}/x/a.txt", "a")
        self.put_file(f"{UPLOADS}/x2/b.txt", "b")
        # A folder's files come before its subfolders in fslink's walk, and x before y
        # in a listing by name. Either way, x is followed before x2.
        self.link(f"{INPUT}/x", f"{UPLOADS}/x")
        self.link(f"{INPUT}/y/x2", f"{UPLOADS}/x2")

        staged = self.copy(job_id, INPUT)

        self.assertEqual(
            staged,
            [f"{expanded(UPLOADS)}_x/a.txt", f"y/{expanded(UPLOADS)}_x2/b.txt"],
        )

    def test_copy_stages_a_linked_folder_whose_path_extends_the_input_at_its_link(self):
        job_id = self.new_job("link-extends-input")
        self.put_file(f"{INPUT}_old/z.txt", "z")
        self.link(f"{INPUT}/old", f"{INPUT}_old")

        staged = self.copy(job_id, INPUT)

        self.assertEqual(staged, [f"{expanded(INPUT)}_old/z.txt"])

    def test_copy_stages_inputs_whose_paths_start_alike_at_their_own_paths(self):
        job_id = self.new_job("inputs-alike")
        self.put_file(f"{UPLOADS}/x/a.txt", "a")
        self.put_file(f"{UPLOADS}/x2/b.txt", "b")

        staged = self.copy(job_id, f"{UPLOADS}/x", f"{UPLOADS}/x2")

        self.assertEqual(staged, ["a.txt", "b.txt"])

    def test_copy_fails_on_a_cycle_of_links(self):
        job_id = self.new_job("link-cycle")
        # a and b link each other: each copy held a link back, without end
        self.put_file(f"{UPLOADS}/a/a.txt", "a")
        self.put_file(f"{UPLOADS}/b/b.txt", "b")
        self.link(f"{UPLOADS}/a/b", f"{UPLOADS}/b")
        self.link(f"{UPLOADS}/b/a", f"{UPLOADS}/a")
        self.link(f"{INPUT}/a", f"{UPLOADS}/a")

        response = self.run_copy(job_id, INPUT)

        self.assertCopyFailedWith(response, "A cycle of links")

    def test_copy_fails_on_a_link_whose_path_has_a_dot_dot_name(self):
        job_id = self.new_job("link-dotdot")
        # on fslink, the folder of another user, and a literal name on Swift and S3
        self.put_file(f"{ROOT}/v/secret.txt", "v's")
        self.put_file(f"{INPUT}/own.txt", "own")
        self.link(f"{INPUT}/v", f"{ROOT}/feed/../v")

        response = self.run_copy(job_id, INPUT)

        self.assertCopyFailedWith(response, "Invalid input path")
        # the files met before the link may be there, in a job that no plugin follows
        self.assertLessEqual(set(self.staged(job_id)), {"own.txt"})

    def test_one_post_replaces_a_copy_that_failed(self):
        job_id = self.new_job("failed")
        self.link(f"{INPUT}/bad", f"{ROOT}/feed/../v")
        response = self.run_copy(job_id, INPUT)
        self.assertCopyFailedWith(response, "Invalid input path")

        self.remove_tree(INPUT)
        self.put_file(f"{INPUT}/good.txt", "good")
        self.assertEqual(self.copy(job_id, INPUT), ["good.txt"])


class ObjectCopyJobs(LinkedFolderCopyJobs):
    """Copy jobs whose storage lists objects by a prefix of their names: Swift and S3.

    Such a listing holds what a folder does not: siblings whose names start alike, and
    folder markers (empty objects whose names end with a slash).
    """

    def test_copy_stages_the_inputs_files_only_not_its_markers_or_a_sibling(self):
        job_id = self.new_job("markers-sibling")
        for marker in (f"{INPUT}/", f"{INPUT}/sub/"):
            self.put_file(marker, "")
        self.put_file(f"{INPUT}/a.txt", "a")
        self.put_file(f"{INPUT}/sub/b.txt", "b")
        self.put_file(f"{INPUT}2/c.txt", "c")
        self.put_file(f"{INPUT}-x.txt", "x")

        staged = self.copy(job_id, INPUT)

        self.assertEqual(staged, ["a.txt", "sub/b.txt"])
