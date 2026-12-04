"""GPU wedge detection, ownership and once-only alerts, offline: no SSH.

On 3 December 2026 the Legion's NVIDIA driver wedged after an out-of-memory
event with two EGL renders open. `pickup_plan.py --frames` sat in drm_release
and ten later processes (Xvfb, packaged LoopSim, render_model.py, UnrealEditor,
vulkaninfo) hung in drm_open for two hours while no session knew. The fixture
below is `ps -eo pid,stat,etime,wchan:32,args` as it looked about 11:25 PM that
night, rebuilt from the journal's account of the processes and their states,
with a few unrelated rows that must not count.
"""

from __future__ import annotations

import datetime as dt
import importlib.util
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from herald import devices

ROOT = pathlib.Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("context_hook_for_alerts",
                                               ROOT / "tools" / "context_hook.py")
hook = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hook)

INCIDENT_PS = """\
    PID STAT     ELAPSED WCHAN                            COMMAND
   1203 Ss    1-02:14:07 do_epoll_wait                    /usr/lib/systemd/systemd --user
  48102 D       01:52:00 drm_open                         python3 render_model.py --egl --out renders/physics
  48211 D       01:48:12 drm_release                      python3 pickup_plan.py --frames 120 --egl
  49012 Dl      01:20:02 drm_open                         /usr/bin/Xvfb :99 -screen 0 1920x1080x24
  50110 Dl         58:41 drm_open                         /opt/UnrealEngine/Engine/Binaries/Linux/UnrealEditor LoopSim.uproject
  51002 D          42:10 drm_open                         ./LoopSim.sh -RenderOffscreen
  51740 D          21:33 nvidia_open                      vulkaninfo --summary
  52200 D          03:10 drm_open                         vulkaninfo --summary
  52999 D          10:00 io_schedule                      rsync -a lanes/ backup/
  53001 S          10:00 drm_open                         python3 sleeping_but_not_D.py
  53100 R          00:01 -                                ps -eo pid,stat,etime,wchan:32,args
"""

NOW = dt.datetime(2026, 12, 4, 4, 25, tzinfo=dt.timezone.utc)  # 11:25 PM EST on 3 Dec


def _iso(t: dt.datetime) -> str:
    return t.isoformat(timespec="seconds")


class Parsing(unittest.TestCase):
    def test_etime_forms(self):
        self.assertEqual(devices._etime("00:05"), 5)
        self.assertEqual(devices._etime("58:41"), 58 * 60 + 41)
        self.assertEqual(devices._etime("01:48:12"), 6492)
        self.assertEqual(devices._etime("1-02:14:07"), 86400 + 2 * 3600 + 14 * 60 + 7)

    def test_only_uninterruptible_gpu_waits_count(self):
        procs = devices.parse_ps(INCIDENT_PS)
        self.assertEqual([p["pid"] for p in procs],
                         [48102, 48211, 49012, 50110, 51002, 51740, 52200])
        self.assertEqual(procs[1]["wchan"], "drm_release")
        self.assertIn("pickup_plan.py", procs[1]["args"])

    def test_probe_line_and_unit(self):
        p = devices._gpu_line("48211|D|01:48:12|drm_release|/user.slice/user-1000.slice/"
                              "user@1000.service/app.slice/loopsim-arm-pick.service|"
                              "python3 pickup_plan.py --frames 120 | tee log")
        self.assertEqual(p["unit"], "loopsim-arm-pick.service")
        self.assertEqual(p["elapsed"], 6492)
        self.assertEqual(p["args"], "python3 pickup_plan.py --frames 120 | tee log")
        self.assertEqual(devices.unit_of("/user.slice/user-1000.slice/session-3.scope"),
                         "session-3.scope")
        self.assertEqual(devices.unit_of("/"), "")
        info = devices._parse("load=1 1 1\ngpu_d=1|D|10:00|drm_open||x\ngpu_d=2|D|11:00|drm_open||y\n")
        self.assertEqual(len(info["gpu_d"]), 2)

    def test_a_healthy_machine_is_not_a_wedge(self):
        self.assertIsNone(devices.assess("legion", [], held=[], now=NOW, minutes=5, rules=[]))
        young = devices.parse_ps("52200 D 03:10 drm_open vulkaninfo\n")
        self.assertIsNone(devices.assess("legion", young, held=[], now=NOW, minutes=5, rules=[]))

    def test_the_incident_is_a_wedge_with_the_releasing_process_as_cause(self):
        w = devices.assess("legion", devices.parse_ps(INCIDENT_PS), held=[], now=NOW,
                           minutes=5, rules=[])
        self.assertEqual(w["cause"]["pid"], 48211, "drm_release wins over an older drm_open")
        self.assertEqual([p["pid"] for p in w["victims"]], [48102, 49012, 50110, 51002, 51740])
        self.assertNotIn(52200, [p["pid"] for p in w["victims"]], "under the threshold")
        self.assertEqual(w["longest_seconds"], 6720)
        text = devices.describe(w)
        self.assertIn("GPU wedged on legion: 6 processes", text)
        self.assertIn("Likely cause: pid 48211 python3 pickup_plan.py", text)

    def test_without_drm_release_the_oldest_is_the_cause(self):
        procs = [p for p in devices.parse_ps(INCIDENT_PS) if p["wchan"] != "drm_release"]
        w = devices.assess("legion", procs, held=[], now=NOW, minutes=5, rules=[])
        self.assertEqual(w["cause"]["pid"], 48102)


