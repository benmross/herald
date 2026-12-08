"""A source link is optional metadata, not a reason to stop calendar syncing."""

from __future__ import annotations

import copy
import os
import pathlib
import sqlite3
import sys
import types
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))

from herald import calsync, db, google, gwrite  # noqa: E402


def event(url):
    return gwrite.build_event(summary="Conference", start="2026-12-01",
                              end=None, all_day=True, sync_key="feed:conference",
                              source_url=url)


class SourceURLs(unittest.TestCase):
    def test_bare_and_protocol_relative_links_become_https(self):
        for url in ("events.example.org/conference", "//events.example.org/conference",
                    "  events.example.org/conference  "):
            with self.subTest(url=url):
                self.assertEqual(event(url)["source"]["url"],
                                 "https://events.example.org/conference")

    def test_absolute_links_preserve_paths_queries_and_fragments(self):
        for url in ("http://example.org/event.",
                    "https://example.org:8443/event?q=a%2Fb&sig=A+B#details",
                    "https://[::1]/event"):
            with self.subTest(url=url):
                self.assertEqual(event(url)["source"]["url"], url)

    def test_invalid_optional_links_do_not_remove_the_event(self):
        for url in (None, "", " ", 42, {}, "not a link", "/event", "event",
                    "mailto:events@example.org", "javascript:alert(1)",
                    "ftp://example.org/event", "https:///event", "https://",
                    "https://example.org:bad/event", "https://example.org:99999/",
                    "https://[broken/", "https://bad..example.org/event",
                    "https://example.org/a\nb", "https://example.org/a b",
                    "https://example.org/\x00", "https://example.org/\\event",
                    "https://user:password@example.org/event"):
            with self.subTest(url=url):
                body = event(url)
                self.assertNotIn("source", body)
                self.assertEqual(body["summary"], "Conference")
                self.assertEqual(body["extendedProperties"]["private"]["syncKey"],
                                 "feed:conference")

    def test_write_boundary_covers_insert_update_and_patch(self):
        for method in ("insert", "update", "patch"):
            for source, expected in (({"url": "events.example.org/event", "title": "Page"},
                                      {"url": "https://events.example.org/event", "title": "Page"}),
                                     ({"url": "mailto:events@example.org"}, "omit"),
                                     ({"title": "Missing URL"}, "omit"),
                                     ("not an object", "omit"),
                                     (None, None)):
                with self.subTest(method=method, source=source):
                    body = {**event(None), "source": source}
                    original = copy.deepcopy(body)
                    svc = mock.Mock()
                    request = getattr(svc.events.return_value, method)
                    request.return_value.execute.return_value = {"id": "created"}
                    kwargs = dict(actor="test", cal_id="cal", cal_name="Events")
                    kwargs["patch" if method == "patch" else "body"] = body
                    if method != "insert":
                        kwargs["event_id"] = "existing"
                    if method == "patch":
                        kwargs["what"] = "updated source"
                    with mock.patch.object(gwrite, "calendar_service", return_value=svc), \
                            mock.patch.object(gwrite, "_log") as audit:
                        getattr(gwrite, "calendar_" + method)(None, **kwargs)
                    sent = request.call_args.kwargs
                    self.assertEqual(sent["sendUpdates"], "none")
                    if expected == "omit":
                        self.assertNotIn("source", sent["body"])
                    else:
                        self.assertEqual(sent["body"]["source"], expected)
                    self.assertEqual(body, original)
                    audit.assert_called_once()

    def test_bad_link_does_not_block_later_sync_operations(self):
        bad, good = event(None), event("events.example.org/event")
        # Raw bodies from callers also go through the write boundary.
        bad["source"] = {"url": "mailto:events@example.org"}
        ops = [("create", "feed:bad", None, bad, ""),
               ("create", "feed:good", None, good, "")]
        svc = mock.Mock()

        def insert(**kwargs):
            source = kwargs["body"].get("source")
            if source and not source["url"].startswith("https://"):
                raise AssertionError("invalid source would abort the sync")
            return mock.Mock(execute=lambda: {"id": "created"})

        svc.events.return_value.insert.side_effect = insert
        with mock.patch.object(gwrite, "calendar_service", return_value=svc), \
                mock.patch.object(gwrite, "_log") as audit:
            counts = calsync.apply(None, ops, actor="test", cal_id="cal", cal_name="Events")
        self.assertEqual(counts["created"], 2)
        self.assertEqual(audit.call_count, 2)

    def test_unrelated_api_errors_still_fail_the_sync(self):
        svc = mock.Mock()
        svc.events.return_value.insert.return_value.execute.side_effect = RuntimeError("offline")
        with mock.patch.object(gwrite, "calendar_service", return_value=svc), \
                mock.patch.object(gwrite, "_log") as audit:
            with self.assertRaisesRegex(RuntimeError, "offline"):
                gwrite.calendar_insert(None, actor="test", cal_id="cal", cal_name="Events",
                                       body=event("events.example.org/event"))
        audit.assert_not_called()


