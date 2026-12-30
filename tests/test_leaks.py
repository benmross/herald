"""The scan lets the project's own website through, and nothing near it."""
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "lib"))
from herald import leaks

SITE = leaks.WEBSITE.pattern.split("(?!")[0].replace("\\", "").removeprefix("https://")
DOMAIN = SITE.split(".", 1)[1]


class Website(unittest.TestCase):
    def scan(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            (pathlib.Path(tmp) / "a.md").write_text(text)
            with mock.patch.object(leaks, "needles", return_value={DOMAIN: "a value from secrets.json"}):
                return leaks.scan(pathlib.Path(tmp), ["a.md"], urls=set())

    def test_the_website_is_the_projects(self):
        for text in (f"https://{SITE}", f"[Mac](https://{SITE}/#apps)", f'"https://{SITE}/privacy"'):
            self.assertEqual(self.scan(text), [], text)

    def test_the_rest_of_the_domain_is_still_personal(self):
        for text in (DOMAIN, f"https://{DOMAIN}", f"me@{DOMAIN}", f"https://home.{DOMAIN}/x", f"https://a@{DOMAIN}",
                     f"https://{SITE} and mail.{DOMAIN}"):
            self.assertTrue(self.scan(text), text)


if __name__ == "__main__":
    unittest.main()
