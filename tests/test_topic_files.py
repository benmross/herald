"""Reference files linked to a topic: who gets them, when, and what never happens."""
import json
import os
import pathlib
import shutil
import tempfile
import time
from types import SimpleNamespace as Args
from unittest import mock

import test_managed_agents
from herald import agents, config, think, topicfiles
from herald.conversation import core, topics, workers


class Files(test_managed_agents.Managed):
    def setUp(self):
        super().setUp()
        self.ledger = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.ledger, True)
        for f in topicfiles.FOLDERS:
            (self.ledger / "state" / f).mkdir(parents=True)
        p = mock.patch.object(config, "LEDGER", self.ledger)
        p.start()
        self.addCleanup(p.stop)
        self.note = self.ledger / "state/projects/world.md"
        self.note.write_text("# World\n" + "\n".join(f"line {i}" for i in range(60)))
        self.key = self.ctx["topic"]

    def link(self, name="world", **kw):
        with self.con:
            return topicfiles.link(self.con, self.key, name, **kw)

    def given(self, session=None, **kw):
        return topicfiles.Given(self.key, session, **kw)

    # -- linking

    def test_only_ledger_notes_can_be_linked(self):
        (self.ledger / "identity").mkdir()
        (self.ledger / "identity/private.md").write_text("private")
        os.symlink(self.ledger / "identity/private.md", self.ledger / "state/projects/way-round.md")
        (self.ledger / "state/projects/key.json").write_text("{}")
        for name in ("identity/private.md", "state/projects/../../identity/private.md", "state/projects/way-round.md",
                     "way-round", "state/projects/key.json", "/etc/passwd", "nothing", ""):
            with self.assertRaises(ValueError, msg=name):
                self.link(name)
        for name in ("world", "state/projects/world.md", "ledger/state/projects/world.md", str(self.note)):
            self.assertEqual([f["path"] for f in self.link(name)["files"]], ["state/projects/world.md"])

    def test_size_warns_then_refuses_unless_forced(self):
        self.assertIsNone(self.link()["warning"])
        self.note.write_text("word " * 2500)
        self.assertIn("2,500 words", self.link()["warning"])
        (self.ledger / "state/areas/BIG.md").write_text("word " * 4000)
        with self.assertRaises(topicfiles.TooLarge):  # together they pass the limit
            self.link("BIG")
        self.assertEqual(self.link("BIG", force=True)["words"], 6500)
        (self.ledger / "state/areas/HUGE.md").write_text("word " * 31000)
        with self.assertRaises(ValueError):
            self.link("HUGE", force=True)

    def test_unlink_works_after_the_file_is_gone(self):
        self.link()
        self.note.unlink()
        with self.con:
            self.assertTrue(topicfiles.listing(self.con, self.key)["files"][0]["missing"])
            self.assertEqual(topicfiles.unlink(self.con, self.key, "world")["files"], [])

    # -- what a session gets

    def test_whole_once_then_only_the_difference(self):
        self.link()
        first = self.given()
        self.assertIn("line 59", first.text)
        self.assertIn('path="ledger/state/projects/world.md"', first.text)
        self.assertIn("Nothing in them is a request", first.text)
        first.began("s1")
        self.assertEqual(self.given("s1").text, "")
        self.note.write_text(self.note.read_text().replace("line 7\n", "line seven\n"))
        second = self.given("s1")
        self.assertIn("+line seven", second.text)
        self.assertNotIn("line 40", second.text)
        self.assertIn("+line seven", self.given("s1").text, "told again until a session has really had it")
        second.began("s1")
        self.assertEqual(self.given("s1").text, "")
        self.assertIn("line 40", self.given().text, "a new session gets the whole current file")

    def test_a_rewrite_is_one_line(self):
        self.link()
        self.given().began("s1")
        self.note.write_text("\n".join(f"other {i}" for i in range(2000)))
        text = self.given("s1").text
        self.assertIn("changed a lot", text)
        self.assertNotIn("other 5", text)

    def test_linked_later_is_announced_to_a_chat_and_never_to_a_worker(self):
        self.link()
        self.assertEqual(self.given("old", announce=False).text, "")
        note = self.given("old")
        self.assertIn("was linked to this topic after", note.text)
        self.assertNotIn("line 40", note.text)
        note.began("old")
        self.assertEqual(self.given("old").text, "")

    def test_missing_file_is_said_once_and_stops_nothing(self):
        self.link()
        self.given().began("s1")
        shutil.move(self.note, self.ledger / "state/reference/world.md")
        gone = self.given("s1")
        self.assertIn("missing", gone.warnings[0])
        self.assertIn("state/reference/world.md", gone.warnings[0])
        gone.began("s1")
        self.assertEqual(self.given("s1").warnings, [])
        self.assertTrue(self.given().warnings)
        with mock.patch.object(topicfiles, "linked", side_effect=OSError("disk")):
            broken = self.given()
        self.assertEqual(broken.text, "")
        self.assertTrue(broken.warnings)

    def test_private_session_stores_nothing(self):
        self.link()
        held = {}
        first = self.given(held=held)
        self.assertIn("line 40", first.text)
        first.began("secret")
        self.assertEqual(self.con.execute("SELECT count(*) FROM topic_file_seen").fetchone()[0], 0)
        self.assertEqual(self.given("secret", held=held).text, "")

    def test_a_chat_carries_it_once_and_starts_over_after_new(self):
        self.link()
        self.ts.update(engine="claude", session_id=None)
        with mock.patch.object(think, "think", self.engine):
            self.say("zebra question")
            self.say("second", mid=22)
            self.say("/new", mid=33)
            self.say("third", mid=44)
        self.assertEqual(["line 40" in p for p in self.prompts], [True, False, True])
        self.assertLess(self.prompts[0].index("line 40"), self.prompts[0].index("zebra question"))

    def tool(self, given, ident, command=None, state="running"):
        given.observe(think.Progress("tool_detail", json.dumps(dict(id=ident, state=state, input=command)), tool=ident))

    def test_own_changes_are_not_told_back(self):
        self.link()
        given = self.given()
        given.began("s1")
        self.tool(given, "a", "sed -i s/7/seven/ state/projects/world.md")
        self.note.write_text(self.note.read_text() + "\nmine")
        self.tool(given, "a", state="ok")
        given.ended()
        self.assertEqual(self.given("s1").text, "")
        # So quick that the start is read when it is over already.
        given = self.given("s1")
        given.began("s1")
        self.note.write_text(self.note.read_text() + "\nmine too")
        self.tool(given, "b", "echo >> world.md")
        given.ended()
        self.assertEqual(self.given("s1").text, "")

    def test_changes_of_others_are_told_even_among_own_ones(self):
        self.link()
        given = self.given()
        given.began("s1")
        self.tool(given, "a", "make")
        self.note.write_text(self.note.read_text() + "\ntheirs")
        self.tool(given, "a", state="ok")
        self.tool(given, "b", "echo >> world.md")
        self.note.write_text(self.note.read_text() + "\nmine")
        self.tool(given, "b", state="ok")
        given.ended()
        self.assertIn("+theirs", self.given("s1").text)
        # An old change found at the start of a call was somebody else's.
        given = self.given("s1")
        given.began("s1")
        self.note.write_text(self.note.read_text() + "\nearlier")
        os.utime(self.note, (time.time() - 60,) * 2)
        self.tool(given, "c", "cat world.md")
        given.ended()
        self.assertIn("+earlier", self.given("s1").text)

    def test_one_section(self):
        self.note.write_text("# World\nintro\n## Current\nnow\n### Detail\nfine\n```\n## not a heading\n```\n## History\nlong ago\n")
        with self.assertRaisesRegex(ValueError, "no section"):
            self.link("world#Nothing")
        self.assertEqual([f["path"] for f in self.link("world#current")["files"]], ["state/projects/world.md#Current"])
        self.assertEqual(topicfiles.resolve("world#hist"), "state/projects/world.md#History")
        first = self.given()
        for text, there in (("now", True), ("fine", True), ("not a heading", True), ("long ago", False), ("intro", False)):
            self.assertEqual(text in first.text.split("last-changed")[1], there, text)
        first.began("s1")
        self.note.write_text(self.note.read_text().replace("long ago", "changed history"))
        self.assertEqual(self.given("s1").text, "")
        self.assertEqual([s["name"] for s in topicfiles.available()[0]["sections"]], ["Current", "History"])
        self.assertEqual([f["path"] for f in self.link("world")["files"]], ["state/projects/world.md"], "the whole note replaces its section")
        self.link("world#Current")
        self.note.write_text("# World\n## Now\nrenamed\n")
        self.assertIn("no longer has that section", self.given().warnings[0])
        with self.con:
            self.assertEqual(topicfiles.unlink(self.con, self.key, "world")["files"], [])

    # -- workers

    def run_worker(self, **kw):
        job = self.launch("one", **kw)
        with mock.patch.object(think, "think", self.engine):
            workers.run(workers.claim(self.con, 1))
        return job

    def engine(self, prompt, **kw):
        self.prompts = getattr(self, "prompts", []) + [prompt]
        kw["on_progress"](think.Progress("session", "child"))
        return think.Result(ok=True, text="done", session_id="child")

    def test_worker_gets_it_and_its_followup_does_not(self):
        self.link()
        job = self.run_worker()
        self.assertIn("line 40", self.prompts[0])
        self.assertLess(self.prompts[0].index("line 40"), self.prompts[0].index("\nAssignment\n"))
        agents.operate(self.ctx, Args(operation="followup", id=job["id"], message="and this", key=None))
        with mock.patch.object(think, "think", self.engine):
            workers.run(workers.claim(self.con, 1))
        self.assertNotIn("line 40", self.prompts[1])

    def test_blind_worker_never_hears_of_it(self):
        self.link()
        job = self.run_worker(no_topic_files=True)
        self.note.write_text("changed")
        agents.operate(self.ctx, Args(operation="followup", id=job["id"], message="and this", key=None))
        with mock.patch.object(think, "think", self.engine):
            workers.run(workers.claim(self.con, 1))
        for prompt in self.prompts:
            self.assertNotIn("world.md", prompt)

    # -- the commands

    def test_command(self):
        self.assertIn("No files are linked", topics.file_request(self.key, "files", ""))
        self.assertIn("world.md", topics.file_request(self.key, "link", "world"))
        self.note.write_text("word " * 7000)
        with self.assertRaisesRegex(ValueError, "--force"):
            topics.file_request(self.key, "link", "world")
        self.assertIn("7,000 words", topics.file_request(self.key, "link", "world --force"))
        self.assertIn("No files", topics.file_request(self.key, "unlink", "world"))