class GmailDrafts(unittest.TestCase):
    def test_create_and_replace_use_only_the_requested_operation(self):
        for draft_id, method in ((None, "create"), ("existing", "update")):
            with self.subTest(method=method):
                svc = mock.Mock()
                drafts = svc.users.return_value.drafts.return_value
                getattr(drafts, method).return_value.execute.return_value = {"id": "saved"}
                with mock.patch.object(gwrite, "gmail_service", return_value=svc), \
                        mock.patch.object(gwrite, "_log") as audit:
                    result = gwrite.gmail_draft(None, actor="test", to="mentor@example.org",
                                               subject="Summer", body="Updated text",
                                               thread_id="thread", draft_id=draft_id)
                self.assertEqual(result["id"], "saved")
                sent = getattr(drafts, method).call_args.kwargs
                self.assertEqual(sent["body"]["message"]["threadId"], "thread")
                if draft_id:
                    self.assertEqual(sent["id"], draft_id)
                getattr(drafts, "create" if draft_id else "update").assert_not_called()
                drafts.send.assert_not_called()
                audit.assert_called_once()
                self.assertEqual(audit.call_args.args[-1], "gmail-draft:saved")

    def test_failed_update_does_not_create_a_duplicate_or_log_success(self):
        svc = mock.Mock()
        drafts = svc.users.return_value.drafts.return_value
        drafts.update.return_value.execute.side_effect = RuntimeError("missing draft")
        with mock.patch.object(gwrite, "gmail_service", return_value=svc), \
                mock.patch.object(gwrite, "_log") as audit:
            with self.assertRaisesRegex(RuntimeError, "missing draft"):
                gwrite.gmail_draft(None, actor="test", to="mentor@example.org",
                                   subject="Summer", body="Updated", draft_id="existing")
        drafts.create.assert_not_called()
        audit.assert_not_called()


