import unittest

from pfcon.resources import localize_path_args


class CmdTestCase(unittest.TestCase):
    def test_localize_path_args(self):
        self.assertListEqual([], localize_path_args([], [], "/share/incoming"))
        self.assertListEqual(
            ["--boolFlag"], localize_path_args(["--boolFlag"], [], "/share/incoming")
        )
        self.assertListEqual(
            ["--something", "3"],
            localize_path_args(["--something", "3"], [], "/share/incoming"),
        )
        self.assertListEqual(
            ["--something", "/share/incoming"],
            localize_path_args(
                ["--something", "user/uploads/wow.txt"],
                ["--something"],
                "/share/incoming",
            ),
        )
        self.assertListEqual(
            ["--boolFlag", "--something", "/share/incoming", "--foo", "bar"],
            localize_path_args(
                ["--boolFlag", "--something", "user/uploads/wow.txt", "--foo", "bar"],
                ["--something"],
                "/share/incoming",
            ),
        )
        self.assertListEqual(
            ["-foo", "/share/incoming", "-bar", "/share/incoming", "-bam", "5"],
            localize_path_args(
                ["-foo", "3", "-bar", "4", "-bam", "5"],
                ["-foo", "-bar"],
                "/share/incoming",
            ),
        )

    def test_a_path_flag_in_the_last_place_gets_the_input_directory(self):
        self.assertListEqual(
            ["-v", "--dir", "/share/incoming"],
            localize_path_args(["-v", "--dir"], ["--dir"], "/share/incoming"),
        )

    def test_a_path_flag_after_another_one_is_its_value(self):
        self.assertListEqual(
            ["--dir", "/share/incoming", "x"],
            localize_path_args(
                ["--dir", "--in", "x"], ["--dir", "--in"], "/share/incoming"
            ),
        )

    def test_a_hundred_thousand_arguments(self):
        """Python allows only 1,000 calls inside one another."""
        localized = localize_path_args(
            ["--dir", "home/foo", "--level", "1"] * 25_000, ["--dir"], "/share/incoming"
        )
        expected = ["--dir", "/share/incoming", "--level", "1"] * 25_000
        # assertEqual would take minutes to show how such lists differ
        self.assertTrue(localized == expected)


if __name__ == "__main__":
    unittest.main()