class Ownership(unittest.TestCase):
    RULES = [{"pattern": r"^loopsim-(?P<lane>[a-z0-9]+)-", "name": "Loop simulator orchestrator",
              "owner": "herald_session_label=loop-orchestrator"}]

    def lease(self, machine, by, started, hours=2.0, exclusive=False, what="render"):
        return {"id": by[-3:], "machine": machine, "what": what, "exclusive": exclusive,
                "by": by, "started": _iso(started),
                "expires": _iso(started + dt.timedelta(hours=hours))}

    def proc(self, elapsed_min, unit=""):
        return {"pid": 1, "stat": "D", "elapsed": elapsed_min * 60, "wchan": "drm_open",
                "unit": unit, "args": "x"}

    def test_a_claim_covering_the_start_owns_it(self):
        held = [self.lease("legion", "herald_session_label=physics", NOW - dt.timedelta(hours=2))]
        o = devices.owner_of(self.proc(60, "loopsim-arm-x.service"), "legion", held,
                             self.RULES, NOW)
        self.assertEqual((o["kind"], o["holder"]), ("claim", "herald_session_label=physics"))

    def test_a_claim_on_another_machine_or_after_the_start_does_not(self):
        held = [self.lease("mini", "herald_session_label=ios", NOW - dt.timedelta(hours=2)),
                self.lease("legion", "herald_session_label=late", NOW - dt.timedelta(minutes=10)),
                self.lease("repo:loop/release", "herald_session_label=rel",
                           NOW - dt.timedelta(hours=2))]
        o = devices.owner_of(self.proc(60, "loopsim-arm-x.service"), "legion", held,
                             self.RULES, NOW)
        self.assertEqual((o["kind"], o["holder"], o["lane"]),
                         ("unit", "herald_session_label=loop-orchestrator", "arm"))

    def test_an_exclusive_claim_beats_a_shared_one(self):
        start = NOW - dt.timedelta(hours=2)
        held = [self.lease("legion", "herald_session_label=shared", start),
                self.lease("legion", "herald_session_label=excl", start, exclusive=True)]
        o = devices.owner_of(self.proc(60), "legion", held, [], NOW)
        self.assertEqual(o["holder"], "herald_session_label=excl")

    def test_otherwise_unknown(self):
        o = devices.owner_of(self.proc(60, "xvfb.service"), "legion", [], self.RULES, NOW)
        self.assertEqual((o["kind"], o["holder"]), ("unknown", None))