class SecondAccount(unittest.TestCase):
    """Drive and Docs writes reach the account asked for, and the log says which.

    get_service itself is replaced by a stand-in module, so these check the
    real path from gwrite through google.service to the credentials helper.
    """

    def setUp(self):
        self.con = sqlite3.connect(":memory:")
        self.addCleanup(self.con.close)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(db.SCHEMA)
        db._migrate(self.con)
        self.svc = mock.MagicMock()
        self.svc.documents.return_value.create.return_value.execute.return_value = {
            "documentId": "doc1"}
        self.svc.files.return_value.create.return_value.execute.return_value = {
            "id": "file1", "name": "notes"}
        self.svc.files.return_value.update.return_value.execute.return_value = {
            "id": "file1", "name": "notes"}
        self.svc.files.return_value.list.return_value.execute.return_value = {"files": []}
        self.private_file({"name": "notes", "ownedByMe": True, "shared": False})
        self.get_service = mock.Mock(return_value=self.svc)
        helper = types.ModuleType("google_api")
        helper.get_service = self.get_service
        for patch in (mock.patch.dict(sys.modules, {"google_api": helper}),
                      mock.patch.object(google, "_ensure_path"),
                      mock.patch.dict(os.environ)):
            patch.start()
            self.addCleanup(patch.stop)
        os.environ.pop("GOOGLE_AGENT_ACCOUNT", None)

    def private_file(self, meta):
        self.svc.files.return_value.get.return_value.execute.return_value = meta

    def accounts(self):
        return [r["account"] for r in self.con.execute(
            "SELECT account FROM actions ORDER BY id")]

    def test_default_is_the_main_account(self):
        gwrite.doc_create(self.con, actor="test", title="Notes")
        gwrite.doc_batch_update(self.con, actor="test", doc_id="doc1",
                                requests=[], summary="edited")
        gwrite.drive_update(self.con, actor="test", file_id="file1", name="notes")
        for call in self.get_service.call_args_list:
            self.assertEqual(call.kwargs, {})
        self.assertEqual(self.get_service.call_args_list[0].args, ("docs", "v1"))
        # The main account keeps its old behaviour: no ownership lookup.
        self.svc.files.return_value.get.assert_not_called()
        self.assertEqual(self.accounts(), [None, None, None])

    def test_school_reaches_get_service_and_the_log(self):
        doc = gwrite.doc_create(self.con, actor="test", title="Findings",
                                account="school")
        gwrite.doc_batch_update(self.con, actor="test", doc_id=doc["documentId"],
                                requests=[{"insertText": {"location": {"index": 1},
                                                          "text": "Hi"}}],
                                summary="first draft", account="school")
        gwrite.drive_create(self.con, actor="test", name="notes.txt", content="x",
                            account="school")
        self.assertTrue(self.get_service.call_args_list)
        for call in self.get_service.call_args_list:
            self.assertEqual(call.kwargs, {"account": "school"})
        self.assertIn(mock.call("docs", "v1", account="school"),
                      self.get_service.call_args_list)
        self.assertEqual(self.accounts(), ["school"] * 3)

    def test_script_wide_account_is_what_gets_logged(self):
        with mock.patch.dict("os.environ", {"GOOGLE_AGENT_ACCOUNT": "school"}):
            gwrite.doc_create(self.con, actor="test", title="Findings")
        self.get_service.assert_called_with("docs", "v1", account="school")
        self.assertEqual(self.accounts(), ["school"])

    def test_school_refuses_files_it_does_not_own_or_has_shared(self):
        for meta in ({"name": "Team doc", "ownedByMe": False, "shared": True},
                     {"name": "Mine, shared", "ownedByMe": True, "shared": True}):
            with self.subTest(meta=meta):
                self.private_file(meta)
                with self.assertRaises(PermissionError):
                    gwrite.doc_batch_update(self.con, actor="test", doc_id="doc9",
                                            requests=[], summary="x",
                                            account="school")
                with self.assertRaises(PermissionError):
                    gwrite.drive_update(self.con, actor="test", file_id="doc9",
                                        content="x", account="school")
        self.svc.documents.return_value.batchUpdate.assert_not_called()
        self.svc.files.return_value.update.assert_not_called()
        self.assertEqual(self.accounts(), [])

    def test_school_folder_must_be_its_own(self):
        gwrite.drive_create(self.con, actor="test", name="notes.txt", content="x",
                            folder="Notes", account="school")
        q = self.svc.files.return_value.list.call_args_list[0].kwargs["q"]
        self.assertIn("'me' in owners", q)
        self.svc.files.return_value.list.return_value.execute.return_value = {
            "files": [{"id": "team", "shared": True}]}
        with self.assertRaises(PermissionError):
            gwrite.drive_create(self.con, actor="test", name="notes.txt",
                                content="x", folder="Notes", account="school")


class Reminders(unittest.TestCase):
    def body(self, minutes):
        return gwrite.build_event(summary="Quiz", start="2026-12-01T10:00:00",
                                  end="2026-12-01T11:00:00", all_day=False,
                                  sync_key="k", reminder_minutes=minutes)

    def test_zero_minutes_is_a_reminder_at_the_start(self):
        self.assertEqual(self.body(0)["reminders"]["overrides"],
                         [{"method": "popup", "minutes": 0}])

    def test_none_means_no_reminder(self):
        self.assertEqual(self.body(None)["reminders"]["overrides"], [])


if __name__ == "__main__":
    unittest.main()
