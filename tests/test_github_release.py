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


class Grouping(unittest.TestCase):
    def test_features_come_before_fixes_and_overrides_win(self):
        commits = ["aaa111 Stop the bridge crashing on empty text",
                   "bbb222 Let extensions add buttons",
                   "ccc333 Keep one copy per machine"]
        with mock.patch.object(upstream, "_git",
                               return_value=subprocess.CompletedProcess([], 0, "", "")):
            body = upstream.changelog_body(upstream.grouped(commits, features=["ccc"]))
        self.assertLess(body.index("### Features"), body.index("### Bug fixes"))
        features, fixes = body.split("### Bug fixes")
        self.assertIn("Let extensions add buttons", features)
        self.assertIn("Keep one copy per machine", features)
        self.assertIn("Stop the bridge crashing", fixes)

    def test_a_fixes_line_in_the_body_marks_a_fix(self):
        msg = subprocess.CompletedProcess([], 0, "Details.\n\nFixes #12.\n", "")
        with mock.patch.object(upstream, "_git", return_value=msg):
            self.assertEqual(upstream.classify("abc", "Let sends find the right chat"), "fix")

    def test_the_section_reader_keeps_both_groups(self):
        text = "# Changelog\n\nx\n\n## v1.0.0: 1 Jan\n\n### Features\n\n- A\n\n### Bug fixes\n\n- B\n\n## v0.9.0: x\n\n- C\n"
        with mock.patch.object(upstream, "CHANGELOG") as path:
            path.exists.return_value = True
            path.read_text.return_value = text
            section = upstream.changelog_section("v1.0.0")
        self.assertIn("- A", section)
        self.assertIn("- B", section)
        self.assertNotIn("- C", section)


if __name__ == "__main__":
    unittest.main()
