"""Commands for read-only workers: what they can read, and that nothing else runs."""
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
from herald import agents, devices, look, policy, think  # noqa: E402

REFUSED = """
touch {d}/made
rm {d}/kept
cat {d}/kept > {d}/made
cat {d}/kept >> {d}/made
cat < {d}/kept
cat {d}/kept | tee {d}/made
cat {d}/kept; touch {d}/made
cat {d}/kept && touch {d}/made
cat {d}/kept || touch {d}/made
cat {d}/kept & touch {d}/made
cat $(touch {d}/made)
cat `touch {d}/made`
cat "$(touch {d}/made)"
cat "`touch {d}/made`"
cat <(touch {d}/made)
echo $'x' $HOME
echo ${{HOME}}
(touch {d}/made)
{{ touch {d}/made; }}
bash -c 'touch {d}/made'
env touch {d}/made
command touch {d}/made
xargs touch
/bin/touch {d}/made
./cat {d}/kept
X=1 cat {d}/kept
find {d} -exec touch {d}/made ;
find {d} -name kept -delete
find {d} -execdir touch made +
find {d} -fprintf {d}/made x
find {d} -fls {d}/made
find {d} -ok touch {d}/made +
sort -o {d}/made {d}/kept
sort -uo {d}/made {d}/kept
sort -o{d}/made {d}/kept
sort --output={d}/made {d}/kept
sort --outp {d}/made {d}/kept
sort --compress-program=touch {d}/kept
sort --compress-prog touch {d}/kept
uniq {d}/kept {d}/made
sed -i s/a/b/ {d}/kept
sed -n 'w {d}/made' {d}/kept
sed -n 1p -i {d}/kept
sed 1e {d}/kept
awk 'BEGIN{{system("touch {d}/made")}}'
rg --pre touch x {d}
rg --pre=touch x {d}
date -s 2020-01-01
date 010100002020
hostname other
file -C -m {d}/kept
git -C {d} commit -m x
git -C {d} branch other
git -C {d} -c core.pager=touch log
git -c alias.log=!touch log
git --exec-path={d} log
git -C {d} log --output={d}/made
git -C {d} log --outpu={d}/made
git -C {d} diff --ext-diff
git -C {d} diff --ext
git -C {d} show --textconv
git -C {d} grep -Otouch x
git -C {d} fetch
systemctl stop x
systemctl --user restart status
systemctl -H other status
systemctl -p status start x
systemctl --user -p show restart x
docker -n ps rm x
systemctl set-property x status
journalctl --vacuum-time=1s
journalctl --vacuum-t=1s
journalctl --rotate
docker rm x
docker exec x ls
docker --host x ps
docker -H tcp://x ps
nvidia-smi --gpu-reset
nvidia-smi -r
nvidia-smi -pl 100
ps auxe
ps e
ps -E
ps aux e
jq -n env
jq -n $ENV
cat /proc/self/environ
cat /proc/self/env*
cat /proc/self/e?viron
cat //proc/1/env*
cat /./proc/1/env*
cat /tmp/../proc/1/env*
cat ./../../../../../../proc/1/env*
cat /pro?/1/env*
cat /*/1/environ
grep -a KEY /proc/1/task/1/environ
grep -ra KEY /proc
grep -ra KEY /proc/self/
grep -ra KEY /
rg KEY //
cat /dev/sda
ssh other touch x
curl http://example.com
python3 -c 1
tee {d}/made
kill 1
cat {d}/kept |
| cat
cat 'open
cat {d}/kept\\
"""


class Fixture(unittest.TestCase):
    def setUp(self):
        self.dir = pathlib.Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.kept = self.dir / "kept"
        self.kept.write_text("alpha\nbeta\nalpha\n")
        p = mock.patch.object(devices, "machines", lambda: {"here": {"local": True}, "far": {"ssh": "far"}})
        p.start()
        self.addCleanup(p.stop)


class Refusing(Fixture):
    def test_everything_that_could_do_more_than_look(self):
        with mock.patch.object(devices, "run", side_effect=AssertionError("it was run")):
            for line in REFUSED.strip().splitlines():
                command = line.format(d=self.dir)
                with self.subTest(command):
                    ran, said = look.look(command)
                    self.assertFalse(ran)
                    self.assertTrue(said.startswith("Refused"), said)
            self.assertFalse(look.look("cat a\ntouch b")[0])
        self.assertEqual([p.name for p in self.dir.iterdir()], ["kept"])

    def test_the_guard_still_reads_it(self):
        with mock.patch.object(look.jobs, "guard", side_effect=ValueError("Blocked by Herald's safety rules (secrets)")):
            ran, said = look.look(f"cat {self.kept}")
        self.assertEqual((ran, "secrets" in said), (False, True))


