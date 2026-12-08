"""A cut release also becomes a GitHub Release carrying its changelog section."""
import pathlib
import subprocess
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from herald import upstream  # noqa: E402


class GitHubRelease(unittest.TestCase):
    def test_notes_are_the_changelog_section(self):
        done = subprocess.CompletedProcess([], 0, "https://github.com/o/r/releases/tag/v1.2.3\n", "")
        with mock.patch.object(upstream, "changelog_section", return_value="- Fix it"), \
                mock.patch.object(upstream.subprocess, "run", return_value=done) as run:
            ok, url = upstream.publish_github_release("v1.2.3", latest=False)
        self.assertTrue(ok)
        self.assertTrue(url.endswith("v1.2.3"))
        argv, kwargs = run.call_args.args[0], run.call_args.kwargs
        self.assertEqual(argv[:4], ["gh", "release", "create", "v1.2.3"])
        self.assertIn("--verify-tag", argv)
        self.assertIn("--latest=false", argv)
        self.assertEqual(kwargs["input"], "- Fix it")

    def test_missing_lists_release_tags_oldest_first(self):
        listed = subprocess.CompletedProcess([], 0, "v0.2.0\n", "")
        tags = subprocess.CompletedProcess([], 0, "v0.10.0\nv0.2.0\nv0.9.1\nnot-a-release\n", "")
        with mock.patch.object(upstream.subprocess, "run", return_value=listed), \
                mock.patch.object(upstream, "_git", return_value=tags):
            self.assertEqual(upstream.tags_without_github_release(), ["v0.9.1", "v0.10.0"])

    def test_a_failure_is_reported_not_raised(self):
        failed = subprocess.CompletedProcess([], 1, "", "HTTP 403")
        with mock.patch.object(upstream.subprocess, "run", return_value=failed):
            self.assertEqual(upstream.publish_github_release("v1.0.0"), (False, "HTTP 403"))


if __name__ == "__main__":
    unittest.main()
