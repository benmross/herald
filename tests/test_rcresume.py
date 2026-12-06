import unittest
from unittest import mock

from herald import rcresume


def row(id_, name, active, pid=None, kind="background"):
    return {"id": id_, "name": name, "kind": kind, "pid": pid, "running": bool(pid),
            "last_active": active, "sessionId": id_}


ROWS = sorted([
    row("aaaa0001", "umdloop-site", 900),
    row("aaaa0002", "loop-sim-arm", 500),
    row("aaaa0003", "loop-sim-science", 600),
    row("aaaa0004", "loop-ue5-sim", 300),
    row("aaaa0005", "loop-ue5-sim", 100),
    row("aaaa0006", "Bubble Wrap Windows M3-M5", 50),
], key=lambda r: r["last_active"], reverse=True)


class Find(unittest.TestCase):
    def names(self, q):
        return [r["name"] for r in rcresume.find(q, ROWS)]

    def test_partial_name_finds_one(self):
        self.assertEqual(self.names("umdloop"), ["umdloop-site"])
        self.assertEqual(self.names("windows m3"), ["Bubble Wrap Windows M3-M5"])

    def test_ambiguous_name_lists_each_once_newest_first(self):
        self.assertEqual(self.names("loop sim"), ["loop-sim-science", "loop-sim-arm", "loop-ue5-sim"])

    def test_repeated_name_means_the_most_recent(self):
        found = rcresume.find("ue5", ROWS)
        self.assertEqual([r["id"] for r in found], ["aaaa0004"])

    def test_exact_name_beats_partial(self):
        rows = [row("b1", "site", 10), row("b2", "umdloop-site", 20)]
        self.assertEqual([r["id"] for r in rcresume.find("site", rows)], ["b1"])

    def test_id_prefix_and_no_match(self):
        self.assertEqual([r["id"] for r in rcresume.find("aaaa0005", ROWS)], ["aaaa0005"])
        self.assertEqual(rcresume.find("nothing", ROWS), [])

    def test_empty_query_lists_every_name(self):
        self.assertEqual(len(rcresume.find("", ROWS)), 5)


class Sessions(unittest.TestCase):
    def test_only_background_sessions_with_names(self):
        listed = [{"id": "c1", "name": "x", "kind": "background", "startedAt": 1000},
                  {"name": "herald-29", "kind": "interactive", "pid": 5},
                  {"id": "c2", "name": "y", "kind": "background", "pid": 7, "startedAt": 2000}]
        with mock.patch.object(rcresume.think, "background_sessions", return_value=listed), \
                mock.patch.object(rcresume, "_last_active", return_value=0):
            got = rcresume.sessions()
        self.assertEqual([r["name"] for r in got], ["y", "x"])
        self.assertTrue(got[0]["running"])


class Resume(unittest.TestCase):
    def test_running_session_is_not_respawned(self):
        with mock.patch.object(rcresume.think, "respawn_background") as respawn, \
                mock.patch.object(rcresume, "_bridge_id", return_value="session_1"):
            res = rcresume.resume(row("d1", "x", 1, pid=42))
        respawn.assert_not_called()
        self.assertTrue(res["already"])
        self.assertIn("claude.ai/code/session_1", rcresume.outcome_text(res))

    def test_stopped_session_is_respawned_and_linked(self):
        live = [{"id": "d2", "pid": 43}]
        with mock.patch.object(rcresume.think, "respawn_background") as respawn, \
                mock.patch.object(rcresume.think, "background_sessions", return_value=live), \
                mock.patch.object(rcresume, "_bridge_id", return_value="session_2"), \
                mock.patch.object(rcresume.time, "sleep"):
            res = rcresume.resume(row("d2", "x", 1))
        respawn.assert_called_once_with("d2")
        self.assertEqual(res["link"], "https://claude.ai/code/session_2")


if __name__ == "__main__":
    unittest.main()