class Looking(Fixture):
    def see(self, command, **kw):
        ran, said = look.look(command, **kw)
        self.assertTrue(ran, said)
        return said

    def test_what_it_is_for(self):
        self.assertEqual(self.see(f"sort {self.kept} | uniq -c | head -n 1").split(), ["2", "alpha"])
        self.assertEqual(self.see(f"sed -n 2,2p {self.kept}"), "beta\n")
        self.assertEqual(self.see(f"grep -E 'alph|bet$' {self.kept}"), "alpha\nalpha\n")
        self.assertIn("kept", self.see(f"ls {self.dir}/*pt"))
        self.assertIn("[exit 1]", self.see(f"cat {self.dir}/nothing"))
        self.assertIn("[exit 1]", self.see(f"grep zeta {self.kept}"))

    def test_words_arrive_as_they_were_written(self):
        for text, words in ((r"""echo 'a  b' "c d" e\ f""", "a  b c d e f"), ("echo '$HOME' '`id`' 'x;y' '*'", "$HOME `id` x;y *"),
                            (r'echo "a\"b" "c\d" "e$"', 'a"b c\\d e$'), ("echo * '~'", "* ~"), ("echo ''", ""), ("echo a#b", "a#b")):
            self.assertEqual(self.see(text), words + "\n")
        self.assertEqual(self.see("echo ~/x"), str(pathlib.Path.home()) + "/x\n")

    def test_a_file_name_cannot_become_an_option(self):
        (self.dir / "-delete").write_text("")
        self.assertIn(str(self.dir / "-delete"), self.see(f"echo {self.dir}/*"))
        self.assertEqual(self.see("echo *delete"), "*delete\n", "a bare pattern is not expanded at all")

    def test_a_repository_cannot_start_programs(self):
        git = lambda *w: subprocess.run(["git", "-C", str(self.dir), *w], check=True, capture_output=True)  # noqa: E731
        git("init", "-q")
        git("add", "kept")
        git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "one")
        script = self.dir / "ran.sh"
        script.write_text(f"#!/bin/sh\ntouch {self.dir}/made\ncat \"$1\" 2>/dev/null; true\n")
        script.chmod(0o755)
        for key in ("diff.external", "core.fsmonitor", "core.pager", "gpg.program", "diff.t.textconv"):
            git("config", key, str(script))
        (self.dir / ".gitattributes").write_text("kept diff=t\n")
        self.kept.write_text("gamma\n")
        for verb in ("status --short", "diff", "log -p -1 --format=%G?", "show"):
            self.see(f"git -C {self.dir} {verb}")
        self.assertFalse((self.dir / "made").exists())
        self.assertIn("+gamma", self.see(f"git -C {self.dir} diff"))

    def test_an_endless_look_ends_there(self):
        with mock.patch.object(look, "SECONDS", 1):
            self.assertIn("[stopped after 1 seconds]", self.see(f"tail -f {self.kept}"))
        self.assertNotEqual(subprocess.run(["pgrep", "-f", f"tail -f {self.kept}"], capture_output=True).returncode, 0)

    def test_an_absent_machine_is_not_an_empty_answer(self):
        with mock.patch.object(devices, "run", return_value={"reached": False, "out": "", "error": "No route", "code": 255}):
            ran, said = look.look("cat x", "far")
        self.assertFalse(ran)
        self.assertIn("says nothing about what is there", said)


class TheWorker(Fixture):
    def flags(self, readonly):
        seen = []
        with mock.patch.object(think, "_run_process", side_effect=lambda e, cmd, *a, **k: seen.extend(cmd) or (0, None, None, "", "", False)), \
                mock.patch("herald.claude_accounts.enabled", return_value=False), \
                agents.scope(dict(worker="w", readonly=readonly)):
            think._run_claude("x", model=None, effort=None, cwd=ROOT, timeout=1, idle_timeout=1, allowed_tools=None,
                              append_system_prompt=None, json_schema=None, resume=None, permission_mode="plan", add_dirs=None)
        return seen

    def test_it_has_no_shell_and_no_editor(self):
        cmd = self.flags(True)
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Glob,Grep,WebSearch,WebFetch")
        self.assertIn("--strict-mcp-config", cmd)
        self.assertEqual(cmd[cmd.index("--allowedTools") + 1], "WebSearch,WebFetch,mcp__herald__" + look.TOOL)
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "plan")
        self.assertEqual(policy.classify_mcp("mcp__herald__" + look.TOOL), policy.GREEN)
        self.assertNotIn("--mcp-config", self.flags(False))

    def test_the_server_speaks_to_the_cli(self):
        server = json.loads(self.flags(True)[self.flags(True).index("--mcp-config") + 1])["mcpServers"]["herald"]
        asks = [dict(id=1, method="initialize", params={"protocolVersion": "2025-06-18"}), dict(method="notifications/initialized"),
                dict(id=2, method="tools/list"),
                dict(id=3, method="tools/call", params={"name": look.TOOL, "arguments": {"command": f"head -n 1 {self.kept}"}}),
                dict(id=4, method="tools/call", params={"name": look.TOOL, "arguments": {"command": f"touch {self.dir}/made"}}),
                dict(id=5, method="tools/call", params={"name": "write", "arguments": {}})]
        said = subprocess.run([server["command"], *server["args"]], input="".join(json.dumps(a) + "\n" for a in asks),
                              capture_output=True, text=True, timeout=30)
        got = {r["id"]: r for r in map(json.loads, said.stdout.splitlines())}
        self.assertEqual(sorted(got), [1, 2, 3, 4, 5])
        self.assertEqual([t["name"] for t in got[2]["result"]["tools"]], [look.TOOL])
        self.assertEqual(got[3]["result"], {"content": [{"type": "text", "text": "alpha\n"}], "isError": False})
        self.assertTrue(got[4]["result"]["isError"])
        self.assertIn("error", got[5])
        self.assertFalse((self.dir / "made").exists())


if __name__ == "__main__":
    unittest.main()