class OnceOnlyDelivery(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        (self.tmp / "ledger" / "journal").mkdir(parents=True)
        self.patches = [
            mock.patch.object(devices, "ALERTS", self.tmp / "run" / "alerts"),
            mock.patch.object(devices, "WEDGES", self.tmp / "run" / "gpu-wedges.json"),
            mock.patch.object(devices, "LEASES", self.tmp / "run" / "leases.json"),
            mock.patch.object(devices, "LOCK", self.tmp / "run" / "leases.lock"),
            mock.patch.object(devices.config, "LEDGER", self.tmp / "ledger"),
            mock.patch.dict(os.environ, {"HERALD_HOME": str(self.tmp)}),
        ]
        for p in self.patches:
            p.start()
        # The session's identity, and nothing else that could name a holder.
        for var in devices.HOLDER_VARS + ("HERALD_PRIVATE",):
            os.environ.pop(var, None)

    def tearDown(self):
        for p in self.patches:
            p.stop()

    def event(self, session_id="s-unrelated"):
        return {"tool_name": "Bash", "tool_input": {"command": "ls"}, "session_id": session_id}

    def test_the_hook_and_devices_agree_on_holders_and_files(self):
        self.assertEqual(hook.HOLDER_VARS, devices.HOLDER_VARS)
        h = "herald_session_label=physics"
        self.assertEqual(hook._alert_file(self.tmp, h).name, devices._alert_path(h).name)

    def test_an_alert_is_shown_once_to_its_own_session_only(self):
        holder = "herald_session_label=physics"
        self.assertTrue(devices.alert_session(holder, "k1", "GPU wedged on legion"))
        self.assertFalse(devices.alert_session(holder, "k1", "GPU wedged on legion"),
                         "the same incident is written once")
        os.environ["HERALD_SESSION_LABEL"] = "other"
        self.assertEqual(hook.session_alerts(self.event()), "")
        os.environ["HERALD_SESSION_LABEL"] = "physics"
        self.assertIn("GPU wedged on legion", hook.session_alerts(self.event()))
        self.assertEqual(hook.session_alerts(self.event()), "", "shown once, then read")

    def test_a_claude_session_is_found_by_its_session_id(self):
        sid = "0f3c2a9e-1111-2222-3333-444455556666"
        devices.alert_session(f"claude_code_session_id={sid[:24]}", "k", "wedge")
        self.assertIn("wedge", hook.session_alerts(self.event(sid)))

    def test_a_private_session_is_not_written_to(self):
        os.environ["HERALD_SESSION_LABEL"] = "physics"
        devices.alert_session("herald_session_label=physics", "k", "wedge")
        with mock.patch.dict(os.environ, {"HERALD_PRIVATE": "1"}):
            self.assertEqual(hook.session_alerts(self.event()), "")
        self.assertIn("wedge", hook.session_alerts(self.event()))

    def test_a_bare_pid_is_never_addressed(self):
        self.assertFalse(devices.alert_session("pid 1234", "k", "x"))

    def test_the_hook_adds_context_and_never_blocks(self):
        devices.alert_session("herald_session_label=physics", "k", "GPU wedged on legion")
        env = {**os.environ, "HERALD_SESSION_LABEL": "physics"}
        run = lambda: subprocess.run(  # noqa: E731
            [sys.executable, str(ROOT / "tools" / "context_hook.py")], input=json.dumps(
                {"hook_event_name": "PostToolUse", "tool_name": "Bash",
                 "tool_input": {"command": "ls"}, "cwd": str(ROOT)}),
            capture_output=True, text=True, env=env, timeout=30)
        first = run()
        self.assertEqual(first.returncode, 0, first.stderr)
        out = json.loads(first.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "PostToolUse")
        self.assertNotIn("permissionDecision", out)
        self.assertIn("GPU wedged on legion", out["additionalContext"])
        second = run()
        self.assertEqual((second.returncode, second.stdout), (0, ""))

    def test_watch_alerts_owners_and_the_user_once_per_incident(self):
        os.environ["HERALD_SESSION_LABEL"] = "physics"
        devices.LEASES.parent.mkdir(parents=True, exist_ok=True)
        devices.LEASES.write_text(json.dumps([{
            "id": "abc", "machine": "legion", "what": "render_model.py", "exclusive": False,
            "mem_gb": None, "by": "herald_session_label=physics",
            "started": _iso(NOW - dt.timedelta(hours=3)),
            "expires": _iso(dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1))}]))
        lines = ["48211|D|01:48:12|drm_release|/user.slice/loopsim-arm-pick.service|"
                 "python3 pickup_plan.py --frames 120",
                 "49012|Dl|01:20:02|drm_open|/user.slice/xvfb.service|Xvfb :99"]
        state = {"reply": {"reachable": True, "gpu_d": lines}}
        fake = lambda n, s: {"name": n, **state["reply"]}  # noqa: E731
        machines = {"legion": {"ssh": "legion", "os": "linux",
                               "gpu_wedge_fix": "herald root run -- reboot-legion"},
                    "mini": {"ssh": "mini", "os": "macos"}}
        pushes = []
        with mock.patch.object(devices, "machines", lambda: machines), \
                mock.patch.object(devices, "_now", lambda: NOW), \
                mock.patch("herald.notify.push", lambda t, m, **k: pushes.append(m) or True), \
                mock.patch.object(devices.config, "get",
                                  lambda k, d=None: {"devices.unit_owners": Ownership.RULES}
                                  .get(k, d)):
            first = devices.watch(now=NOW, probe_fn=fake)
            again = devices.watch(now=NOW + dt.timedelta(minutes=2), probe_fn=fake)
            state["reply"] = {"reachable": False}
            asleep = devices.watch(now=NOW + dt.timedelta(minutes=4), probe_fn=fake)
            state["reply"] = {"reachable": True}
            over = devices.watch(now=NOW + dt.timedelta(minutes=6), probe_fn=fake)
        self.assertIn("legion: wedge began", first)
        self.assertIn("legion: alerted herald_session_label=physics", first)
        self.assertEqual(again, [], "no repeat while the same incident lasts")
        self.assertEqual(asleep, [], "unreachable is not the end of an incident")
        self.assertEqual(over, ["legion: wedge over"])
        self.assertEqual(len(pushes), 1)
        self.assertIn("Fix: herald root run -- reboot-legion", pushes[0])
        self.assertIn("pickup_plan.py", pushes[0])
        note = hook.session_alerts(self.event())
        self.assertIn("Yours: pid 48211 python3 pickup_plan.py", note)
        self.assertEqual(hook.session_alerts(self.event()), "")
        journal = next((self.tmp / "ledger" / "journal").glob("*.md")).read_text()
        self.assertIn("GPU wedge on legion detected", journal)
        self.assertIn("GPU wedge on legion over", journal)


if __name__ == "__main__":
    unittest.main()
