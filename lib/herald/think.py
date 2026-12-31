"""The one place Herald reaches a model — by running a first-party CLI.

Nothing here speaks HTTP to a model API. `claude` (Claude Code), `codex`
(the Codex CLI) or `kiro-cli` is launched as a subprocess and authenticates itself against
the user's own subscription. That is what makes this legitimate under either
vendor's terms (subscription OAuth is authorized for the first-party tools
only, never for third-party callers), and it is why this module must never be
"optimized" into an SDK client.

Engines are chosen and never fallen back to. Herald used to hand an interrupted
run to `codex exec` with a saved work record when Claude hit a usage limit;
that came out on 9 September 2026 because the redundancy was not worth the
amount of logic it took to carry a transcript handoff between two engines.
What came back on 22 September 2026 is narrower and different in kind: the
caller *picks* an engine (`engine="codex"`, `/codex` in Telegram, or
`engines.default_engine` in the config) and the run lives and dies there. A
usage limit or a timeout is still a failure with a clear error, not a run
that quietly finishes somewhere else, and a session is never resumed across
engines because neither can read the other's transcript. The one route between
them, since 30 October 2026, sits above this module: `routing.py`, an install's
explicit Auto policy, lets the Telegram bridge start a new call on the other
engine from the topic's saved work. This module still runs one engine per call.

The two are made to look the same from the outside -- one `Result`, one
`Progress` stream, one `runs` row -- so that nothing above this module knows
which one ran. The differences that could not be hidden are listed on
`_run_codex`.

Every invocation is metered into the `runs` table, except a private one
(`think(private=...)`, see `private.py`), which is recorded nowhere.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import queue
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
from contextvars import ContextVar
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

from . import capacity, config, db, private as private_mod

# Result text or API status that means "out of quota". Nothing acts on this any
# more except the error message: a caller told "usage limit" knows to wait,
# where a caller told "exit 1" goes looking for a bug that is not there.
_RATE_LIMIT_STATUSES = {429, 529}
_RATE_LIMIT_HINTS = ("rate limit", "usage limit", "quota", "overloaded",
                     "too many requests", "capacity", "session limit", "rate_limit",
                     "usagelimitreachederror", "you've hit your 5-hour limit",
                     "insufficient credits", "credits exhausted", "credit limit", "out of credits")

# A prompt longer than this is written to a file and referenced by path instead
# of passed on argv.
_ARGV_PROMPT_LIMIT = 120_000

ENGINES = config.ENGINE_NAMES

# The scratch directory of the private session this thread is running, or
# nothing. A thread-local rather than one more argument through every runner,
# because what it changes is spread across them: how each process is launched,
# where an oversized prompt is staged, and whether the run is booked at all.
# `think()` runs each engine in the thread that called it, so the value set
# there is the one every helper below sees.
# Per-invocation scope. Never leak one conversation to a concurrent engine.
agent_scope = ContextVar("agent_scope", default=None)
_private = threading.local()


def _private_scratch() -> Path | None:
    return getattr(_private, "scratch", None)


@functools.lru_cache(maxsize=1)
def _scope_oom_policy(runner: str) -> list[str]:
    """OOMPolicy on scopes arrived in systemd 253; older installs still isolate.

    `continue`: at the memory limit the kernel ends the largest process, which is
    what a tool started, and the session reads that its command was killed. With
    `kill` everything went at once: on 27 December 2026 two Python programs of a
    worker filled its 4 GB and took the whole session with them."""
    try:
        version = subprocess.run([runner, '--version'], capture_output=True, text=True,
                                 timeout=5, check=True).stdout.split()[1]
        return ['--property=OOMPolicy=continue'] if int(version) >= 253 else []
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return []


def _spawn(engine: str, cmd: list[str], **kwargs) -> subprocess.Popen:
    """Start an engine. In a private session it starts inside the read-only
    sandbox, in its own process group so a cancel reaches the engine and not
    only the sandbox in front of it."""
    trace = getattr(_private, "debug_trace", None)
    if trace:
        trace.emit("command", {"argv": cmd, "cwd": kwargs.get("cwd")})
    env = config.agent_env()
    if engine == 'codex' and getattr(_private, 'codex_home', None):
        env['CODEX_HOME'] = _private.codex_home
        from . import codex_accounts
        env['CODEX_SQLITE_HOME'] = (env.get('CODEX_SQLITE_HOME')
                                  or codex_accounts.configured()[0]['home'])
        if _private.codex_home != codex_accounts.configured()[0]['home']:
            cmd = [cmd[0], '-c', 'cli_auth_credentials_store="file"', *cmd[1:]]
        env.pop('CODEX_ACCESS_TOKEN', None)
    if engine == "claude" and cmd[0] == config.get("engines.claude.accounts.cmd", "cswap"):
        # cswap's active-default fast path preserves its environment. An
        # inherited token must not override the account we selected.
        for name in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
                     "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR"):
            env.pop(name, None)
    for name in ('NOTIFY_SOCKET', 'WATCHDOG_PID', 'WATCHDOG_USEC'):
        env.pop(name, None)
    # Opaque invocation correlation for additional context lookups. Never a
    # user prompt or topic name; private retrievals never persist measurements.
    if agent_scope.get():
        env["HERALD_AGENT_SCOPE"] = json.dumps(agent_scope.get())
    env['HERALD_RETRIEVAL_TURN'] = uuid.uuid4().hex
    env.pop('HERALD_HOLD_FILE', None)
    if engine == "claude" and getattr(_private, "hold_file", None):
        env['HERALD_HOLD_FILE'] = str(_private.hold_file)
    # Which conversation this run answers, so `herald notify --file` and
    # `herald quiz` can land in it exactly instead of guessing from whichever
    # turn happens to be live. Only a conversation turn passes a
    # "<chat>:<thread>" key. HERALD_TELEGRAM_TOPIC is its first name, kept for
    # anything that still reads it.
    topic = getattr(_private, "topic", None)
    if topic:
        env["HERALD_TOPIC"] = topic
        env["HERALD_TELEGRAM_TOPIC"] = topic
    scratch = _private_scratch()
    if engine == "kiro":
        kwargs["start_new_session"] = True
    if scratch is not None:
        cmd = private_mod.wrap(cmd, engine, scratch, env)
        env[private_mod.ENV] = "1"
        kwargs["start_new_session"] = True
    parent = os.environ.get('HERALD_WORKER_PARENT')
    unit = None
    if parent and sys.platform == 'linux':
        # The bridge is the control plane. Its model/tools get their own
        # bounded cgroup, tied to the bridge so a crash cannot leave an orphan
        # writing to the same native session that recovery is about to resume.
        runner = shutil.which('systemd-run')
        if not runner:
            raise RuntimeError('Worker isolation requires systemd-run')
        unit = 'herald-turn-' + uuid.uuid4().hex
        prefix = [runner, '--user', '--scope', '--quiet', '--collect',
                  '--unit=' + unit, '--slice=herald-work.slice',
                  '--property=BindsTo=' + parent, '--property=After=' + parent,
                  '--property=MemoryHigh=' + str(config.get('engines.worker_memory_high', '2G')),
                  '--property=MemoryMax=' + str(config.get('engines.worker_memory_max', '3G')),
                  *_scope_oom_policy(runner), '--']
        choom = shutil.which('choom')
        cmd = prefix + ([choom, '-n', '500', '--'] if choom else []) + cmd
    proc = subprocess.Popen(cmd, env=env, **kwargs)
    if unit:
        proc._herald_scope = unit + '.scope'
    return proc


def _stop_worker(proc) -> None:
    unit = getattr(proc, '_herald_scope', None) if proc is not None else None
    if not isinstance(unit, str):
        return
    # Clean up daemonized tools too, even if the engine already exited.
    for args in (['kill', '--signal=KILL', unit], ['stop', '--no-block', unit]):
        try:
            subprocess.run(['systemctl', '--user', *args], capture_output=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            pass


@contextlib.contextmanager
def _catalog_process(cmd: list[str], timeout: int = 20, *, env: dict | None = None):
    """Metadata from a first-party CLI, without a user prompt or model turn.

    Keep stderr private: startup/auth diagnostics can contain account data.
    Both protocols stream unrelated notifications before their response.
    """
    with tempfile.TemporaryDirectory(prefix="herald-models-") as folder:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                env=env if env is not None else config.agent_env(), cwd=folder, start_new_session=True)
        lines = queue.Queue()

        def read():
            try:
                for line in proc.stdout:
                    lines.put(line)
            finally:
                lines.put(None)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline = time.monotonic() + timeout

        def ask(messages, matches, observe=None):
            for message in messages:
                proc.stdin.write(json.dumps(message) + "\n")
            proc.stdin.flush()
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Model catalog timed out")
                try:
                    line = lines.get(timeout=remaining)
                except queue.Empty:
                    raise TimeoutError("Model catalog timed out") from None
                if line is None:
                    raise RuntimeError("Model catalog process exited before replying")
                try:
                    value = json.loads(line)
                except ValueError:
                    continue
                if isinstance(value, dict):
                    if observe:
                        observe(value)
                    if matches(value):
                        return value

        try:
            yield ask
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=3)
            reader.join(timeout=3)
            proc.stdin.close()
            proc.stdout.close()


def codex_account_metadata(home: str) -> dict:
    """Public login identity and limits, without reading credentials or inference."""
    env = config.agent_env()
    env['CODEX_HOME'] = home
    env.pop('CODEX_ACCESS_TOKEN', None)
    cmd = [config.engine_settings('codex').get('cmd') or 'codex']
    from . import codex_accounts
    profiles = codex_accounts.configured()
    if profiles and home != profiles[0]['home']:
        cmd += ['-c', 'cli_auth_credentials_store="file"']
    cmd += ['app-server']
    with _catalog_process(cmd, env=env) as ask:
        response = ask([{'id': 1, 'method': 'initialize', 'params': {
            'clientInfo': {'name': 'herald-accounts', 'version': '1'}}}], lambda v: v.get('id') == 1)
        if 'error' in response:
            raise RuntimeError('Codex account initialization failed')
        response = ask([{'method': 'initialized'}, {'id': 2, 'method': 'account/read',
                       'params': {'refreshToken': True}}], lambda v: v.get('id') == 2)
        account = (response.get('result') or {}).get('account') or {}
        if 'error' in response or account.get('type') != 'chatgpt':
            raise RuntimeError('Codex profile is not signed in to ChatGPT')
        response = ask([{'id': 3, 'method': 'account/rateLimits/read'}], lambda v: v.get('id') == 3)
        if 'error' in response:
            raise RuntimeError('Codex could not read subscription limits')
        return {'account': {k: account.get(k) for k in ('type', 'email', 'planType')},
                'limits': response.get('result') or {}}


def codex_account_login(home: str, *, notify_device: bool = False) -> int:
    """Native browser/device sign-in. Tokens never pass through Herald."""
    env = config.agent_env()
    env['CODEX_HOME'] = home
    env.pop('CODEX_ACCESS_TOKEN', None)
    cmd = [config.engine_settings('codex').get('cmd') or 'codex',
           'login', '--device-auth', '-c', 'cli_auth_credentials_store="file"']
    if not notify_device:
        return subprocess.call(cmd, env=env)
    from . import notify
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1)
    sent = False
    try:
        for line in proc.stdout:
            plain = re.sub(r'\x1b\[[0-9;]*m', '', line)
            code = re.search(r'\b[A-Z0-9]{4,8}-[A-Z0-9]{4,8}\b', plain)
            if code and not sent:
                message = ('Sign in to your second ChatGPT account at https://auth.openai.com/codex/device '
                           'and enter this one-time code: ' + code[0]
                           + '. Use the account with your other Plus benefit. This code expires shortly.')
                sent = notify.send(message, to=notify.own_address(), record=False)
                if not sent:
                    raise RuntimeError('Could not deliver the Codex sign-in instructions')
        return proc.wait()
    finally:
        if proc.poll() is None:
            proc.terminate()
            proc.wait(timeout=5)
        proc.stdout.close()


def _usage_prompt_ready(screen: str) -> bool:
    # Trust/login menus also use ❯ for their selected option. Never type or
    # press Enter into those; a changed prompt must fail closed.
    return bool(re.search(r"^❯[ \u00a0]*(?:Try [^\n]+)?$", screen, re.M)
                and "Claude Code v" in screen)


def subscription_usage(engine: str, timeout: int = 45) -> dict | str:
    """Read subscription metadata through a first-party CLI, without inference.

    Claude needs its interactive /usage screen. Give it a dedicated tmux
    server so sampling never types into somebody's working pane, inherits
    another server's credentials/environment, or kills another session.
    Screen interpretation belongs to usage.py and must fail on layout drift.
    """
    resolve_engine(engine)
    if engine == "codex":
        with _catalog_process([config.engine_settings(engine).get("cmd") or engine,
                               "app-server"], timeout=timeout) as ask:
            response = ask([{"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "herald-usage", "version": "1"}}}],
                lambda v: v.get("id") == 1)
            if "error" in response:
                raise RuntimeError("Codex usage initialization failed")
            response = ask([{"method": "initialized"},
                            {"id": 2, "method": "account/rateLimits/read"}],
                           lambda v: v.get("id") == 2)
            if "error" in response:
                raise RuntimeError("Codex could not read subscription limits; check its login")
            return response.get("result") or {}
    if not shutil.which("tmux"):
        raise RuntimeError("Claude usage requires tmux; install it and retry")
    # A private socket also makes cleanup independent of the user's tmux.
    socket = "herald-usage-" + uuid.uuid4().hex
    env = config.agent_env()
    env.pop("CLAUDECODE", None)
    env.pop("TMUX", None)
    env.pop("TMUX_PANE", None)
    env["TERM"] = "xterm-256color"
    env["TZ"] = str(config.tz())
    base = ["tmux", "-L", socket, "-f", os.devnull]

    def tmux(*args):
        p = subprocess.run([*base, *args], env=env, capture_output=True,
                           text=True, timeout=5)
        if p.returncode:
            # Do not expose startup output: auth prompts can contain codes.
            raise RuntimeError("Claude usage tmux pane exited or could not be captured")
        return p.stdout

    try:
        cmd = [config.engine_settings(engine).get("cmd") or engine,
               "--strict-mcp-config", "--mcp-config", '{"mcpServers":{}}',
               "--tools", ""]
        if engine == "kiro":
            from . import kiro
            name = kiro.profile(lean=True)
            kiro.verify_workspace(name, config.ROOT)
            cmd = [config.engine_settings(engine).get("cmd") or "kiro-cli",
                   "chat", "--v3", "--agent", name, "--trust-workspace"]
        tmux("new-session", "-d", "-s", "usage", "-x", "180", "-y", "80",
             "-c", str(config.ROOT), shlex.join(cmd))
        deadline = time.monotonic() + timeout
        previous, stable_since, screen = "", time.monotonic(), ""
        sent = False
        while time.monotonic() < deadline:
            screen = tmux("capture-pane", "-p", "-t", "usage:0.0")
            if screen != previous:
                previous, stable_since = screen, time.monotonic()
            if (re.search(r"API\s+usage\s+billing", screen, re.I)
                    and time.monotonic() - stable_since >= 0.6):
                # Subscription login is gone. Do not open /cost in API mode.
                return screen
            ready = (_usage_prompt_ready(screen) if engine != "kiro" else
                     bool(re.search(r"^›\s+ask a question or describe a task", screen, re.M))
                     and not re.search(r"trust this|sign in|log in|any key to dismiss", screen, re.I))
            if not sent and ready and time.monotonic() - stable_since >= 0.6:
                # /cost is the built-in /usage alias. Unlike the primary
                # name, built-in aliases cannot be replaced by a skill:
                # https://code.claude.com/docs/en/slash-commands#where-skills-live
                tmux("send-keys", "-t", "usage:0.0", "-l", "/usage" if engine == "kiro" else "/cost")
                tmux("send-keys", "-t", "usage:0.0", "Enter")
                sent = True
            # Wait for data, not just the initial loading panel. Unknown or
            # blocked screens are returned at the deadline and rejected.
            if (sent and "%" in screen and "Current session" in screen and "Current week" in screen
                    and time.monotonic() - stable_since >= 2):
                return screen
            if (engine == "kiro" and sent and "credit" in screen.lower()
                    and time.monotonic() - stable_since >= 2):
                return screen
            time.sleep(0.3)
        return screen
    finally:
        subprocess.run([*base, "kill-server"], env=env, capture_output=True, timeout=5)


_kiro_caps_cache = {}


def _kiro_model_capabilities():
    """Live ACP configuration metadata, with no prompt or inference."""
    cmd = config.engine_settings("kiro").get("cmd") or "kiro-cli"
    cached = _kiro_caps_cache.get(cmd)
    if cached and time.monotonic() - cached[0] < 60:
        return cached[1]
    options = []

    def observe(event):
        params = event.get("params") or {}
        update = params.get("update") or {}
        options.extend(update.get("configOptions") or [])

    with tempfile.TemporaryDirectory(prefix="herald-kiro-catalog-") as folder:
        with _catalog_process([cmd, "acp", "--agent-engine", "v3"]) as ask:
            init = ask([{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": 1, "clientCapabilities": {},
                "clientInfo": {"name": "herald", "version": "1"}}}], lambda v: v.get("id") == 1)
            if "error" in init:
                raise RuntimeError("Kiro could not initialize model capabilities")
            result = ask([{"jsonrpc": "2.0", "id": 2, "method": "session/new", "params": {
                "cwd": folder, "mcpServers": []}}], lambda v: v.get("id") == 2, observe=observe)
            if "error" in result:
                raise RuntimeError("Kiro could not read model capabilities")
            options.extend((result.get("result") or {}).get("configOptions") or [])
            if not any(o.get("id") == "model" for o in options):
                ask([], lambda v: any(o.get("id") == "model" for o in
                    ((v.get("params") or {}).get("update") or {}).get("configOptions", [])), observe=observe)
    models = next((o.get("options", []) for o in reversed(options) if o.get("id") == "model"), [])
    caps = {}
    for model in models:
        meta = (model.get("_meta") or {}).get("kiro") or {}
        if meta.get("hasEffort") is True and isinstance(meta.get("effortLevels"), list):
            caps[model["value"]] = {"efforts": [e for e in meta["effortLevels"] if e in EFFORTS or e == "none"],
                                    "default_effort": meta.get("defaultEffortLevel")}
        elif meta.get("hasEffort") is False:
            caps[model["value"]] = {"efforts": []}
    if not caps:
        raise RuntimeError("Kiro returned no model capability metadata")
    _kiro_caps_cache[cmd] = (time.monotonic(), caps)
    return caps


def available_models(engine: str, *, include_efforts: bool = True) -> list[dict]:
    """Ask the installed CLI for its complete catalog; never run inference.

    Claude's initialization control response contains the picker models.
    Codex's model/list includes hidden entries and supports pagination.
    No credential files, SDK clients or model HTTP APIs are involved.
    """
    resolve_engine(engine)
    if engine == "kiro":
        value = subprocess.run([config.engine_settings(engine).get("cmd") or "kiro-cli",
            "chat", "--v3", "--list-models", "--format", "json"],
            env=config.agent_env(), capture_output=True, text=True, timeout=20)
        if value.returncode:
            raise RuntimeError("Kiro could not list models; check its login")
        rows = json.loads(value.stdout).get("models", [])
        try:
            caps = _kiro_model_capabilities() if include_efforts else {}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            caps = {}  # Missing metadata is unknown, never "no adjustable effort".
        result = [{"engine": engine, "model": r["model_id"], "name": r["model_name"],
                   **caps.get(r["model_id"], {}), "capabilities_version": 1 if r["model_id"] in caps else 0,
                   "context_window": r.get("context_window_tokens"),
                   "rate_multiplier": r.get("rate_multiplier")} for r in rows]
    elif engine == "claude":
        cmd = [config.engine_settings("claude").get("cmd") or "claude", "-p", "--input-format", "stream-json", "--output-format",
               "stream-json", "--verbose", "--no-session-persistence"]
        with _catalog_process(cmd) as ask:
            value = ask([{"type": "control_request", "request_id": "herald-models",
                          "request": {"subtype": "initialize"}}],
                        lambda v: v.get("type") == "control_response" and
                        (v.get("response") or {}).get("request_id") == "herald-models")
            response = value.get("response") or {}
            if response.get("subtype") != "success":
                raise RuntimeError("Claude could not list models")
            rows = (response.get("response") or {}).get("models", [])
            result = [{"engine": engine, "model": r["value"],
                       "name": r.get("displayName") or r["value"],
                       "efforts": [e for e in r.get("supportedEffortLevels", [])
                                   if isinstance(e, str)] if r.get("supportsEffort") else []}
                      for r in rows if isinstance(r, dict) and isinstance(r.get("value"), str)]
    else:
        with _catalog_process([config.engine_settings("codex").get("cmd") or "codex", "app-server"]) as ask:
            init = ask([{"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "herald", "version": "1"}}}], lambda v: v.get("id") == 1)
            if "error" in init:
                raise RuntimeError("Codex could not initialize its model catalog")
            messages = [{"method": "initialized"}]
            result, seen, cursor = [], set(), None
            for request_id in range(2, 102):
                params = {"includeHidden": True, "limit": 100}
                if cursor:
                    params["cursor"] = cursor
                value = ask([*messages, {"id": request_id, "method": "model/list", "params": params}],
                            lambda v: v.get("id") == request_id)
                messages = []
                if "error" in value:
                    raise RuntimeError("Codex could not list models")
                page = value.get("result") or {}
                result.extend({"engine": engine, "model": r["model"],
                               "name": r.get("displayName") or r["model"],
                               "efforts": [e["reasoningEffort"] for e in r.get("supportedReasoningEfforts", [])
                                           if isinstance(e, dict) and isinstance(e.get("reasoningEffort"), str)],
                               "default_effort": r.get("defaultReasoningEffort")}
                              for r in page.get("data", []) if isinstance(r, dict) and
                              isinstance(r.get("model"), str))
                cursor = page.get("nextCursor")
                if not cursor:
                    break
                if cursor in seen:
                    raise RuntimeError("Codex repeated a model catalog page")
                seen.add(cursor)
            else:
                raise RuntimeError("Codex model catalog exceeded its page limit")
    # Catalogs can repeat aliases; expose each selectable value once.
    unique = {}
    for row in result:
        if row["model"]:
            unique.setdefault(row["model"], row)
    if not unique:
        raise RuntimeError(f"{engine.capitalize()} returned no selectable models")
    return list(unique.values())

# Catalogs determine which of these levels a particular model supports.
EFFORTS = ("low", "medium", "high", "xhigh", "max", "ultra")
_CODEX_EFFORTS = {"minimal": "minimal", "low": "low", "medium": "medium",
                  "none": "none", "high": "high", "xhigh": "xhigh", "max": "max", "ultra": "ultra"}


def normalize_effort(level: str | None) -> str | None:
    """Canonical effort name, or None for "the engine's own default".
    Raises ValueError on anything that is not a level either engine knows."""
    if level is None or level == "":
        return None
    level = level.strip().lower()
    if level == "auto":
        return None
    if level in EFFORTS or level in _CODEX_EFFORTS:
        return level
    raise ValueError(f"unknown effort {level!r}; one of {', '.join(EFFORTS)}")


def codex_effort(level: str | None) -> str | None:
    return _CODEX_EFFORTS.get(level) if level else None


def claude_permission_mode(surface: str) -> str:
    """The --permission-mode a Claude session on `surface` starts in.

    `safety.engine_mode` decides per surface: "herald" makes Herald's guard the
    only check (bypassPermissions); "auto" keeps Claude's classifier on top of
    it. An explicit engines.claude.permission_mode overrides both. Shared with
    bin/herald-brain, whose Remote Control server otherwise starts every
    claude.ai session in Claude's Manual mode: the web app's mode menu offers
    no bypass, so on 8 Dec 2026 sessions opened from the website asked before
    edits and commands while the guard was meant to be the only check.
    """
    explicit = config.get("engines.claude.permission_mode")
    if explicit:
        return explicit
    from . import safety  # noqa: PLC0415
    mode = safety.engine_mode(surface, str(config.ROOT), str(config.HOME))
    return "bypassPermissions" if mode == "herald" else "auto"


def claude_effort(level: str | None) -> str | None:
    # "minimal" is Codex-only; Claude's floor is "low".
    if level in ("ultra", "none"):
        raise ValueError(f"Claude does not support effort {level!r}")
    return "low" if level == "minimal" else level


def resolve_engine(engine: str | None) -> str:
    """The requested provider, or the user's configured default."""
    engine = (engine or config.default_engine()).lower()
    if engine not in ENGINES:
        raise ValueError(f"unknown engine {engine!r}; one of {', '.join(ENGINES)}")
    if engine not in config.enabled_engines():
        raise ValueError(f"{engine} is disabled; change `herald setup --step providers`")
    return engine

# Subprocesses currently in flight, keyed by whatever the caller wants to be
# able to interrupt them by -- herald-telegram uses its topic key, so `/stop`
# can reach a specific conversation's process. One entry per key: a topic only
# ever has one turn running at a time (its own lock in herald-telegram
# enforces that), so a second registration under the same key never happens
# in practice, but `cancel()` only ever acts on whatever is in here now.
_active_lock = threading.Lock()
_active: dict[str, dict] = {}


class _ClaudeCommands:
    """One CLI process. Only its stream loop writes stdin and handles replies."""

    def __init__(self, hold: Path | None = None):
        self.foreground = {}
        #: Every main-session call without a result: id -> its message's id, in order.
        self.open: dict[str, str] = {}
        #: When a message's next call could start: it was written, or the one before ended.
        self.since: dict[str, float] = {}
        #: Read by tools/hold_queued.py. Calls queued behind a command that was
        #: moved to the background, and the message they belong to.
        self.hold = hold
        self.held: list[str] = []
        self.held_message: str | None = None
        self.requests = queue.SimpleQueue()
        self.pending = {}

    def observe(self, event):
        kind = event.get("type")
        if kind == "system" and event.get("subtype") == "task_started":
            ready = self.foreground.get(event.get("tool_use_id"))
            if ready:
                ready.set()
        elif kind == "control_response":
            reply = event.get("response") or {}
            pending = self.pending.pop(reply.get("request_id"), None)
            if pending:
                tool, answer = pending
                ok = (reply.get("subtype") == "success" and
                      (reply.get("response") or {}).get("backgrounded") is True)
                if ok:
                    with _active_lock:
                        self.foreground.pop(tool, None)
                answer.put(ok)
        elif kind in ("assistant", "user"):
            for block in (event.get("message") or {}).get("content") or []:
                if not isinstance(block, dict):
                    continue
                if not event.get("parent_tool_use_id"):
                    self._track(kind, event, block)
                if (kind == "assistant" and block.get("type") == "tool_use"
                        and block.get("name") == "Bash" and block.get("id")
                        and isinstance(block.get("input") or {}, dict)
                        and not (block.get("input") or {}).get("run_in_background")):
                    with _active_lock:
                        self.foreground[block["id"]] = threading.Event()
                elif kind == "user" and block.get("type") == "tool_result":
                    with _active_lock:
                        ready = self.foreground.pop(block.get("tool_use_id"), None)
                        if ready:
                            ready.set()

    def _track(self, kind, event, block):
        with _active_lock:
            if kind == "assistant" and block.get("type") == "tool_use" and block.get("id"):
                message = (event.get("message") or {}).get("id") or ""
                self.open[block["id"]] = message
                self.since.setdefault(message, time.monotonic())
                if message and message == self.held_message:
                    # Still being written when the command before it was moved.
                    self._hold([*self.held, block["id"]])
            elif kind == "user" and block.get("type") == "tool_result":
                message = self.open.pop(block.get("tool_use_id"), None)
                if message in self.open.values():
                    self.since[message] = time.monotonic()
                else:
                    self.since.pop(message, None)

    def _hold(self, tools):
        """Under _active_lock. The whole list at once, so the hook never reads half."""
        self.held = tools
        if self.hold is None:
            return
        try:
            self.hold.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.hold.with_suffix(".tmp")
            tmp.write_text(json.dumps(tools))
            os.replace(tmp, self.hold)
        except OSError as exc:
            print(f"herald: queued calls not held ({type(exc).__name__})", file=sys.stderr, flush=True)

    def hold_after(self, tool):
        """Hold what is queued behind `tool`. A call that already runs beside it
        is on the list too, harmlessly: its hook has been and gone."""
        message = self.open.get(tool)
        if message:
            self.held_message = message
            self._hold([t for t, m in self.open.items() if m == message and t != tool])

    def was_held(self, block):
        # The list also names calls that had already run; only the hook says this.
        return bool(block.get("is_error")) and block.get("tool_use_id") in self.held \
            and "Held, not run and not failed" in _result_text(block)

    def let_go(self):
        self.held_message = None
        self._hold([])

    def overdue(self, after):
        """The command that has run for `after` seconds, or how long until one has."""
        now = time.monotonic()
        waits = [0.25]
        for tool, ready in self.foreground.items():
            left = after - (now - self.since.get(self.open.get(tool), now))
            # `ready` is Claude saying the command runs; one still queued is not.
            if ready.is_set() and left <= 0:
                return tool, 0
            waits.append(left if left > 0 else 0.25)
        return None, max(0.05, min(waits))

    def flush(self, proc):
        while not self.requests.empty():
            tool, deadline, answer = self.requests.get_nowait()
            if time.monotonic() >= deadline or tool not in self.foreground or any(
                    other == tool for other, _ in self.pending.values()):
                answer.put(False)
                continue
            rid = uuid.uuid4().hex
            request = {"type": "control_request", "request_id": rid,
                       "request": {"subtype": "background_tasks", "tool_use_id": tool}}
            self.pending[rid] = (tool, answer)
            try:
                proc.stdin.write(json.dumps(request) + "\n")
                proc.stdin.flush()
            except (OSError, ValueError):
                self.pending.pop(rid)
                answer.put(False)

    def close(self):
        for ready in self.foreground.values():
            ready.set()
        for _, answer in self.pending.values():
            answer.put(False)
        while not self.requests.empty():
            self.requests.get_nowait()[2].put(False)
        if self.hold is not None:
            self.hold.unlink(missing_ok=True)


def can_background(key, tool):
    with _active_lock:
        commands = _active.get(key, {}).get("commands")
        return commands is not None and tool in commands.foreground


def background_command(key: str, tool: str, timeout=8) -> bool:
    """Ask Claude to release just this Bash call. Never stop or rerun it.

    What was queued behind it is held rather than run without its result."""
    answer = queue.SimpleQueue()
    with _active_lock:
        entry = _active.get(key, {})
        commands = entry.get("commands")
        if not commands or not entry.get("accepting_steers") or tool not in commands.foreground:
            return False
        ready = commands.foreground[tool]
    # Bash becomes a targetable task only a few seconds after tool_use.
    deadline = time.monotonic() + timeout
    ready.wait(min(4, timeout))
    with _active_lock:
        if (_active.get(key) is not entry or not entry.get("accepting_steers")
                or commands.foreground.get(tool) is not ready):
            return False
        commands.hold_after(tool)
        commands.requests.put((tool, deadline, answer))
    try:
        moved = answer.get(timeout=max(0, deadline - time.monotonic()))
    except queue.Empty:
        moved = False
    if not moved:
        with _active_lock:
            commands.let_go()  # It ended by itself, so what follows has its result.
    return moved


#: A message sent during a turn waits this long at most for a running command.
YIELD_AFTER = 5.0


def yield_to(key: str, text: str, after: float = YIELD_AFTER) -> None:
    """Let the model read `text`, a message of the user's just given to `steer`,
    without waiting for a long command: one that has run for `after` seconds, now
    or while the message is still unread, moves to the background.

    Claude reads a message between calls, so until December 2026 one sent
    during a ten-minute build was read when the build ended. Only Claude can
    move a running command; for another engine this returns at once."""
    with _active_lock:
        entry = _active.get(key) or {}
        commands, unread = entry.get("commands"), entry.get("unread")
    if not commands or unread is None:
        return

    def wait():
        while True:
            with _active_lock:
                if _active.get(key) is not entry or not entry.get("accepting_steers") or not unread(text):
                    return
                tool, pause = commands.overdue(after)
            if tool:
                background_command(key, tool)
                pause = 0.25
            time.sleep(pause)
    threading.Thread(target=wait, daemon=True, name="yield-to-user").start()


def cancel(key: str) -> bool:
    """Terminate the engine subprocess running under `key`, if any.

    This is the only way to interrupt a `think()` call already in progress --
    the call itself blocks the calling thread until the subprocess exits, so
    whatever wants to stop it has to reach the process directly, from a
    different thread. Returns True if something was found and signalled,
    False if `key` had nothing running (already finished, or never started).
    """
    with _active_lock:
        entry = _active.get(key)
    if entry is None or entry["proc"].poll() is not None:
        return False
    with _active_lock:
        entry["cancelled"].set()
        entry["accepting_steers"] = False
    if entry.get("protocol_cancel"):
        return True  # The app-server loop sends turn/interrupt, with a kill backstop.
    try:
        if entry.get("interrupt_signal"):
            entry["proc"].send_signal(entry["interrupt_signal"])
        elif entry.get("process_group"):
            os.killpg(entry["proc"].pid, signal.SIGTERM)
        else:
            entry["proc"].terminate()
    except ProcessLookupError:
        pass  # it completed between poll() and the signal
    return True


def last_trace():
    """The debug trace of this thread's last launch, or None."""
    return getattr(_private, "last_trace", None)


def steering_target(key: str):
    """Opaque identity for input preparation; steer() rechecks it atomically."""
    with _active_lock:
        entry = _active.get(key)
        return entry if entry and entry.get("accepting_steers") else None


def steer(key: str, text: str, *, target=None) -> bool:
    """Inject an additional user message into the live run under `key`, if
    it's still accepting them. Returns whether it landed -- False means
    nothing is running under `key`, or what was running has already committed
    to finalizing, and the caller should start a fresh turn instead.

    Checking "is it still accepting" and enqueueing the message happen under
    the same `_active_lock` acquisition as the one place that flips
    `accepting_steers` to False (`_run_claude`, right after it sees a `result`
    event with nothing queued). That's deliberate: a message arriving in the
    gap between "the run decided to close" and "the run actually closed"
    would otherwise land in a queue nobody reads again, silently dropped --
    worse than the caller falling back to a normal new turn.

    Codex exec reads its prompt once and closes stdin. The app-server adapter
    accepts steers while its turn is active and confirms them over JSON-RPC.
    The caller gets False and starts a fresh turn, which is the same path a
    Claude run takes once it has committed to finalizing.

    `target`, when supplied by steering_target(), binds expensive attachment
    preparation to that exact run. A later run under the same key rejects it.
    """
    with _active_lock:
        entry = _active.get(key)
        if entry is None or not entry.get("accepting_steers") or (target is not None and entry is not target):
            return False
        entry["steer_queue"].put(text)
        return True


def _asleep(state: dict, key: str | None, now: bool) -> None:
    """The model has ended its turn while its process waits for work it started
    (True), or it has said or done something again (False)."""
    if state.get("asleep", False) == now:
        return
    state["asleep"] = now
    with _active_lock:
        if key and _active.get(key) is not None:
            _active[key]["asleep"] = now


def asleep(key: str) -> bool:
    """Whether the live run under `key` has stopped and only waits. Something
    delivered to it then wakes it; delivered while it works it is just read."""
    with _active_lock:
        return bool((_active.get(key) or {}).get("asleep"))


def current_progress(key: str) -> str:
    """Whatever `_tool_summary` last reported for the live run under `key`,
    or "" if there is none -- so a caller telling the user their steer landed can
    say what it landed after."""
    with _active_lock:
        entry = _active.get(key)
    return (entry or {}).get("progress", "")


@dataclass
class Result:
    ok: bool
    text: str = ""
    engine: str = ""
    model: str | None = None
    session_id: str | None = None
    cost_usd: float | None = None
    duration_ms: int | None = None
    structured: dict | None = None
    error: str | None = None
    cancelled: bool = False
    rate_limited: bool = False
    denials: list = field(default_factory=list)
    context_tokens: int | None = None
    context_window: int | None = None
    credits_used: float | None = None

    def json(self) -> dict | None:
        """The reply parsed as JSON, whether it came back structured or fenced."""
        if self.structured is not None:
            return self.structured
        text = self.text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
        try:
            return json.loads(text)
        except (json.JSONDecodeError, ValueError):
            return None


def _looks_rate_limited(exit_code: int, payload: dict | None, stderr: str) -> bool:
    if payload:
        if payload.get("api_error_status") in _RATE_LIMIT_STATUSES:
            return True
        blob = f"{payload.get('result', '')} {payload.get('subtype', '')}".lower()
    else:
        blob = ""
    blob += " " + (stderr or "").lower()
    if exit_code != 0 and any(h in blob for h in _RATE_LIMIT_HINTS):
        return True
    return any(h in blob for h in _RATE_LIMIT_HINTS) and (exit_code != 0 or not payload
                                                          or payload.get("is_error"))


def _stage_prompt(prompt: str, workdir: Path) -> tuple[str, Path | None]:
    """Keep very large prompts off argv."""
    if len(prompt) <= _ARGV_PROMPT_LIMIT:
        return prompt, None
    folder = _private_scratch() or config.RAW
    folder.mkdir(parents=True, exist_ok=True)
    fh = tempfile.NamedTemporaryFile("w", suffix=".prompt.md", dir=folder,
                                     delete=False, encoding="utf-8")
    fh.write(prompt)
    fh.close()
    path = Path(fh.name)
    return (f"Read the file at {path} in full. It contains your complete "
            f"instructions for this task. Follow them."), path


@dataclass
class Progress:
    """One thing that just happened inside a running turn.

    A subagent's own work arrives as "agent_start" (text: its description),
    "agent_text", "agent_tool" (with `tool`, the call's id), "agent_tool_done"
    (text ok or error) and "agent_done" (text: its report), each with
    `agent` set, so a surface can show it apart from the main session. A
    "tool_detail" from inside a subagent carries `agent` too. "plan" is a
    Codex plan update: JSON [{text, state}].

    `kind` is "text" for something the model said -- the sentences it writes
    between tool calls, explaining what it is about to do and what it found --
    "commentary" for a standalone Codex update,
    "reasoning" for a reasoning summary (Codex only; never meant as a message to
    the user), "thinking" for a Claude thinking block that arrived with words in
    it (most carry none; one that does is usually something the model meant to
    say), "tool" for a call it made, and "thinking_tokens" for Claude's running
    estimate of how many tokens it has spent thinking in the current request
    (the text is the number), which carries no words but proves it is working.
    "context" is the size of the main session after a model call: JSON {tokens,
    window}, window None when the engine does not say. "interim" is a whole reply the turn gave
    before going back to wait on background work; a handler that delivers it
    returns True (see `_offer_interim`). Both of the first two come out of the stream-json output that
    is already flowing, so neither costs a token or a millisecond.

    The narration used to be dropped on the floor here, which is why watching a
    turn from Telegram felt so much worse than watching one in a terminal: the
    terminal shows what the model is thinking through, and Telegram was showing
    a list of file paths.
    """
    kind: str
    text: str
    # The Agent call this event belongs to, for the "agent_*" kinds: the
    # tool_use id of the call that started the subagent. None for the main
    # session. See `_handle_subagent_line`.
    agent: str | None = None
    # The tool_use id, for "tool" and "tool_done": it pairs a call with its
    # result, so a surface can show which steps are still running. A
    # "tool_done" event's text is "ok" or "error". "tool_detail" (only for
    # labels starting "apple:") carries JSON with id, name, input, output,
    # state ("running", "ok" or "error") and, once finished, ms: the input
    # on the running event, the output on the finished one, redacted and
    # truncated with an explicit marker.
    tool: str | None = None


def _note_context(state: dict, on_progress, tokens, window=None) -> None:
    """Report how big the conversation is after a model call, when it changed."""
    if on_progress and tokens and state.get("context_noted") != (tokens, window):
        state["context_noted"] = (tokens, window)
        on_progress(Progress("context", json.dumps({"tokens": tokens, "window": window})))


def _prompt_tokens(usage: dict) -> int:
    """The size of one Claude call's prompt, cached or not."""
    return sum(usage.get(k) or 0 for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))


def _text_summary(block: dict) -> str:
    """The model's narration, whole.

    Not truncated and not collapsed. It was both at first -- 400 characters,
    newlines squashed -- which quietly dropped the end of any longer thought,
    and dropping text is exactly what a progress display must not do. Whoever
    renders this decides how much of it fits; that is a display question, and
    the answer to it should not be baked in here where nothing can recover
    what was cut.
    """
    return (block.get("text") or "").strip()


def _tool_summary(block: dict) -> str:
    """A short human-readable line for one tool_use block -- 'Bash: curl ...',
    'Read: menu.py', not the full call. Used only for a live progress snippet;
    never shown to the model, never costs a token."""
    name = block.get("name") or "tool"
    tool_input = block.get("input") or {}
    if name in _AGENT_TOOLS and tool_input.get("description"):
        return f"{name}: {tool_input['description']}"
    if name == "Bash" and tool_input.get("description"):
        # Claude Code asks the model for a plain-English description of every
        # shell command. A truncated command ("cd ~/x && git fetch -q origin
        # && g...") told someone on a phone nothing about what was running
        # (10 Dec 2026); the description is what the Claude app shows too.
        tail = " (background)" if tool_input.get("run_in_background") else ""
        return f"{name}: {str(tool_input['description']).strip()}{tail}"
    for key in ("command", "file_path", "path", "url", "query", "pattern", "prompt"):
        val = tool_input.get(key)
        if val:
            val = str(val)
            if len(val) > 60:
                val = val[:57] + "..."
            return f"{name}: {val}"
    return name


_AGENT_TOOLS = ("Agent", "Task")

# Structured tool detail ("tool_detail" progress events) for surfaces that
# render each call in full: the actual command or arguments, the result, its
# state and how long it took. Only labels with this prefix receive it; every
# other caller sees exactly the events it always did. Hidden reasoning never
# enters it: only tool calls and their results.
_TOOL_DETAIL_PREFIX = "apple:"
_DETAIL_INPUT_LIMIT = 65536
_DETAIL_OUTPUT_LIMIT = 262144
# A result read from a credential store is withheld whole: redaction catches
# shapes, but a secrets file's values have none.
_SENSITIVE_PATH = re.compile(
    r"(?i)(?:secrets?\.json|credentials?(?:\.json)?\b|\.netrc\b|\.env\b|id_(?:rsa|ed25519|ecdsa)\b"
    r"|\.pem\b|\.p12\b|\.mobileprovision\b|cookies?(?:\.sqlite|\.json)?\b|password|keychain|"
    r"\btoken(?:s)?\.json\b|auth\.json\b|\.ssh/)")
_FALLBACK_SHAPES = re.compile(
    r"(?:sk-[A-Za-z0-9_-]{20,}|gh[pousr]_[A-Za-z0-9]{20,}|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----"
    r"|\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}"
    r"|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{16,})", re.S)
_FALLBACK_ASSIGNED = re.compile(
    r"(?i)\b(password|passwd|secret|token|api[_ -]?key|access[_-]?key|client[_-]?secret)\b(\s*[:=]\s*)\S{6,}")
_SENSITIVE_KEYS = re.compile(
    r"(?i)^(?:authorization|cookie|set-cookie|password|passwd|secret|token|access_token|refresh_token"
    r"|client_secret|api_key|apikey|private_key)$")


def _detail_scrubber():
    """This install's redactor (known secret values and credential shapes),
    with a shape-only fallback so detail never goes out unredacted."""
    try:
        from .debugui import redactor  # noqa: PLC0415
        clean = redactor()
    except Exception:  # noqa: BLE001 -- any failure falls back to shapes
        clean = None

    def scrub(value):
        if isinstance(value, dict):
            return {k: "[redacted]" if isinstance(k, str) and _SENSITIVE_KEYS.match(k) else scrub(v)
                    for k, v in value.items()}
        if isinstance(value, list):
            return [scrub(v) for v in value]
        if not isinstance(value, str):
            return value
        if clean is not None:
            try:
                value = clean(value)
            except Exception:  # noqa: BLE001
                pass
        value = _FALLBACK_SHAPES.sub("[redacted]", value)
        return _FALLBACK_ASSIGNED.sub(r"\1\2[redacted]", value)
    return scrub


def _truncate_detail(text: str, limit: int) -> str:
    """Head and tail of `text` within `limit`, saying exactly how much was cut.
    The tail matters: a failing build's error is at the end."""
    if len(text) <= limit:
        return text
    cut = len(text) - limit
    head = limit * 2 // 3
    tail = limit - head
    return f"{text[:head]}\n[truncated {cut} characters]\n{text[len(text) - tail:]}"


def _detail_text(value) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(value)


def _emit_tool_detail(on_progress, tool_id, name, *, state: str, tool_input=None,
                      output=None, ms: int | None = None, sensitive: bool = False,
                      agent: str | None = None) -> None:
    """Send one "tool_detail" event if this turn asked for them (see `think`)."""
    scrub = getattr(_private, "tool_detail", None)
    if scrub is None or not on_progress or not tool_id:
        return
    try:
        if isinstance(tool_input, (dict, list)):
            tool_input = scrub(tool_input)
        text_in = scrub(_detail_text(tool_input))
        if sensitive and output not in (None, ""):
            text_out = "[withheld: result of reading a credential file]"
        else:
            text_out = scrub(_detail_text(output))
        detail = {"id": str(tool_id), "name": str(name or "tool"),
                  "input": _truncate_detail(text_in, _DETAIL_INPUT_LIMIT),
                  "output": _truncate_detail(text_out, _DETAIL_OUTPUT_LIMIT),
                  "state": state}
        if ms is not None:
            detail["ms"] = int(ms)
        if agent:
            detail["agent"] = str(agent)
        on_progress(Progress("tool_detail", json.dumps(detail, ensure_ascii=False), tool=str(tool_id),
                             agent=agent))
    except Exception:  # noqa: BLE001 -- detail is optional and must never break a turn
        return


def _claude_detail_input(block: dict):
    """The call as made: a shell command verbatim, otherwise the arguments."""
    tool_input = block.get("input") or {}
    if block.get("name") == "Bash" and isinstance(tool_input, dict) and tool_input.get("command"):
        return str(tool_input["command"])
    return tool_input


def _codex_detail(item: dict) -> tuple[str, str]:
    """(input, output) for a Codex command, file change, MCP call or search,
    from either `codex exec --json` or app-server item fields."""
    kind = item.get("type")
    if kind == "command_execution":
        cmd = item.get("command") or ""
        if isinstance(cmd, list):
            cmd = shlex.join(str(c) for c in cmd)
        cmd = str(cmd)
        if cmd.startswith("/bin/bash -lc "):
            rest = cmd[len("/bin/bash -lc "):]
            try:
                parts = shlex.split(rest)
                cmd = parts[0] if len(parts) == 1 else rest
            except ValueError:
                cmd = rest
        output = item.get("aggregatedOutput", item.get("aggregated_output")) or ""
        code = item.get("exitCode", item.get("exit_code"))
        if code not in (None, 0):
            output = f"{output}\n[exit code {code}]" if output else f"[exit code {code}]"
        return cmd, output
    if kind == "file_change":
        parts = []
        for change in item.get("changes") or []:
            if not isinstance(change, dict):
                continue
            ckind = change.get("kind")
            if isinstance(ckind, dict):
                ckind = ckind.get("type")
            head = f"{ckind or 'change'} {change.get('path') or ''}".strip()
            parts.append(head + ("\n" + str(change["diff"]) if change.get("diff") else ""))
        return "\n".join(parts), ""
    if kind == "mcp_tool_call":
        result = item.get("result")
        if isinstance(result, dict) and isinstance(result.get("content"), list):
            result = "\n".join(c.get("text") or "" for c in result["content"] if isinstance(c, dict)) \
                or result.get("structuredContent") or ""
        return item.get("arguments") or {}, result or ""
    if kind == "web_search":
        return str(item.get("query") or ""), ""
    if kind in ("imageView", "image_view"):
        return {"file_path": str(item.get("path") or "").removeprefix("file://")}, ""
    return "", ""


def _codex_failed(item: dict) -> bool:
    return (item.get("status") in ("failed", "declined", "cancelled", "aborted")
            or item.get("exitCode", item.get("exit_code")) not in (None, 0)
            or bool(item.get("error")))


def _agent_started(state: dict, on_progress, agent_id: str, description: str) -> None:
    """Announce a subagent once, whichever of its two signals arrives first."""
    agents = state.setdefault("agents", {})
    if not agent_id or agent_id in agents:
        return
    agents[agent_id] = "running"
    if on_progress:
        on_progress(Progress("agent_start", description or "subagent", agent=agent_id))


def _agent_finished(state: dict, on_progress, agent_id: str, report: str) -> None:
    agents = state.setdefault("agents", {})
    if agents.get(agent_id) != "running":
        return
    agents[agent_id] = "done"
    if on_progress:
        on_progress(Progress("agent_done", report or "", agent=agent_id))


def _handle_subagent_line(candidate: dict, state: dict, on_progress) -> None:
    """One event from inside a subagent: `parent_tool_use_id` names the Agent
    call that started it (verified against `claude -p` 2.1.339 on 9 Dec 2026).

    Until then these went through the main path. A subagent's narration was
    sent to Telegram as if the main session had said it, so a turn with two
    agents read as three sessions talking at once in one topic, and each
    subagent reply reset the turn's timing and overwrote the usage that
    /context reports. They are now their own kinds, and touch nothing else.
    """
    parent = candidate["parent_tool_use_id"]
    if candidate.get("type") == "user":
        # A subagent's tool coming back: its result, for a surface that shows
        # each call in full (since 11 Dec 2026; before, only the call's
        # one-line summary reached the subagent's card).
        if not on_progress:
            return
        pending = state.setdefault("agent_tools", {})
        for block in (candidate.get("message") or {}).get("content") or []:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            tid = block.get("tool_use_id") or ""
            pend = pending.pop(tid, None)
            if pend is None:
                continue
            failed = bool(block.get("is_error"))
            on_progress(Progress("agent_tool_done", "error" if failed else "ok", agent=parent, tool=tid))
            _emit_tool_detail(on_progress, tid, pend[0], state="error" if failed else "ok",
                              output=_result_text(block), ms=round((time.monotonic() - pend[1]) * 1000),
                              sensitive=state.get("detail_sensitive", {}).pop(tid, False), agent=parent)
        return
    if candidate.get("type") != "assistant":
        return
    _agent_started(state, on_progress, parent, candidate.get("task_description") or "")
    if not on_progress:
        return
    for block in (candidate.get("message") or {}).get("content") or []:
        if not isinstance(block, dict):
            continue
        if block.get("type") == "tool_use":
            tid = block.get("id") or None
            on_progress(Progress("agent_tool", _tool_summary(block), agent=parent, tool=tid))
            if tid:
                state.setdefault("agent_tools", {})[tid] = (block.get("name") or "tool", time.monotonic())
                if getattr(_private, "tool_detail", None) is not None:
                    detail_input = _claude_detail_input(block)
                    if _SENSITIVE_PATH.search(_detail_text(detail_input)):
                        state.setdefault("detail_sensitive", {})[tid] = True
                    _emit_tool_detail(on_progress, tid, block.get("name"), state="running",
                                      tool_input=detail_input, agent=parent)
        elif block.get("type") == "text" and _text_summary(block):
            on_progress(Progress("agent_text", _text_summary(block), agent=parent))


def _mark(state: dict, kind: str, name: str | None, since: float,
          detail: str | None = None) -> None:
    """Close one phase of the run at the current instant.

    `since` is when the phase began; everything is monotonic seconds, stored as
    integer milliseconds. Phases are appended in the order they close, which is
    also the order they happened, because a run is strictly sequential from the
    outside: think, call a tool, wait, think again.
    """
    now = time.monotonic()
    ms = int((now - since) * 1000)
    if ms < 0:
        ms = 0
    state.setdefault("phases", []).append(
        {"kind": kind, "name": name, "ms": ms, "detail": detail})
    state["mark"] = now


def _handle_stream_line(line: str, state: dict, on_progress,
                        active_key: str | None = None) -> None:
    """Parse one stream-json line, updating `state` in place, firing
    `on_progress` for a tool call, and (if `active_key` is registered)
    recording the same summary into `_active` so `current_progress()` can
    read it from a different thread -- shared by the live loop and (nothing
    else, now, but kept separate so the parsing logic has one home).

    It also times the run, because this function already sees every boundary
    that matters and adding a clock here costs nothing. The stream is strictly
    ordered -- `system/init`, then alternating `assistant` (the model finished
    thinking) and `user` carrying `tool_result` (a tool finished running) --
    which is verified against the real CLI rather than assumed. That ordering
    is the whole reason a timeline can be recovered from a single pass with no
    extra process and no extra tokens.
    """
    try:
        candidate = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return
    if not isinstance(candidate, dict):
        return
    kind_top = candidate.get("type")
    if state.get("commands") is not None:
        state["commands"].observe(candidate)
    mark = state.get("mark") or state.get("t0")

    if kind_top == "rate_limit_event":
        state["limit_rejected"] = (candidate.get("rate_limit_info") or {}).get("status") == "rejected"
        return

    if candidate.get("parent_tool_use_id") and kind_top in ("assistant", "user"):
        _handle_subagent_line(candidate, state, on_progress)
        return

    if kind_top == "system" and candidate.get("subtype") == "task_started":
        if candidate.get("task_type") == "local_bash":
            task = candidate.get("task_id") or candidate.get("tool_use_id")
            if task:
                state.setdefault("background_commands", {})[task] = candidate.get("description") or "Background command"
        if candidate.get("task_type") == "local_agent":
            _agent_started(state, on_progress, candidate.get("tool_use_id") or "",
                           candidate.get("description") or "")
        return

    if kind_top == "system" and candidate.get("subtype") == "task_notification":
        # A background agent's report. Monitors and Bash jobs send these too;
        # only an id announced as an agent is one.
        tid = candidate.get("tool_use_id") or ""
        status = candidate.get("status") or ""
        report = candidate.get("summary") or ""
        if status and status != "completed":
            report = f"{status}: {report}" if report else status
        task = candidate.get("task_id") or tid
        command = state.get("background_commands", {}).pop(task, None)
        # Every shell command is a task here, so its end alone is no news. It
        # woke the session only if the model had stopped and was waiting.
        if command and on_progress and state.get("asleep"):
            on_progress(Progress("wake", f"{status.capitalize() or 'Finished'}: {command[:140]}"))
        _agent_finished(state, on_progress, tid, report)
        return

    if kind_top == "system" and candidate.get("subtype") == "background_tasks_changed":
        # The CLI's own list of what is still running in the background (a
        # Bash or Agent call with run_in_background, a Monitor). Each change
        # carries the whole list, so the latest one is the truth. `_run_process`
        # reads it to tell a finished turn from a paused one: a `result` that
        # arrives while this is non-empty is not the answer yet.
        tasks = [t for t in candidate.get("tasks") or [] if isinstance(t, dict)]
        state["bg_tasks"] = [t.get("description") or t.get("task_id") or "task"
                             for t in tasks]
        # A Monitor is reported like any background Bash (`local_bash`); only
        # the Monitor call's own result names its task id. See `_watching`.
        state["bg_task_ids"] = [t.get("task_id") or "" for t in tasks]
        return

    if kind_top == "system" and candidate.get("subtype") == "thinking_tokens":
        # Claude Code emits this about once a second while the model thinks,
        # with a running estimate for the current request. Thinking blocks
        # arrive with no words, so this count is the only sign that a long
        # silence is work rather than a hang: on 1 Dec 2026 one request
        # thought for five and a half minutes (about 32,800 tokens) while the
        # Telegram header said "nothing new", and the user stopped the turn.
        n = candidate.get("estimated_tokens")
        if on_progress and isinstance(n, (int, float)) and not isinstance(n, bool):
            on_progress(Progress("thinking_tokens", str(int(n))))
        return

    if kind_top == "system" and candidate.get("subtype") == "init":
        if candidate.get('session_id') and on_progress:
            on_progress(Progress('session', candidate['session_id']))
        # Process launch through to the CLI being ready. The only phase that is
        # pure overhead: no model, no tool, nothing the prompt can shorten.
        if state.get("t0") is not None and not state.get("saw_init"):
            state["saw_init"] = True
            _mark(state, "startup", None, state["t0"])
        return

    if kind_top == "user":
        if candidate.get("isReplay") and state.get("unread_steers"):
            # The model has now read this injected message (see the read
            # loop in _run_process, which holds a result until it has).
            content = (candidate.get("message") or {}).get("content")
            said = content if isinstance(content, str) else "".join(
                b.get("text") or "" for b in content or []
                if isinstance(b, dict) and b.get("type") == "text")
            # Messages waiting together are read as one, so one replay can
            # hold several of them (Claude Code 2.1.358). Matching only a
            # replay equal to one message left two peer notes "unread" on
            # 29 Dec 2026, and a finished turn stayed open for nine minutes.
            left = []
            for text in state["unread_steers"]:
                if text.strip() in said:
                    said = said.replace(text.strip(), "", 1)
                else:
                    left.append(text)
            state["unread_steers"] = left
        # A tool result coming back. `--replay-user-messages` also echoes the
        # prompt itself as a `user` event, which carries no tool_result and so
        # closes nothing -- checked rather than assumed, because counting it
        # would attribute the model's first think to a tool.
        for block in (candidate.get("message") or {}).get("content") or []:
            if (isinstance(block, dict) and block.get("type") == "text"
                    and (block.get("text") or "").startswith(_STOP_HOOK_FEEDBACK)):
                # A Stop hook (tools/prose_hook.py) refused the reply the model
                # just wrote, and it is about to write it again. That draft is
                # not narration: a caller holding it as a possible answer must
                # drop it. On 13 Nov 2026 the bridge took the rewrite that
                # followed as proof the draft was narration and sent both.
                if on_progress:
                    on_progress(Progress("retract", block.get("text") or ""))
                continue
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            pend = state.setdefault("pending_tools", {}).pop(
                block.get("tool_use_id"), None)
            meta = candidate.get("tool_use_result")
            if not (isinstance(meta, dict) and meta.get("isAsync")):
                # A foreground agent's tool_result is its report. A background
                # one returns "async_launched" here and reports later through
                # `task_notification`.
                _agent_finished(state, on_progress, block.get("tool_use_id") or "",
                                _result_text(block))
            if pend and pend[0] == "Monitor":
                m = _MONITOR_STARTED.search(_result_text(block))
                if m:
                    state.setdefault("monitor_tasks", set()).add(m.group(1))
            if pend:
                _mark(state, "tool", pend[0], pend[1], pend[2])
                # Held is the hook's refusal, not a failure of the call. An app
                # that does not know the word shows it as done, never as failed.
                held = state.get("commands") is not None and state["commands"].was_held(block)
                done = "held" if held else "error" if block.get("is_error") else "ok"
                if on_progress:
                    on_progress(Progress("tool_done", "ok" if held else done,
                                         tool=block.get("tool_use_id")))
                _emit_tool_detail(on_progress, block.get("tool_use_id"), pend[0],
                                  state=done,
                                  output=_result_text(block),
                                  ms=round((time.monotonic() - pend[1]) * 1000),
                                  sensitive=state.get("detail_sensitive", {}).pop(
                                      block.get("tool_use_id"), False))
        return

    if kind_top == "result":
        # A resumed session first drains notifications left by the previous
        # process: a Monitor or background task that finished after that turn
        # closed. The CLI answers each with a `result` of its own before it
        # reads this run's prompt. Taken as the answer, it ended the read loop
        # at once (24 Oct 2026): steers were refused, no progress reached the
        # user, and the real turn ran unread for two and a half minutes until
        # /stop killed it. Until this run's own prompt has been answered, a
        # notification's result belongs to a turn that already ended.
        if ((candidate.get("origin") or {}).get("kind") == "task-notification"
                and state.get("held_payload") is None
                and not state.get("answered")):
            return
        state["answered"] = True
        state["payload"] = candidate
        _asleep(state, active_key, True)
        # Only if something actually elapsed. `result` normally lands in the
        # same millisecond as the final `assistant` event, which already closed
        # that think; the guard exists for a run that ends without one.
        if mark is not None and time.monotonic() - mark > 0.05:
            _mark(state, "model", None, mark)
        return

    if kind_top == "assistant":
        _asleep(state, active_key, False)
        message = candidate.get("message") or {}
        # Claude appends a synthetic zero-usage assistant error at quota.
        # Only an actual prompt can replace the last measured context size.
        usage = message.get("usage") or {}
        if any(usage.get(k) for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")):
            state["last_assistant_usage"] = usage
            _note_context(state, on_progress, _prompt_tokens(usage))
        # The model just finished a round trip. Everything since the previous
        # boundary was it thinking and generating.
        if mark is not None:
            _mark(state, "model", None, mark)
        state["round_trips"] = state.get("round_trips", 0) + 1
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "tool_use":
                summary = _tool_summary(block)
            elif kind == "text":
                summary = _text_summary(block)
                if not summary:
                    continue
            elif kind == "thinking":
                # Nearly always an empty body and a signature. When it does
                # carry words they are the model's, and on 23 Nov 2026 they
                # were its answer to a question the user sent mid-turn, which
                # reached nobody because this branch did not exist.
                summary = (block.get("thinking") or "").strip()
                if not summary:
                    continue
            else:
                continue
            if on_progress:
                on_progress(Progress({"tool_use": "tool", "thinking": "thinking"}.get(kind, "text"),
                                     summary,
                                     tool=block.get("id") if kind == "tool_use" else None))
            if kind == "tool_use" and block.get("name") in _AGENT_TOOLS:
                _agent_started(state, on_progress, block.get("id") or "",
                               (block.get("input") or {}).get("description") or "")
            if kind == "tool_use":
                state.setdefault("pending_tools", {})[block.get("id")] = (
                    block.get("name") or "tool", time.monotonic(), summary)
                if getattr(_private, "tool_detail", None) is not None:
                    detail_input = _claude_detail_input(block)
                    if _SENSITIVE_PATH.search(_detail_text(detail_input)):
                        state.setdefault("detail_sensitive", {})[block.get("id")] = True
                    _emit_tool_detail(on_progress, block.get("id"), block.get("name"),
                                      state="running", tool_input=detail_input)
            if kind == "tool_use" and active_key:
                # `current_progress` answers "what is it doing right now", so
                # it tracks the tool call rather than the commentary around it.
                with _active_lock:
                    entry = _active.get(active_key)
                    if entry is not None:
                        entry["progress"] = summary


# How `claude -p` stream-json reports a Stop hook that exited 2: a `user` event
# whose text block opens with this, verified against the CLI on 13 Nov 2026.
_STOP_HOOK_FEEDBACK = "Stop hook feedback:"

_MONITOR_STARTED = re.compile(r"Monitor started \(task ([A-Za-z0-9_-]+)")


def _result_text(block: dict) -> str:
    content = block.get("content")
    if isinstance(content, str):
        return content
    return " ".join(c.get("text") or "" for c in content or [] if isinstance(c, dict))


def _waiting_on_work(state: dict) -> bool:
    """Whether a `result` now is a pause for background work, not the answer.

    A Monitor does not count. It is a stream of notifications that can stay
    armed for up to an hour, not work the answer is waiting on, and a turn
    that has answered while only watchers remain is finished. On 4 Nov 2026 a
    `tail -F` watcher outlived the job it watched: the reply was written at
    1:01 PM, but the turn stayed open for sixteen minutes, and the user's next
    message at 1:07 PM was folded into it as a steer instead of starting a new
    turn. Work started with `run_in_background` still holds the result.
    """
    ids = state.get("bg_task_ids")
    if ids is None:
        return bool(state.get("bg_tasks"))
    watchers = state.get("monitor_tasks") or set()
    return any(i not in watchers for i in ids)


def _run_claude(prompt: str, *, model: str | None, effort: str | None, cwd: Path,
                timeout: int, idle_timeout: int,
                allowed_tools: list[str] | None, append_system_prompt: str | None,
                json_schema: dict | None, resume: str | None,
                permission_mode: str, add_dirs: list[str] | None,
                on_progress=None, cancel_key: str | None = None,
                submitted: list[str] | None = None,
                timing: dict | None = None, lean: bool = False,
                claude_account: str | None = None,
                claude_account_preference: dict | None = None,
                profile_args: list[str] | None = None,
               ) -> tuple[int, dict | None, int | None, str, str, bool]:
    staged, tmp = _stage_prompt(prompt, cwd)

    # stream-json instead of json for one reason: the final "result" event is
    # byte-for-byte the same payload either way (verified directly -- same
    # keys, same total_cost_usd, same usage -- so every existing call below
    # that reads `payload` keeps working unchanged), but stream-json *also*
    # emits one line per individual assistant message as the run happens, each
    # carrying that specific API call's own usage. The aggregate "result"
    # usage is a sum across every internal step of the run and answers "what
    # did this run cost" -- it cannot answer "how big is the conversation
    # right now", which is a different question `context_tokens` below exists
    # to answer. `--verbose` is not optional: the CLI refuses stream-json
    # under --print without it.
    #
    # --input-format stream-json (rather than the prompt on argv) is what
    # makes mid-turn steering possible: it's the only input mode that leaves
    # stdin open for more than one message. Tested directly against the real
    # CLI (2.1.263) before trusting it -- a second JSON line written to stdin
    # while a tool call is in flight is folded into the turn already running
    # (one `result` event, `turns > 1`), not queued as a separate turn.
    # --replay-user-messages echoes each injected message back on stdout for
    # confirmation; not consumed yet, but costs nothing to enable now.
    cmd = [config.engine_settings("claude").get("cmd") or "claude", "-p",
           "--input-format", "stream-json",
           "--output-format", "stream-json", "--verbose",
           "--replay-user-messages",
           "--permission-mode", permission_mode,
           # Nobody is at the terminal. Without this the run blocks forever on
           # anything that would have prompted.
           "--permission-prompts", "none"]

    if lean:
        # Still the signed-in CLI on its subscription: only the tools, settings,
        # servers and instructions a one-word reply has no use for are gone.
        cmd += ["--tools", "", "--strict-mcp-config", "--setting-sources", "",
                "--disable-slash-commands", "--no-session-persistence",
                "--system-prompt", "Reply with one word."]
    elif allowed_tools == []:
        # An empty list means none, as it does for Kiro. --allowedTools only
        # pre-approves, so leaving it out would hand the run every tool.
        cmd += ["--tools", "", "--strict-mcp-config", "--disable-slash-commands"]
    elif (agent_scope.get() or {}).get("readonly"):
        allowed_tools = [*(allowed_tools or ()), "WebSearch", "WebFetch"]
        cmd += ["--tools", "Read,Glob,Grep,WebSearch,WebFetch", "--strict-mcp-config", "--disable-slash-commands"]
        if config.get("engines.delegation.read_only_commands", True):
            # The one tool that runs anything, and only what lib/herald/look.py lists.
            from .look import TOOL  # noqa: PLC0415
            cmd += ["--mcp-config", json.dumps({"mcpServers": {"herald": {
                        "command": config.python(), "args": [str(config.ROOT / "tools" / "look_server.py")]}}})]
            allowed_tools.append("mcp__herald__" + TOOL)
    else:
        cmd += profile_args or []
        if not profile_args and cancel_key and _private_scratch() is None:
            # A worker's command can be moved to the background too.
            path = Path(config.HOME) / "run" / "claude-hold-settings.json"
            _write_settings(path, {"hooks": {"PreToolUse": [_hold_hook()]}})
            cmd += ["--settings", str(path)]
        if not native_agents():
            cmd += ["--disallowedTools", ",".join(_AGENT_TOOLS + ("Workflow",))]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if allowed_tools:
        cmd += ["--allowedTools", ",".join(allowed_tools)]
    if append_system_prompt:
        cmd += ["--append-system-prompt", append_system_prompt]
    if json_schema:
        cmd += ["--json-schema", json.dumps(json_schema)]
    if resume:
        cmd += ["--resume", resume]
    for d in add_dirs or []:
        cmd += ["--add-dir", d]

    def _write(proc, text: str) -> None:
        line = json.dumps({"type": "user",
                           "message": {"role": "user",
                                       "content": [{"type": "text", "text": text}]}})
        proc.stdin.write(line + "\n")
        proc.stdin.flush()

    def _finish(state: dict) -> tuple[dict | None, int | None]:
        last_assistant_usage = state.get("last_assistant_usage")
        context_tokens = None
        if last_assistant_usage:
            context_tokens = _prompt_tokens(last_assistant_usage)
        return state["payload"], context_tokens

    try:
        # Select only between turns. cswap's run mode keeps
        # other terminals' login intact and shares native transcript history.
        # Private sandboxes and untargeted lean probes keep their existing login.
        from . import claude_accounts
        account = None
        if claude_account is not None or claude_account_preference is not None or (claude_accounts.enabled() and _private_scratch() is None and not lean):
            try:
                if claude_account_preference is not None and not claude_accounts.enabled():
                    raise claude_accounts.AccountError('Claude account routing was disabled; enable it before using the selected account')
                if cmd[0] not in ("claude", shutil.which("claude")):
                    raise claude_accounts.AccountError("Claude account routing requires the standard claude command on PATH")
                # Existing conversations move only through the surface's
                # confirmation/timeout flow, never silently inside a launch.
                if claude_account is not None:
                    if not lean or resume or _private_scratch() is not None or not claude_accounts.enabled():
                        raise claude_accounts.AccountError("An explicit Claude probe account requires a non-private, fresh lean call and enabled account routing")
                    matches = [row for row in claude_accounts.accounts() if row.get("email") == claude_account]
                    if len(matches) != 1 or claude_accounts.pressure(matches[0], model) is None:
                        raise claude_accounts.AccountError("The Claude probe account is missing, ambiguous or has no verified capacity reading")
                    account = matches[0]
                    five = (account.get("usage") or {}).get("fiveHour") or {}
                    limit = float(config.get("usage.anchors.weekly_limit_percent", 90))
                    if (five.get("pct") != 0 or five.get("resetsAt")
                            or any(float(w["pct"]) >= limit for key, w in claude_accounts.windows(account, model)
                                   if key != "fiveHour")):
                        raise claude_accounts.AccountError("The Claude anchor account is no longer idle or has reached its weekly guard")
                else:
                    account = (claude_accounts.select(resume, model, preferred=claude_account_preference)
                               if claude_account_preference is not None else claude_accounts.select(resume, model))
                # Email is stable across cswap slot renumbering. Refuse
                # ambiguous identities rather than accidentally charge another.
                email = account["email"]
                cmd = [config.get("engines.claude.accounts.cmd", "cswap"),
                       "run", email, "--share-history", "--", *cmd[1:]]
                downstream = on_progress

                def account_progress(progress):
                    if progress.kind == "session" and not lean:
                        # Save before the bridge checkpoints the native ID,
                        # so interrupted work resumes under its original login.
                        claude_accounts.bind(progress.text, account)
                    if downstream:
                        return downstream(progress)

                on_progress = account_progress
            except (claude_accounts.AccountError, OSError, ValueError, KeyError) as exc:
                return (1, {"is_error": True, "result": str(exc), "session_id": resume},
                        None, "", "", False)
        with capacity.chat_load(account, agent_scope.get()):
            return _run_process("claude", cmd, staged, write=_write, steerable=True,
                                handler=_handle_stream_line, finish=_finish,
                                cwd=cwd, timeout=timeout, idle_timeout=idle_timeout,
                                on_progress=on_progress, cancel_key=cancel_key,
                                submitted=submitted, timing=timing)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)


def _handle_kiro_line(line, state, on_progress, cancel_key=None):
    """Read native V3 ACP events, retaining only a confirmed final result."""
    try:
        event = json.loads(line)
    except ValueError:
        return
    if not isinstance(event, dict):
        return
    params = event.get("data") or event.get("params") or {}
    session = event.get("session_id") or event.get("sessionId") or params.get("sessionId")
    if session:
        if state.get('session_id') != session and on_progress:
            on_progress(Progress('session', session))
        state["session_id"] = session
        if state.get("t0") is not None and not state.get("saw_init"):
            state["saw_init"] = True
            _mark(state, "startup", None, state["t0"])
    update = params.get("update") or event.get("update") or event
    kind = update.get("sessionUpdate") or update.get("type")
    if kind == "config_option_update":
        for option in update.get("configOptions", []):
            if option.get("id") in ("model", "effortLevel"):
                state["kiro_" + option["id"]] = option.get("currentValue")
    meta = (update.get("_meta") or {}).get("kiro") or {}
    if meta.get("kind") == "turn_completion" and not meta.get("replay"):
        credits = [r["usage"] for r in meta.get("promptTurnSummaries", [])
                   if r.get("unit") == "credit" and isinstance(r.get("usage"), (int, float))]
        if credits:
            key = meta.get("executionId") or meta.get("turnId") or state.get("kiro_turn_id") or "turn"
            state.setdefault("credit_receipts", {})[key] = sum(credits)
            state["credits_used"] = sum(state["credit_receipts"].values())
    if meta.get("kind") == "context_usage":
        percentage = (meta.get("contextUsage") or {}).get("usagePercentage")
        if isinstance(percentage, (int, float)):
            state["context_percent"] = percentage
    if kind == "session_info_update" and ((update.get("_meta") or {}).get("kiro") or {}).get("turnStart"):
        if not state.get("kiro_live_started"):
            state.pop("credit_receipts", None)
            state.pop("credits_used", None)
            state["kiro_live_started"] = True
        state["kiro_turn_id"] = meta.get("executionId") or meta.get("turnId")
        state["round_trips"] = state.get("round_trips", 0) + 1
        for key, expected in (("model", state.get("expected_model")),
                              ("effortLevel", state.get("expected_effort"))):
            if expected and state.get("kiro_" + key) != expected:
                state["abort"] = True
                state["payload"] = {"is_error": True, "result": "Kiro did not confirm requested " + key,
                                    "session_id": state.get("session_id")}
    if kind == "agent_message_chunk":
        content = update.get("content") or {}
        if content.get("type") == "text":
            state["last_text"] = state.get("last_text", "") + content.get("text", "")
    elif kind in ("tool_call", "tool_call_update"):
        tool_id = update.get("toolCallId")
        title = update.get("title") or update.get("kind") or "Kiro tool"
        pending = state.setdefault("pending_tools", {})
        if kind == "tool_call":
            if state.get("mark") is not None:
                _mark(state, "model", None, state["mark"])
            pending[tool_id] = (time.monotonic(), title)
            if cancel_key:
                with _active_lock:
                    if entry := _active.get(cancel_key):
                        entry["progress"] = title
        elif update.get("status") in ("completed", "failed") and tool_id in pending:
            since, title = pending.pop(tool_id)
            _mark(state, "tool", title, since)
        if kind == "tool_call" and state.get("last_text"):
            if on_progress:
                on_progress(Progress("text", state["last_text"]))
            state["last_text"] = ""
        if on_progress and (kind == "tool_call" or update.get("status") == "failed"):
            on_progress(Progress("tool", update.get("title") or update.get("kind") or "Kiro tool"))
    result = event.get("result")
    if event.get("type") == "runFinished":
        if state.get("mark") is not None:
            _mark(state, "model", None, state["mark"])
        state["payload"] = {"type": "result", "session_id": state.get("session_id"),
            "result": params.get("finalText") or state.get("last_text", ""),
            "is_error": params.get("status") != "success" or params.get("stopReason") != "end_turn"}
        state["payload"]["credits_used"] = state.get("credits_used")
    if isinstance(result, dict) and result.get("stopReason"):
        state["payload"] = {"type": "result", "session_id": state.get("session_id"),
            "result": state.get("last_text", ""),
            "is_error": result["stopReason"] != "end_turn"}
    if event.get("error"):
        state["abort"] = True
        state["payload"] = {"type": "result", "session_id": state.get("session_id"),
            "result": str(event["error"]), "is_error": True}


def _run_kiro(prompt, *, model, effort, cwd, timeout, idle_timeout, resume,
              append_system_prompt, json_schema, allowed_tools, permission_mode,
              on_progress=None, cancel_key=None, timing=None, lean=False):
    from . import kiro
    # An unsupported per-tool restriction must never silently grant everything.
    tool_map = {"Bash": ("execute_bash",), "Read": ("read_file", "list_directory"),
                "Glob": ("file_search",), "Grep": ("grep_search",),
                "Write": ("fs_write", "fs_append"), "Edit": ("str_replace",)}
    if allowed_tools and any(tool not in tool_map for tool in allowed_tools):
        raise ValueError("Unsupported tool restriction for Kiro")
    native_tools = [native for tool in allowed_tools for native in tool_map[tool]] if allowed_tools is not None else None
    if effort and effort not in ("none", "low", "medium", "high", "xhigh", "max"):
        raise ValueError("Kiro does not support effort " + effort)
    name = kiro.profile(lean=lean, read_only=permission_mode == "plan", no_tools=allowed_tools == [], allowed_tools=native_tools)
    kiro.verify_workspace(name, cwd)
    # A normal turn needs availability/context only. Do not add an ACP
    # metadata session to the critical path just to populate the UI picker.
    catalog = available_models("kiro", include_efforts=False)
    selected = next((row for row in catalog if row["model"] == model), None)
    if model and selected is None:
        raise RuntimeError("Requested Kiro model is unavailable; no run started")
    window = (selected or {}).get("context_window")
    cmd = [config.engine_settings("kiro").get("cmd") or "kiro-cli", "chat", "--v3",
           "--mode", "default", "--agent", name, "--trust-workspace",
           "--no-interactive", "--output-format", "stream-json", "--trust-all-tools"]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", effort]
    if resume:
        cmd += ["--resume-id", resume]
    if append_system_prompt:
        prompt = append_system_prompt + "\n\n" + prompt
    if json_schema:
        prompt += "\n\nReturn only JSON matching this schema:\n" + json.dumps(json_schema)

    def write(proc, text):
        proc.stdin.write(text)
        proc.stdin.close()

    observed = {}

    def finish(state):
        payload = state.get("payload")
        if payload:
            payload["credits_used"] = state.get("credits_used")
        if payload and json_schema and not payload.get("is_error"):
            try:
                payload["structured_output"] = json.loads(payload["result"])
            except ValueError:
                payload.update(is_error=True, result="Kiro returned invalid structured JSON")
        if payload:
            payload["context_window"] = window
        percent = state.get("context_percent")
        return payload, int(window * percent / 100) if window and percent is not None else None

    def handle(line, state, progress, key):
        state["expected_model"], state["expected_effort"] = model, effort
        _handle_kiro_line(line, state, progress, key)
        if window and state.get("context_percent") is not None:
            _note_context(state, progress, int(window * state["context_percent"] / 100), window)
        observed.update(session_id=state.get("session_id"), credits=state.get("credits_used"),
                        turn_ids=list(state.get("credit_receipts", {})))

    try:
        return _run_process("kiro", cmd, prompt, write=write, steerable=False,
            handler=handle, finish=finish, cwd=cwd, timeout=timeout,
            idle_timeout=idle_timeout, on_progress=on_progress, cancel_key=cancel_key, timing=timing)
    finally:
        if timing is not None:
            timing["kiro_usage"] = observed


def _toml_string(text: str) -> str:
    """`text` as a TOML basic string, for `codex -c key="..."`.

    JSON's string grammar is a subset of TOML's basic-string grammar -- the
    same backslash escapes, control characters as \\uXXXX, and json.dumps
    never emits the one escape (\\/) TOML lacks -- so this is json.dumps by
    another name. Named so the intent is visible at the call site.
    """
    return json.dumps(text)


def _strict_schema(schema):
    """`schema` rewritten to what OpenAI's structured output insists on.

    Codex passes `--output-schema` to the Responses API in strict mode, which
    rejects any object without `additionalProperties: false` and any object
    whose `required` does not list every property (verified against the real
    CLI, 0.153.4: a schema shaped the way `cycles/dawn.py` writes it comes
    back as an `invalid_json_schema` 400). Claude accepts the looser form and
    is stricter the other way -- `additionalProperties` is not wanted there.

    So the cycles keep writing one schema in the Anthropic dialect, and this
    derives the OpenAI one: every object closed, every property required, and
    the properties that were *optional* made nullable so the model can still
    leave them out by answering null. `Result.json()` callers already treat
    a missing key and None alike (`payload.get("questions") or []`), which is
    what makes that substitution safe.
    """
    if isinstance(schema, list):
        return [_strict_schema(s) for s in schema]
    if not isinstance(schema, dict):
        return schema
    out = {k: _strict_schema(v) for k, v in schema.items()}
    if out.get("type") == "object" or "properties" in out:
        props = out.get("properties") or {}
        was_required = set(out.get("required") or [])
        for name, prop in props.items():
            if name not in was_required and isinstance(prop, dict):
                props[name] = _nullable(prop)
        out["properties"] = props
        out["required"] = list(props.keys())
        out["additionalProperties"] = False
    return out


def _nullable(prop: dict) -> dict:
    """One property schema, widened to also accept null."""
    prop = dict(prop)
    t = prop.get("type")
    if isinstance(t, str) and t != "null":
        prop["type"] = [t, "null"]
    elif isinstance(t, list) and "null" not in t:
        prop["type"] = [*t, "null"]
    if "enum" in prop and None not in prop["enum"]:
        prop["enum"] = [*prop["enum"], None]
    return prop


def _codex_item_summary(item: dict) -> tuple[str, str]:
    """(tool name, one-line summary) for a Codex stream item, in the same
    shape `_tool_summary` gives a Claude tool_use block, so the progress
    display and the run_phases table read the same for both engines."""
    kind = item.get("type") or "tool"
    if kind == "command_execution":
        cmd = str(item.get("command") or "")
        # Codex wraps every command as `/bin/bash -lc '<cmd>'`; the wrapper
        # is noise in a progress line.
        if cmd.startswith("/bin/bash -lc "):
            cmd = cmd[len("/bin/bash -lc "):].strip("'")
        name, val = "Bash", cmd
    elif kind == "file_change":
        paths = [c.get("path", "") for c in item.get("changes") or []
                 if isinstance(c, dict)]
        name, val = "Edit", ", ".join(p for p in paths if p)
    elif kind == "mcp_tool_call":
        name = f"mcp__{item.get('server', '')}__{item.get('tool', '')}"
        val = json.dumps(item.get("arguments") or {}) if item.get("arguments") else ""
    elif kind == "web_search":
        name, val = "WebSearch", str(item.get("query") or "")
    elif kind in ("imageView", "image_view"):
        name, val = "imageView", str(item.get("path") or "").rpartition("/")[2]
    else:
        name, val = kind, ""
    if len(val) > 60:
        val = val[:57] + "..."
    return name, f"{name}: {val}" if val else name


def _handle_codex_line(line: str, state: dict, on_progress,
                       active_key: str | None = None) -> None:
    """Parse one line of `codex exec --json`, the way `_handle_stream_line`
    parses `claude -p --output-format stream-json`, into the same `state`.

    The stream (verified against codex-cli 0.153.4, not taken from the docs
    alone) is: `thread.started` carrying the thread id, `turn.started`, then
    items -- `item.started`/`item.completed` pairs for a command, file change,
    MCP call or web search, and lone `item.completed` events for the model's
    own text (`agent_message`, `reasoning`) -- and finally `turn.completed`
    with the turn's usage, or `turn.failed` with an error. A bare `error`
    event may precede `turn.failed`.

    The final payload is synthesised in the *Claude* result shape (`result`,
    `session_id`, `is_error`, `usage`, `num_turns`) so `think()` handles one
    shape. Two honest gaps: Codex reports no dollar cost, and its usage is a
    sum over the turn, so `context_tokens` -- the size of the last prompt --
    cannot be recovered from it and stays None.
    """
    try:
        candidate = json.loads(line)
    except (json.JSONDecodeError, ValueError):
        return
    if not isinstance(candidate, dict):
        return
    kind_top = candidate.get("type")
    mark = state.get("mark") or state.get("t0")

    if candidate.get("parent_tool_use_id") and kind_top in ("assistant", "user"):
        _handle_subagent_line(candidate, state, on_progress)
        return

    if kind_top == "system" and candidate.get("subtype") == "task_started":
        if candidate.get("task_type") == "local_agent":
            _agent_started(state, on_progress, candidate.get("tool_use_id") or "",
                           candidate.get("description") or "")
        return

    if kind_top == "system" and candidate.get("subtype") == "task_notification":
        # A background agent's report. Monitors and Bash jobs send these too;
        # only an id announced as an agent is one.
        tid = candidate.get("tool_use_id") or ""
        status = candidate.get("status") or ""
        report = candidate.get("summary") or ""
        if status and status != "completed":
            report = f"{status}: {report}" if report else status
        _agent_finished(state, on_progress, tid, report)
        return

    if kind_top == "thread.started":
        state["session_id"] = candidate.get("thread_id")
        if state['session_id'] and on_progress:
            on_progress(Progress('session', state['session_id']))
        if state.get("t0") is not None and not state.get("saw_init"):
            state["saw_init"] = True
            _mark(state, "startup", None, state["t0"])
        return

    if kind_top in ("item.started", "item.completed"):
        item = candidate.get("item") or {}
        item_id = item.get("id")
        pending = state.setdefault("pending_tools", {})
        if kind_top == "item.completed" and item_id in pending:
            pend = pending.pop(item_id)
            _mark(state, "tool", pend[0], pend[1], pend[2])
            if on_progress:
                failed = _codex_failed(item)
                on_progress(Progress("tool_done", "error" if failed else "ok", tool=item_id))
            if getattr(_private, "tool_detail", None) is not None:
                _, output = _codex_detail(item)
                error = item.get("error")
                if isinstance(error, dict):
                    error = error.get("message") or json.dumps(error)
                if error and not output:
                    output = str(error)
                duration = item.get("durationMs", item.get("duration_ms"))
                if not isinstance(duration, (int, float)) or isinstance(duration, bool):
                    duration = round((time.monotonic() - pend[1]) * 1000)
                _emit_tool_detail(on_progress, item_id, pend[0],
                                  state="error" if _codex_failed(item) else "ok",
                                  output=output, ms=duration,
                                  sensitive=state.get("detail_sensitive", {}).pop(item_id, False))
            return
        if item.get("type") == "error":
            # The CLI talking, not the model: "hook trust bypassed", "hooks
            # config failed to parse". Kept for the error message, and not
            # counted as a round trip, because no model call produced it.
            state.setdefault("notices", []).append(item.get("message") or "")
            return
        # Anything else arriving is the model having finished a stretch of
        # thinking: a tool it is about to run, or text it wrote. A round trip
        # is counted per stretch rather than per item, because one reply can
        # carry a message and a command from the same model call.
        if mark is not None and time.monotonic() - mark > 0.05:
            _mark(state, "model", None, mark)
            state["round_trips"] = state.get("round_trips", 0) + 1
        item_kind = item.get("type")
        if item_kind == "todo_list":
            steps = [{"text": str(i.get("text") or ""), "state": "completed" if i.get("completed") else "pending"}
                     for i in item.get("items") or [] if isinstance(i, dict)]
            if on_progress and steps:
                on_progress(Progress("plan", json.dumps(steps, ensure_ascii=False)))
            return
        if item_kind in ("agent_message", "reasoning"):
            text = (item.get("text") or "").strip()
            if item_kind == "agent_message":
                state["last_text"] = item.get("text") or ""
            if text and on_progress:
                on_progress(Progress("reasoning" if item_kind == "reasoning" else "text", text))
            return
        if kind_top == "item.started":
            name, summary = _codex_item_summary(item)
            if on_progress:
                on_progress(Progress("tool", summary, tool=item_id))
            pending[item_id] = (name, time.monotonic(), summary)
            if getattr(_private, "tool_detail", None) is not None:
                detail_input, _ = _codex_detail(item)
                if _SENSITIVE_PATH.search(_detail_text(detail_input)):
                    state.setdefault("detail_sensitive", {})[item_id] = True
                _emit_tool_detail(on_progress, item_id, name, state="running",
                                  tool_input=detail_input)
            if active_key:
                with _active_lock:
                    entry = _active.get(active_key)
                    if entry is not None:
                        entry["progress"] = summary
        return

    if kind_top == "error":
        state["error"] = candidate.get("message") or "error"
        return

    if kind_top in ("turn.completed", "turn.failed"):
        if mark is not None and time.monotonic() - mark > 0.05:
            _mark(state, "model", None, mark)
        usage = candidate.get("usage") or {}
        failed = kind_top == "turn.failed"
        error = (candidate.get("error") or {}).get("message") or state.get("error")
        state["payload"] = {
            "type": "result",
            "is_error": failed,
            "result": error if failed else (state.get("last_text") or ""),
            "session_id": state.get("session_id"),
            "usage": {"input_tokens": usage.get("input_tokens"),
                      "output_tokens": usage.get("output_tokens"),
                      "cache_read_input_tokens": usage.get("cached_input_tokens"),
                      "cache_creation_input_tokens": usage.get("cache_write_input_tokens")},
            "num_turns": state.get("round_trips") or None,
        }
        return


def native_agents() -> bool:
    """Whether an engine may start its own subagents. Only when Herald's
    workers are off: those are the one way to delegate (24 Dec 2026), because
    Herald can show, message, resume and account for them on every engine."""
    return not config.get("engines.delegation.enabled", True)


def _codex_agent_args() -> list[str]:
    """Apply the same native worker rules to each login and transport."""
    if not native_agents():
        # Turning off the multi_agent features leaves spawn_agent in place on
        # 0.177.1; this setting removes every collaboration tool.
        return ["-c", "agents.enabled=false"]
    args = []
    for key in ("default_subagent_model", "default_subagent_reasoning_effort"):
        value = config.get(f"engines.codex.{key}")
        if value:
            args.extend(["-c", f"agents.{key}=" + _toml_string(value)])
    return args


def _run_codex(prompt: str, *, model: str | None, effort: str | None, cwd: Path,
               timeout: int, idle_timeout: int,
               append_system_prompt: str | None, json_schema: dict | None,
               resume: str | None, permission_mode: str,
               add_dirs: list[str] | None,
               on_progress=None, cancel_key: str | None = None,
               submitted: list[str] | None = None,
               timing: dict | None = None, lean: bool = False,
              ) -> tuple[int, dict | None, int | None, str, str, bool]:
    """`codex exec`, shaped to match `_run_claude` from the outside.

    What could not be made identical, so a caller knows what it is getting:

    - **No `allowed_tools`.** Codex has no per-tool allowlist; what it may do
      is the sandbox and approval policy (`engines.codex.sandbox`,
      `engines.codex.approval_policy`), plus the same guard hook Claude runs
      (`.codex/hooks.json`, written by `herald ext sync` from the same source
      as `.claude/settings.json`). `permission_mode="plan"` is honoured as a
      read-only sandbox; every other mode means the configured one.
    - **No steering.** The prompt goes in on stdin and stdin closes.
    - **No cost, no context size.** See `_handle_codex_line`.
    - **Instructions.** Codex reads `AGENTS.md`, not `CLAUDE.md`, so
      `project_doc_fallback_filenames` is set to pick up the constitution
      Herald already generates; `append_system_prompt` becomes
      `developer_instructions`, which is what the docs offer in place of a
      system-prompt flag. Skills come from `.agents/skills/`, which
      `herald ext sync` keeps equal to `.claude/skills/`.
    - **Hook trust.** Codex will not run a hook it has not been asked to
      trust interactively. `--dangerously-bypass-hook-trust` runs the ones
      in the generated file without that ceremony; they are Herald's own
      guard and the enabled extensions' hooks, the same set Claude runs, and
      a guard that silently does not run is the worse outcome.
    """
    sub = ["exec"]
    # --add-dir belongs to exec, not its resume subcommand. Putting it
    # after resume makes clap reject every continuing Telegram turn.
    for d in add_dirs or []:
        sub += ["--add-dir", d]
    if resume:
        sub += ["resume", resume]
    cmd = ["codex", *sub, "--json",
           # Nobody is at the terminal; a git check or a trust prompt would
           # block a cycle forever.
           "--skip-git-repo-check",
           "--dangerously-bypass-hook-trust",
           # The native 32 KiB limit cut off the personal constitution. This
           # only raises the read ceiling; keep actual instructions compact.
           "-c", "project_doc_max_bytes=65536",
           "-c", "project_doc_fallback_filenames=" + json.dumps(["CLAUDE.md"])]
    cmd += _codex_agent_args()
    if lean:
        cmd += ["--ephemeral", "-c", "project_doc_max_bytes=0"]
    elif not resume and (scratch := _private_scratch()) and scratch.name.startswith("once-"):
        # A one-shot private prompt never resumes. Avoid opening a persistent
        # thread store on the read-only filesystem. Topics still use RAM state.
        cmd.append("--ephemeral")
    if permission_mode == "plan":
        cmd += ["-c", 'sandbox_mode="read-only"']
    else:
        cmd += ["-c", "sandbox_mode=" + _toml_string(
                    config.get("engines.codex.sandbox", "danger-full-access")),
                "-c", "approval_policy=" + _toml_string(
                    config.get("engines.codex.approval_policy", "never"))]
    if model:
        cmd += ["-m", model]
    if effort:
        cmd += ["-c", "model_reasoning_effort=" + _toml_string(effort)]
    if append_system_prompt:
        cmd += ["-c", "developer_instructions=" + _toml_string(append_system_prompt)]

    schema_file = None
    if json_schema:
        folder = _private_scratch() or config.RAW
        folder.mkdir(parents=True, exist_ok=True)
        fh = tempfile.NamedTemporaryFile("w", suffix=".schema.json", dir=folder,
                                         delete=False, encoding="utf-8")
        json.dump(_strict_schema(json_schema), fh)
        fh.close()
        schema_file = Path(fh.name)
        cmd += ["--output-schema", str(schema_file)]
    # The prompt itself: "-" reads it from stdin, which has no argv limit and
    # keeps a long snapshot out of `ps`.
    cmd.append("-")

    def _write(proc, text: str) -> None:
        proc.stdin.write(text)
        proc.stdin.flush()
        proc.stdin.close()

    def _finish(state: dict) -> tuple[dict | None, int | None]:
        payload = state.get("payload")
        if payload is None and state.get("error"):
            # Died after an `error` event without ever reaching turn.failed.
            payload = {"type": "result", "is_error": True,
                       "result": state["error"],
                       "session_id": state.get("session_id")}
        if payload and json_schema and not payload.get("is_error"):
            try:
                payload["structured_output"] = json.loads(payload.get("result") or "")
            except (json.JSONDecodeError, ValueError):
                pass
        return payload, None

    try:
        return _run_process("codex", cmd, prompt, write=_write, steerable=False,
                            handler=_handle_codex_line, finish=_finish,
                            cwd=cwd, timeout=timeout, idle_timeout=idle_timeout,
                            on_progress=on_progress, cancel_key=cancel_key,
                            submitted=submitted, timing=timing)
    finally:
        if schema_file is not None:
            schema_file.unlink(missing_ok=True)


def _run_codex_app_server(prompt: str, *, audio_paths=(), model: str | None, effort: str | None, cwd: Path,
                          timeout: int, idle_timeout: int,
                          append_system_prompt: str | None, json_schema: dict | None,
                          resume: str | None, permission_mode: str,
                          add_dirs: list[str] | None, on_progress=None,
                          cancel_key: str | None = None, submitted: list[str] | None = None,
                          timing: dict | None = None) -> tuple:
    """One local first-party app-server per invocation, resuming persisted threads.

    Only Telegram opts in. No socket listener, token handling or SDK is needed.
    Requests and notifications share a reader queue so buffered stdout lines
    cannot stall behind select(). Accepted follow-ups are never discarded at
    a turn boundary: a rejected late steer starts a subsequent turn on the
    same thread. Transport failures are reported, never replayed blindly.
    """
    overrides = {"project_doc_fallback_filenames": ["CLAUDE.md"],
                 "project_doc_max_bytes": 65536,
                 "sandbox_mode": "read-only" if permission_mode == "plan" else
                                 config.get("engines.codex.sandbox", "danger-full-access"),
                 "approval_policy": "never" if permission_mode == "plan" else
                                    config.get("engines.codex.approval_policy", "never")}
    if add_dirs:
        overrides["sandbox_workspace_write.writable_roots"] = add_dirs
    if model:
        overrides["model"] = model
    if effort:
        overrides["model_reasoning_effort"] = effort
    if append_system_prompt:
        overrides["developer_instructions"] = append_system_prompt
    cmd = [config.engine_settings("codex").get("cmd") or "codex", "--dangerously-bypass-hook-trust", "app-server", "--listen", "stdio://"]
    cmd += _codex_agent_args()
    for key, value in overrides.items():
        cmd += ["-c", key + "=" + json.dumps(value)]
    state = {"payload": None, "t0": time.monotonic(), "mark": None, "saw_init": False,
             "phases": [], "pending_tools": {}, "round_trips": 0}
    events, steers = queue.Queue(), queue.Queue()
    cancelled = threading.Event()
    out, err, deferred, requests = [], [], [], {}
    proc = None
    readers = []
    thread_id, turn_id, completed = resume, None, False
    next_id, interrupted_at = 0, None
    usage, previous_usage, context_tokens, context_window = {}, None, None, None
    noted: dict = {}
    debug_trace = getattr(_private, "debug_trace", None)
    code = 1

    def active(accepting: bool) -> None:
        if cancel_key:
            with _active_lock:
                entry = _active.get(cancel_key)
                if entry and entry["proc"] is proc:
                    entry["accepting_steers"] = accepting and not cancelled.is_set()

    def send(value: dict) -> None:
        trace = getattr(_private, "debug_trace", None)
        if trace:
            trace.emit("stdin", value)
        proc.stdin.write(json.dumps(value) + "\n")
        proc.stdin.flush()

    def request(method: str, params: dict, texts: list[str] | None = None) -> None:
        nonlocal next_id
        next_id += 1
        requests[next_id] = (method, texts)
        send({"id": next_id, "method": method, "params": params})

    def start_turn(texts: list[str], audio=()) -> None:
        nonlocal completed, turn_id
        completed, turn_id = False, None
        state["payload"], state["last_text"] = None, ""
        params = {"threadId": thread_id, "input": [{"type": "text", "text": t} for t in texts]}
        params["input"].extend({"type": "localAudio", "path": str(path)} for path in audio)
        if model:
            params["model"] = model
        if effort:
            params["effort"] = effort
        if json_schema:
            params["outputSchema"] = _strict_schema(json_schema)
        request("turn/start", params, texts)

    def fail(message: str) -> None:
        nonlocal completed
        active(False)
        state["payload"] = {"is_error": True, "result": message, "session_id": thread_id}
        completed = True

    def feed(kind: str, **fields) -> None:
        _handle_codex_line(json.dumps({"type": kind, **fields}), state, on_progress, cancel_key)

    try:
        proc = _spawn("codex", cmd, cwd=str(cwd), stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                      bufsize=1, start_new_session=True)
        if cancel_key:
            with _active_lock:
                _active[cancel_key] = {"proc": proc, "cancelled": cancelled, "steer_queue": steers,
                    "accepting_steers": False, "progress": "", "process_group": True,
                    "protocol_cancel": True}

        def read_stdout() -> None:
            try:
                for line in proc.stdout:
                    trace = debug_trace
                    if trace:
                        trace.emit("stdout", line)
                    events.put(line)
            finally:
                events.put(None)

        def read_stderr() -> None:
            for line in proc.stderr:
                if debug_trace:
                    debug_trace.emit("stderr", line)
                err.append(line)

        for read in (read_stdout, read_stderr):
            reader = threading.Thread(target=read, daemon=True)
            reader.start()
            readers.append(reader)
        request("initialize", {"clientInfo": {"name": "herald", "version": "1"}})
        hard = time.monotonic() + timeout if timeout else float("inf")
        idle = time.monotonic() + idle_timeout
        while True:
            now = time.monotonic()
            if cancelled.is_set() and interrupted_at is None:
                active(False)
                interrupted_at = now
                if thread_id and turn_id and not completed:
                    request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
                else:
                    break
            if interrupted_at is not None and now - interrupted_at >= 5:
                break
            if now >= hard or now >= idle:
                fail("Codex app-server " + (f"hit its {timeout}s ceiling" if now >= hard else
                                            f"went silent for {idle_timeout}s"))
                break
            while not steers.empty():
                text = steers.get_nowait()
                if completed or cancelled.is_set():
                    deferred.append(text)
                else:
                    request("turn/steer", {"threadId": thread_id, "expectedTurnId": turn_id,
                            "input": [{"type": "text", "text": text}]}, [text])
            if completed and not any(method == "turn/steer" for method, texts in requests.values()):
                if deferred and not state["payload"].get("is_error") and not cancelled.is_set():
                    _offer_interim(state, on_progress)
                    texts, deferred = deferred, []
                    start_turn(texts)
                else:
                    code = 0 if not state["payload"].get("is_error") else 1
                    break
            try:
                line = events.get(timeout=.1)
            except queue.Empty:
                continue
            if line is None:
                fail("Codex app-server disconnected before confirming completion")
                break
            idle = time.monotonic() + idle_timeout
            out.append(line)
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            method, params = event.get("method"), event.get("params") or {}
            if method and "id" in event:
                # An unattended surface never approves a server request.
                if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
                    send({"id": event["id"], "result": {"decision": "decline"}})
                else:
                    send({"id": event["id"], "error": {"code": -32601,
                          "message": "Interactive input unavailable here; ask the user in your reply."}})
                continue
            if "id" in event:
                pending = requests.pop(event["id"], None)
                if not pending:
                    continue
                operation, texts = pending
                if "error" in event:
                    if operation == "turn/steer":
                        deferred.extend(texts or [])
                    elif operation != "turn/interrupt":
                        fail((event["error"] or {}).get("message") or f"{operation} failed")
                    continue
                result = event.get("result") or {}
                if operation == "initialize":
                    send({"method": "initialized"})
                    opts = {"cwd": str(cwd), "sandbox": overrides["sandbox_mode"],
                            "approvalPolicy": overrides["approval_policy"]}
                    if model:
                        opts["model"] = model
                    if append_system_prompt:
                        opts["developerInstructions"] = append_system_prompt
                    if resume:
                        opts.update(threadId=resume, excludeTurns=True)
                    request("thread/resume" if resume else "thread/start", opts)
                elif operation in ("thread/start", "thread/resume"):
                    thread_id = (result.get("thread") or {}).get("id")
                    if not thread_id:
                        fail("Codex app-server did not return a thread ID")
                        continue
                    feed("thread.started", thread_id=thread_id)
                    start_turn([prompt], audio_paths)
                elif operation == "turn/start":
                    turn_id = (result.get("turn") or {}).get("id") or turn_id
                    if submitted is not None:
                        submitted.extend(texts or [])
                    if not completed:
                        active(True)
                elif operation == "turn/steer" and submitted is not None:
                    submitted.extend(texts or [])
                continue
            if params.get("threadId") and params["threadId"] != thread_id:
                continue
            if method == "turn/started":
                turn_id = (params.get("turn") or {}).get("id")
                active(True)
            elif method == "thread/tokenUsage/updated" and params.get("turnId") == turn_id:
                tokens = params.get("tokenUsage") or {}
                total, last = tokens.get("total") or {}, tokens.get("last") or {}
                for name in ("inputTokens", "outputTokens", "cachedInputTokens", "cacheWriteInputTokens"):
                    delta = max(0, total.get(name, 0) - previous_usage.get(name, 0)) if previous_usage else last.get(name, 0)
                    usage[name] = usage.get(name, 0) + delta
                previous_usage = total
                context_tokens = last.get("inputTokens")
                context_window = tokens.get("modelContextWindow") or context_window
                _note_context(noted, on_progress, context_tokens, context_window)
            elif method == "turn/plan/updated" and params.get("turnId") in (None, turn_id):
                # The plan Codex keeps while it works: the turn's todo list.
                steps = [{"text": str(p.get("step") or ""), "state": str(p.get("status") or "pending")}
                         for p in params.get("plan") or [] if isinstance(p, dict)]
                if on_progress and steps:
                    on_progress(Progress("plan", json.dumps(steps, ensure_ascii=False)))
            elif method in ("item/started", "item/completed"):
                item = dict(params.get("item") or {})
                if params.get("turnId") != turn_id:
                    continue
                kind = item.get("type")
                if kind == "userMessage":
                    continue
                if kind == "agentMessage" and item.get("phase") == "commentary":
                    if method == "item/completed" and item.get("text"):
                        temporary = state.get("payload")
                        state["payload"] = {"result": item["text"]}
                        _offer_interim(state, on_progress, kind="commentary")
                        state["payload"] = temporary
                    continue
                if kind == "reasoning":
                    item["text"] = "\n".join(item.get("summary") or [])
                item["type"] = {"agentMessage": "agent_message", "commandExecution": "command_execution",
                                "fileChange": "file_change", "mcpToolCall": "mcp_tool_call",
                                "webSearch": "web_search", "plan": "agent_message"}.get(kind, kind)
                feed("item.started" if method == "item/started" else "item.completed", item=item)
            elif method == "turn/completed" and (params.get("turn") or {}).get("id") == turn_id:
                # Atomic with steer(): messages accepted before this point
                # are drained below; later arrivals queue as ordinary turns.
                active(False)
                while not steers.empty():
                    deferred.append(steers.get_nowait())
                turn = params["turn"]
                feed("turn.failed" if turn.get("status") != "completed" else "turn.completed",
                     error=turn.get("error"), usage={"input_tokens": usage.get("inputTokens"),
                     "output_tokens": usage.get("outputTokens"), "cached_input_tokens": usage.get("cachedInputTokens"),
                     "cache_write_input_tokens": usage.get("cacheWriteInputTokens")})
                completed = True
    except (OSError, ValueError) as exc:
        fail(f"Codex app-server transport failed: {exc}")
    finally:
        active(False)
        if proc:
            if not proc.stdin.closed:
                try:
                    proc.stdin.close()
                except OSError:
                    pass
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGTERM)
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=3)
            for reader in readers:
                reader.join(timeout=1)
            proc.stdout.close()
            proc.stderr.close()
        _stop_worker(proc)
        if cancel_key:
            with _active_lock:
                if _active.get(cancel_key, {}).get("proc") is proc:
                    _active.pop(cancel_key, None)
        if timing is not None:
            timing.update(phases=state["phases"], round_trips=state["round_trips"])
    pending_inputs = deferred + [t for method, texts in requests.values()
                                  if method == "turn/steer" for t in texts or []]
    while not steers.empty():
        pending_inputs.append(steers.get_nowait())
    if pending_inputs and not cancelled.is_set():
        fail(((state.get("payload") or {}).get("result") or "Codex stopped before confirming input") +
             f"\nDelivery of {len(pending_inputs)} follow-up message(s) wasn't confirmed; please resend them.")
        code = 1
    _fold_interim(state)
    payload = state.get("payload")
    if json_schema and payload and not payload.get("is_error"):
        try:
            payload["structured_output"] = json.loads(payload.get("result") or "")
        except ValueError:
            pass
    if payload and context_window:
        payload["context_window"] = context_window
    return code, payload, context_tokens, "".join(out), "" if payload else "".join(err), cancelled.is_set()


def _limit_ended(state: dict) -> bool:
    """Whether the result just read is a subscription limit, after which no
    model reads anything more in this process.

    Such a result used to be held like any other while background commands were
    out. On 24 December 2026 two workers hit the five-hour limit at 5:17 and
    5:18 AM with one command each still running. When those ended, 13 and 5
    minutes later, the CLI could only answer with an empty result; that replaced
    the held one, so the limit was noticed late and then reported as a failure
    whose first line was the account launcher's notice. A passing "too many
    requests" is not this: the CLI can still go on when its work comes back.
    """
    payload = state.get("payload") or {}
    if not payload.get("is_error"):
        return False
    from .limitchoice import hard_quota  # noqa: PLC0415 -- only this needs it
    return hard_quota(payload.get("result")) or bool(
        state.get("limit_rejected") and payload.get("api_error_status") == 429)


def _run_process(engine: str, cmd: list[str], prompt: str, *, write, steerable: bool,
                 handler, finish, cwd: Path, timeout: int, idle_timeout: int,
                 on_progress=None, cancel_key: str | None = None,
                 submitted: list[str] | None = None,
                 timing: dict | None = None,
                ) -> tuple[int, dict | None, int | None, str, str, bool]:
    """Launch `cmd`, feed it `prompt`, and read its event stream until it ends.

    Engine-neutral on purpose: `write` knows how this engine takes a message,
    `handler` knows how to read one line of its stream, and `finish` turns
    the parsed state into (payload, context_tokens). Everything else --
    the two deadlines, cancellation, steering, timing -- is the same for both
    and lives here once.

    Read stdout as it arrives rather than waiting for the process to exit and
    capturing it whole. The bytes are identical either way -- this changes
    nothing about what runs or what it costs -- but both engines emit one
    line per step as the run happens, and a caller (herald-telegram's
    "still on it" notice) can watch `on_progress` for a free, live "what is
    it doing right now" with no extra tokens and no extra round trip.

    `select` gives a timeout on a blocking read without a second thread for
    stdout; stderr still needs its own thread; a single Popen's two pipes
    can deadlock if only one is drained while the other fills its OS buffer.
    """
    state: dict = {"payload": None, "last_assistant_usage": None,
                   # Phase timing. `t0` starts before Popen so `startup`
                   # includes process spawn, not just the CLI's own init.
                   "t0": time.monotonic(), "mark": None, "saw_init": False,
                   "phases": [], "pending_tools": {}, "round_trips": 0,
                   "bg_tasks": [], "held_payload": None}
    out_lines: list[str] = []
    err_lines: list[str] = []
    proc = None
    timeout_reason = f"timed out after {timeout}s"
    cancelled = threading.Event()
    steer_queue: queue.Queue = queue.Queue()
    debug_trace = getattr(_private, "debug_trace", None)

    def _write_user_message(text: str) -> None:
        if debug_trace:
            debug_trace.emit("stdin", {"text": text})
        write(proc, text)
        if submitted is not None:
            submitted.append(text)

    # A private session runs no such control, and could not read the file.
    hold = (Path(config.HOME) / "run" / "holds" / uuid.uuid4().hex
            if engine == "claude" and steerable and cancel_key and _private_scratch() is None else None)
    _private.hold_file = hold
    try:
        proc = _spawn(engine, cmd, cwd=str(cwd), stdin=subprocess.PIPE,
                      stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                      text=True, bufsize=1)
        if cancel_key:
            if engine == "claude" and steerable:
                state["commands"] = _ClaudeCommands(hold)
            with _active_lock:
                _active[cancel_key] = {"proc": proc, "cancelled": cancelled,
                                        "commands": state.get("commands"),
                                        "unread": lambda text: text in state.get("unread_steers", ())
                                            or text in list(steer_queue.queue),
                                        "steer_queue": steer_queue,
                                        "accepting_steers": steerable, "progress": "",
                                        "process_group": _private_scratch() is not None or engine == "kiro",
                                        "interrupt_signal": signal.SIGINT if engine == "kiro" else None}

        _write_user_message(prompt)

        def _drain_stderr() -> None:
            with proc.stderr:
                for line in proc.stderr:
                    if debug_trace:
                        debug_trace.emit("stderr", line)
                    err_lines.append(line)

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        # TextIOWrapper can buffer several events from one pipe read. Polling
        # the underlying descriptor after readline() then strands an interim
        # answer until another event (often the agent finishing) arrives.
        lines = queue.SimpleQueue()

        def _drain_stdout() -> None:
            try:
                with proc.stdout:
                    for line in proc.stdout:
                        lines.put(line)
            finally:
                lines.put("")

        threading.Thread(target=_drain_stdout, daemon=True).start()

        # Two deadlines, not one. `timeout` used to be a plain wall-clock cap
        # on the entire run, which killed a session for *taking long* rather
        # than for being *stuck* -- on 2026-09-08 it ended an iOS app's
        # build 24 minutes in, at 74 steps, while it was still emitting a tool
        # call every ~20 seconds. Nothing was wrong with that run except the
        # clock. What actually tells a hung process apart from a busy one is
        # whether anything is still coming out of it, so the deadline that
        # normally fires is the *idle* one, reset on every line of stream.
        # `timeout` stays as an absolute backstop, since a run that keeps
        # emitting forever is a runaway loop and still needs an end.
        # A ceiling of 0 (or none) means no absolute limit: the idle deadline
        # alone decides, for a user who would rather a long run finish than be
        # cut off at an arbitrary hour.
        hard_deadline = time.monotonic() + timeout if timeout else float("inf")
        idle_deadline = time.monotonic() + idle_timeout
        cancel_deadline = None
        while True:
            now = time.monotonic()
            if engine == "kiro" and cancelled.is_set():
                cancel_deadline = cancel_deadline or now + 5
                if now >= cancel_deadline:
                    with contextlib.suppress(ProcessLookupError):
                        os.killpg(proc.pid, signal.SIGKILL)
                    break
            if now >= hard_deadline:
                timeout_reason = f"hit its {timeout}s ceiling"
                raise subprocess.TimeoutExpired(cmd, timeout)
            if now >= idle_deadline:
                # Silence, not slowness. A long single tool call (a full
                # xcodebuild, a big rsync) emits nothing while it runs, which
                # is why this is generous rather than tight.
                timeout_reason = f"went silent for {idle_timeout}s"
                raise subprocess.TimeoutExpired(cmd, idle_timeout)
            remaining = hard_deadline - now if timeout else 0.5

            if state.get("commands") is not None and not cancelled.is_set():
                state["commands"].flush(proc)

            # Forward anything steer() queued, every iteration -- this is what
            # makes it *mid-turn*: it doesn't wait for a result event, it
            # writes the moment something is waiting, same as a person typing
            # into the Claude Code TUI mid-response. (Only ever non-empty for
            # a steerable engine; steer() refuses the others up front.)
            while not steer_queue.empty():
                if engine == "claude":
                    # Claude replays each message on stdout when the model
                    # reads it (--replay-user-messages), which clears it here.
                    # On this list before it leaves the queue: `yield_to` takes
                    # a message on neither for one that was read.
                    state.setdefault("unread_steers", []).append(steer_queue.queue[0])
                _write_user_message(steer_queue.get_nowait())

            # Poll in short slices rather than blocking for the full timeout,
            # so a steer queued between reads doesn't sit until the next
            # stdout line happens to arrive.
            try:
                line = lines.get(timeout=min(remaining, 0.1 if steerable else 0.5))
            except queue.Empty:
                continue
            if line == "":
                break  # EOF: the engine closed stdout, so it's done writing
            idle_deadline = time.monotonic() + idle_timeout
            out_lines.append(line)
            if debug_trace:
                debug_trace.emit("stdout", line)
            handler(line, state, on_progress, cancel_key)
            if state.get("abort"):
                if engine == "kiro":
                    os.killpg(proc.pid, signal.SIGKILL)
                else:
                    proc.kill()
                break

            if _limit_ended(state):
                break

            if state["payload"] is not None and _waiting_on_work(state):
                # A result while background work is still out is a pause, not
                # the end. The CLI keeps the process alive, and when a task
                # finishes it resumes the same session and emits another
                # `result`, which is the real answer. Breaking here (as this
                # loop used to) closed stdin and returned the interim "still
                # waiting on X" text as the turn's reply, and whatever the
                # model said after the task landed never reached anyone
                # (23 Sep 2026: a finished Falconia brief went nowhere).
                # Hold it: if the task never reports back, the idle or hard
                # deadline returns the held result rather than an error.
                #
                # The held text is a reply in its own right, though, and it is
                # handed over now rather than dropped when the next `result`
                # replaces it. Until 5 October 2026 it survived only as
                # narration in the progress transcript: a turn answered half a
                # question, waited on a subagent, answered the other half, and
                # the first half reached the user as trimmed monospace above
                # the reply instead of in it.
                _offer_interim(state, on_progress)
                state["held_payload"] = state["payload"]
                state["payload"] = None
                continue

            if state["payload"] is not None:
                # Saw a result. One more check, atomic with the flag flip
                # below, for a steer that landed in this exact instant --
                # see steer()'s docstring for why this can't be two steps.
                # A turn held open for an unread steer still takes new ones.
                # Each steer holds a turn once: the CLI reads everything that
                # is waiting before it answers again, so if a further result
                # arrives and none of them was recognised as read, the replay
                # looked different from what was sent and nothing more comes.
                unread = state.get("unread_steers") or []
                unread = unread if unread != state.get("held_for") else []
                if cancel_key:
                    with _active_lock:
                        entry = _active.get(cancel_key)
                        pending = not steer_queue.empty()
                        if entry is not None and not pending and not unread:
                            entry["accepting_steers"] = False
                else:
                    pending = not steer_queue.empty()
                if pending:
                    # Not actually final -- a fresh result is needed once the
                    # steer just queued (written at the top of the next
                    # iteration) has been absorbed.
                    state["payload"] = None
                    continue
                if unread:
                    # A steer was written but the model has not read it: it
                    # arrived while the final text was being generated, and
                    # the CLI takes it as the next turn, after this result.
                    # On 4 Dec 2026 a user's clarification landed that way;
                    # this result went out as the answer (asking the very
                    # question the clarification settled) and the reply to
                    # it came only after another message. Keep reading: the
                    # next result has seen the steer. This one is offered as
                    # an interim reply, as for background work, because the
                    # answer that follows may refer to it (and a surface
                    # that streams narration would send it anyway). If the
                    # replay never comes, the deadline path delivers it.
                    state["held_for"] = list(unread)
                    _offer_interim(state, on_progress)
                    state["held_payload"] = state["payload"]
                    state["payload"] = None
                    continue
                break

        if not proc.stdin.closed:
            proc.stdin.close()
        watchers_only = state["payload"] is not None and bool(state.get("bg_tasks"))
        if watchers_only and _limit_ended(state):
            # Nobody is left to read what these would say, and the CLI would
            # wait for them. Say what was cut off; the next session needs it.
            state["payload"]["stopped_tasks"] = list(state["bg_tasks"])
            proc.terminate()
        if watchers_only:
            # Answered with only watchers left (`_waiting_on_work`). They die
            # with the process; do not let one keep it alive past its answer.
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
        code = proc.wait(timeout=max(0.0, hard_deadline - time.monotonic()) + 5)
        if watchers_only:
            code = 0  # stopped by us after a complete answer
        stderr_thread.join(timeout=5)
    except subprocess.TimeoutExpired:
        if proc is not None:
            proc.kill()
            proc.wait()
        if state.get("held_payload") is not None and not cancelled.is_set():
            # The turn had already answered once and was only waiting on
            # background work that never came back (or went quiet for longer
            # than the idle deadline). That answer is still a real one;
            # deliver it rather than turning the whole turn into a timeout.
            state["payload"] = state["held_payload"]
            _fold_interim(state)
            payload, context_tokens = finish(state)
            return (0, payload, context_tokens, "".join(out_lines),
                    "".join(err_lines), False)
        # Return the partial stream rather than "". It carries the session_id
        # of the run that just died, and that id is the only handle anything
        # has on the work it already did. Discarding it (as this used to)
        # orphaned real sessions: files left on disk, conversation
        # unreachable, nothing for the next turn to --resume.
        return (124, None, None, "".join(out_lines),
                f"{engine} {timeout_reason}", cancelled.is_set())
    finally:
        if engine == "kiro" and proc is not None:
            # The CLI can spawn shell children. Kill the process group even
            # when the CLI itself already exited after a timeout/cancel.
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            if proc.poll() is None:
                proc.wait(timeout=5)
        _stop_worker(proc)
        if cancel_key:
            with _active_lock:
                if _active.get(cancel_key, {}).get("proc") is proc:
                    _active.pop(cancel_key, None)
        if state.get("commands") is not None:
            state["commands"].close()
        # A timed-out or cancelled run is exactly when someone wants to know
        # where the time went, so this belongs in `finally` rather than beside
        # the success return.
        if timing is not None:
            timing["phases"] = state.get("phases") or []
            timing["round_trips"] = state.get("round_trips") or 0

    out, err = "".join(out_lines), "".join(err_lines)
    _fold_interim(state)
    payload, context_tokens = finish(state)
    return code, payload, context_tokens, out, err, cancelled.is_set()


def _offer_interim(state: dict, on_progress, *, kind="interim") -> None:
    """A `result` is about to be held because background work is still out.

    Its text goes to `on_progress` as a `Progress("interim", ...)`. A surface
    that can show a reply mid-turn sends it and returns True. Anything else --
    no callback, a callback that ignores the kind, one that raises -- leaves
    the text in `state["held_texts"]`, and `_fold_interim` puts it in front of
    the final answer, so no caller has to know about this to keep the words.
    """
    text = ((state.get("payload") or {}).get("result") or "").strip()
    if not text:
        return
    delivered = False
    if on_progress:
        try:
            delivered = on_progress(Progress(kind, text)) is True
        except Exception:
            delivered = False
    if not delivered:
        state.setdefault("held_texts", []).append(text)


def _fold_interim(state: dict) -> None:
    """Prepend any undelivered held replies to the final one, oldest first.

    One the final text already contains is skipped: on the timeout path the
    held reply *is* the final one, and a model sometimes restates its interim
    message in full.
    """
    payload, held = state.get("payload"), state.get("held_texts") or []
    if not isinstance(payload, dict) or not held:
        return
    final = (payload.get("result") or "").strip()
    keep = [t for t in dict.fromkeys(held) if t not in final]
    if keep:
        payload["result"] = "\n\n".join(keep + ([final] if final else []))
    state["held_texts"] = []


_ANOMALY_LOG = config.LOGS / "think-anomalies.jsonl"


def _is_anomalous(payload: dict) -> bool:
    """True if `payload` claims a clean success (is_error false, exit 0) but
    the actual result text is empty, or the cost is $0 on a run that plainly
    took more than one turn to produce.

    This is the signature of a known, currently-unresolved bug in the
    `claude` CLI itself, not something particular to Herald's use of it:
    anthropics/claude-code#38805, #38706, #38623 and #7124 all report `claude
    -p` returning `is_error: false`, exit 0, and a real session_id/duration
    while the `result` field comes back empty -- tokens generated and billed,
    payload silently discarded. Confirmed against a real incident here on
    2026-09-08: the session's own `.jsonl` transcript had the correct final
    answer, generated a couple of seconds before this exact check would have
    seen an empty "ok" -- see ledger/journal/2026-09-08.md. A standalone
    repro against three shapes of call (short/no-tools, long/multi-tool,
    resumed) did not reproduce it on demand, consistent with every upstream
    report describing it as intermittent.
    """
    text = (payload.get("result") or "").strip()
    cost = payload.get("total_cost_usd")
    turns = payload.get("num_turns") or 0
    return not text or (not cost and turns > 1)


def _log_anomaly(stage: str, label: str, model: str, resume: str | None,
                 payload: dict, out: str, err: str) -> None:
    """Append raw evidence for an empty/zero-cost 'ok' result so the next
    occurrence leaves a trail instead of needing journalctl cross-referenced
    against a session transcript by hand, the way the first one did. Every
    field here was already sitting in memory and discarded before this
    existed -- this changes nothing about what runs, only what survives it.
    Best-effort: a logging failure must never be the reason a turn fails.
    """
    if _private_scratch() is not None:
        return
    try:
        config.LOGS.mkdir(parents=True, exist_ok=True)
        with _ANOMALY_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({
                "ts": time.time(), "stage": stage, "label": label, "model": model,
                "resume": resume, "payload": payload,
                "stdout_tail": out[-4000:], "stderr_tail": err[-2000:],
            }) + "\n")
    except OSError:
        pass


def _context_window(payload):
    windows = [m.get("contextWindow") for m in (payload.get("modelUsage") or {}).values()
               if isinstance(m, dict) and m.get("contextWindow")]
    return payload.get("context_window") or max(windows, default=None)


def _ok_result(payload: dict, engine: str, model: str | None,
               duration_ms: int, context_tokens: int | None = None) -> tuple[Result, dict]:
    usage = payload.get("usage") or {}
    result = Result(
        ok=True,
        text=payload.get("result", "") or "",
        engine=engine,
        model=model,
        session_id=payload.get("session_id"),
        cost_usd=payload.get("total_cost_usd"),
        duration_ms=duration_ms,
        structured=payload.get("structured_output"),
        denials=payload.get("permission_denials") or [],
        context_tokens=context_tokens,
        context_window=_context_window(payload),
        credits_used=payload.get("credits_used"),
    )
    return result, usage


def _session_from_stream(stream: str) -> str | None:
    """The session id of a run that died before emitting its `result` event.

    Every claude stream-json line carries `session_id`, not just the final
    one, and Codex's first line (`thread.started`) carries `thread_id`, so a
    process killed mid-tool-call still leaves its id in what it already wrote.
    That is the whole point: `result.session_id` is None on a failed run, and
    without this a timeout would throw away the only way back to the work.
    """
    for line in reversed(stream.splitlines()):
        try:
            event = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(event, dict) and (event.get("session_id") or event.get("thread_id")):
            return event.get("session_id") or event.get("thread_id")
        if isinstance(event, dict):
            params = event.get("params") or {}
            if event.get("type") in ("sessionUpdate", "runFinished"):
                session = (event.get("data") or {}).get("sessionId")
                if session:
                    return session
            if event.get("sessionId") or params.get("sessionId"):
                return event.get("sessionId") or params["sessionId"]
            if params.get("threadId"):
                return params["threadId"]
            if event.get("method") == "thread/started":
                return (params.get("thread") or {}).get("id")
    return None


def _record(**fields) -> None:
    """Book a run in the ledger without ever letting the bookkeeping fail the
    run it is bookkeeping for.

    Every call site below fires *after* the model has already done the work
    and, on the ok path, after the reply is in hand. Letting the ledger write
    raise there throws away a finished answer in order to record that it
    happened, which is the wrong way round.

    Not hypothetical: `collector.run` holds one write transaction open for the
    whole length of a collector, network fetches included, so `database is
    locked` here means "something long is ingesting", not "the ledger is
    broken". On 9 Sep 2026 that same contention, unguarded on the bridge's own
    checkpoint, took herald-telegram down seven times and cost two replies.
    Losing a `runs` row costs a line of spend attribution; losing the turn
    costs the user the answer the user is waiting on.

    A private run is not booked: the row would say when the conversation
    happened and how long it ran, and the user asked for no record of it.
    """
    if _private_scratch() is not None:
        return
    timing = fields.pop("timing", None) or {}
    phases = timing.get("phases") or []
    if phases:
        # Aggregates go on `runs` so the common question ("where does a turn
        # go?") is one query with no join. The per-phase rows are for the
        # follow-up question ("which tool?").
        #
        # Caveat worth knowing before trusting the sum: tools issued in one
        # assistant message run concurrently, so `tool_ms` can exceed the
        # wall clock for that span. It is "time spent in tools", not "time
        # the run was blocked on tools".
        fields["startup_ms"] = sum(p["ms"] for p in phases
                                   if p["kind"] == "startup") or None
        fields["model_ms"] = sum(p["ms"] for p in phases
                                 if p["kind"] == "model") or None
        fields["tool_ms"] = sum(p["ms"] for p in phases
                                if p["kind"] == "tool") or None
    fields["round_trips"] = timing.get("round_trips") or None
    try:
        with db.session() as con:
            run_id = db.record_run(con, **fields)
            db.record_phases(con, run_id, phases)
    except Exception as exc:  # noqa: BLE001 -- bookkeeping is never worth a turn
        print(f"herald: run not recorded ({type(exc).__name__}: {exc})",
              file=sys.stderr, flush=True)


_BACKGROUNDED = re.compile(r"backgrounded\s*\S\s*([0-9a-f]{6,})")


# Built-in tools a Herald-profile session gets. Everything else Herald does is
# a `herald` command run through Bash. Dropped on 8 Dec 2026, after reading the
# recorded startup prompt (about 32,000 tokens before the first message):
# Workflow, EnterWorktree, ScheduleWakeup, ReportFindings, ListAgents,
# ReadNotifications, AskUserQuestion and SendUserFile, about 11,000 tokens of
# definitions duplicating `herald ask`, `herald notify` and Herald's own
# scheduling. SendUserFile only reaches a person watching in the Claude app,
# never Telegram.
HERALD_PROFILE_TOOLS = ("Bash", "Read", "Edit", "Write", "Skill", "ToolSearch",
                        "Monitor", "TaskStop", "WebSearch")

# Where the person reads a profile session, for the prompt's {where} line.
PROFILE_WHERE = {
    "background": ("The person may be watching live in the Claude app or on claude.ai, or may "
                   "read the outcome later. Write every message so it reads on its own."),
    "telegram": ("The person is talking to you through Telegram. Herald's bridge relays what you "
                 "write and the tools you run to their phone, so write every message so it reads "
                 "on its own there."),
}


def _hold_hook() -> dict:
    """tools/hold_queued.py before every call; the shell answers alone unless
    something is held."""
    script = shlex.quote(str(Path(config.ROOT) / "tools" / "hold_queued.py"))
    return {"matcher": "*", "hooks": [{"type": "command", "timeout": 5, "command":
            '[ ! -s "${HERALD_HOLD_FILE:-}" ] || exec python3 ' + script}]}


def _write_settings(path: Path, settings: dict) -> None:
    text = json.dumps(settings, indent=2) + "\n"
    if not path.exists() or path.read_text() != text:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
        tmp.write_text(text)
        os.replace(tmp, path)


def herald_profile_args(where: str = "background") -> list[str]:
    """Claude Code flags for a session in Herald's own profile, or [] for stock.

    `engines.claude.session_profile` "herald" (the default) replaces Claude
    Code's built-in system prompt with config/claude-session-prompt.md, so the
    first thing a session reads after the CLI's fixed identity line is that it
    is Herald on this machine. The stock prompt told Herald-started sessions to
    isolate every edit in a git worktree, never push to main and ask before
    committing, all contrary to Herald's rules; claude.ai-opened sessions were
    also told they ran in a disposable cloud container. CLAUDE.md still loads
    as usual and stays the single source of the rules.

    A settings file, passed with --settings and so layered over the user's and
    project's (the guard's hooks keep running), turns off Claude Code's bundled
    skills and the skills and plugins synced from claude.ai, which leaves
    Herald's skills, and lets a background session edit the working copy
    without EnterWorktree (`worktree.bgIsolation` "none"). --strict-mcp-config
    with no config loads no MCP servers.
    """
    if (config.get("engines.claude.session_profile") or "herald") != "herald":
        return []
    import socket  # noqa: PLC0415
    settings = {"disableBundledSkills": True, "syncClaudeAiSkills": False,
                "syncClaudeAiPlugins": False, "worktree": {"bgIsolation": "none"},
                # Built into the CLI but not one of its "bundled" skills, so
                # disableBundledSkills leaves it listed.
                "skillOverrides": {"plugin-authoring": "off"}}
    run_dir = Path(config.HOME) / "run"
    run_dir.mkdir(parents=True, exist_ok=True)
    path = run_dir / "claude-session-profile.json"
    if where == "telegram":
        # Both chat surfaces use this profile. A foreground Agent blocks
        # Claude from reading another user message until the tool returns.
        path = run_dir / "claude-chat-profile.json"
        command = shlex.join(["python3", str(Path(config.ROOT) / "tools" / "background_agent.py")])
        settings["hooks"] = {"PreToolUse": [{"matcher": "^(Agent|Task)$", "hooks": [
            {"type": "command", "command": command, "timeout": 5}]},
            _hold_hook()]}
    _write_settings(path, settings)
    prompt = (Path(config.ROOT) / "config" / "claude-session-prompt.md").read_text()
    prompt = (prompt.replace("{host}", socket.gethostname())
              .replace("{where}", PROFILE_WHERE.get(where, PROFILE_WHERE["background"])).strip())
    # --tools is variadic, so a single-valued option must follow it.
    tools = HERALD_PROFILE_TOOLS + (("Agent",) if native_agents() else ())
    return ["--tools", ",".join(tools), "--settings", str(path),
            "--system-prompt", prompt, "--strict-mcp-config"]


def launch_background(prompt: str = "", *, name: str, cwd: str | Path,
                      model: str | None = None, effort: str | None = None,
                      remote_control: bool = True, add_dirs: list[str] | None = None,
                      resume: str | None = None, exec_cmd: str | None = None) -> dict:
    """Start a Claude Code background session (`claude --bg`) the user can watch.

    Unlike think(), nothing waits for it: the CLI's own daemon hosts the
    session, `claude agents` lists it, `claude attach` opens it, and with
    `remote_control` it also appears in the Claude app and claude.ai/code,
    where the user can read it live and type into it. `resume` continues an
    idle session with `prompt` as its next message. `exec_cmd` instead runs a
    shell command as a background job, so non-Claude work (a Codex worker, a
    long batch job's log) shows in the same agent view.

    The daemon serves the machine's default Claude login, so a Claude session
    is refused when account routing would choose a different account for it
    rather than silently charging the default. No runs row is booked; the
    native transcript is the record. Private sessions cannot use this.
    Returns {"id": <short id>, "output": <CLI output>}; raises RuntimeError.
    """
    if _private_scratch() is not None:
        raise RuntimeError("A private session cannot start background sessions")
    claude = config.engine_settings("claude").get("cmd") or "claude"
    if exec_cmd is not None:
        cmd = [claude, "--bg", "--name", name, "--exec", exec_cmd]
    else:
        from . import claude_accounts
        if claude_accounts.enabled():
            active = next((row for row in claude_accounts.accounts() if row.get("active")), None)
            if active is None:
                raise RuntimeError("Cannot identify the default Claude login that hosts background sessions")
            if resume:
                owner = claude_accounts.binding(resume)
                if owner and owner.get("email") != active.get("email"):
                    raise RuntimeError("This session belongs to another Claude account; background resume would move it")
        cmd = [claude, "--bg"]
        # --add-dir is variadic: it would swallow the prompt, so it goes first
        # and a single-valued option always follows it.
        for d in add_dirs or []:
            cmd += ["--add-dir", d]
        cmd += herald_profile_args()
        if not native_agents():
            cmd += ["--disallowedTools", ",".join(_AGENT_TOOLS + ("Workflow",))]
        if remote_control:
            cmd += ["--remote-control", name]
        cmd += ["--name", name, "--permission-mode", "bypassPermissions"]
        if model:
            cmd += ["--model", model]
        if effort:
            cmd += ["--effort", claude_effort(effort) or effort]
        if resume:
            cmd += ["--resume", resume]
        if not prompt.strip():
            raise RuntimeError("A background Claude session needs a prompt")
        cmd.append(prompt)
    env = config.agent_env()
    for var in ("CLAUDE_CODE_OAUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR",
                "CLAUDE_CODE_API_KEY_FILE_DESCRIPTOR", "NOTIFY_SOCKET", "WATCHDOG_PID", "WATCHDOG_USEC"):
        env.pop(var, None)
    try:
        r = subprocess.run(cmd, cwd=str(cwd), env=env, capture_output=True, text=True,
                           timeout=90, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError(f"background launch failed: {exc}") from exc
    out = (r.stdout or "") + (r.stderr or "")
    m = _BACKGROUNDED.search(out)
    if r.returncode != 0 or not m:
        raise RuntimeError(f"background launch failed: {out.strip()[-400:]}")
    if exec_cmd is None and resume is None:
        from . import claude_accounts
        if claude_accounts.enabled():
            with contextlib.suppress(Exception):
                active = next(row for row in claude_accounts.accounts() if row.get("active"))
                for row in background_sessions():
                    if row.get("id") == m.group(1) and row.get("sessionId"):
                        claude_accounts.bind(row["sessionId"], active)
    return {"id": m.group(1), "output": out}


def launch_terminal(prompt: str, *, name: str, target: str, cwd: str | Path,
                    model: str | None = None, effort: str | None = None,
                    remote_control: bool = True) -> str:
    """Start an interactive Claude session in tmux window `target` ("session:window").

    For a long-lived conversation that the user and a script both talk to:
    Remote Control shows it in the Claude app, `tmux attach` shows it in a
    terminal, and type_into_terminal() adds the script's messages to the same
    conversation (a background session's resume forks a copy instead). Uses
    the default Claude login, like launch_background. Returns the target.
    """
    if _private_scratch() is not None:
        raise RuntimeError("A private session cannot start terminal sessions")
    session, _, window = target.partition(":")
    if not session or not window:
        raise RuntimeError("target must be session:window")
    claude = config.engine_settings("claude").get("cmd") or "claude"
    cmd = [claude] + (["--remote-control", name] if remote_control else [])
    cmd += ["--name", name, "--permission-mode", "bypassPermissions"]
    if model:
        cmd += ["--model", model]
    if effort:
        cmd += ["--effort", claude_effort(effort) or effort]
    cmd.append(prompt)
    env = config.agent_env()
    shell = ("exec env -u CLAUDE_CODE_OAUTH_TOKEN -u ANTHROPIC_API_KEY -u ANTHROPIC_AUTH_TOKEN "
             f"PATH={shlex.quote(env['PATH'])} " + shlex.join(cmd))
    has = subprocess.run(["tmux", "has-session", "-t", session], capture_output=True).returncode == 0
    base = (["tmux", "new-window", "-d", "-t", session + ":", "-n", window] if has else
            ["tmux", "new-session", "-d", "-s", session, "-n", window, "-x", "220", "-y", "50"])
    r = subprocess.run(base + ["-c", str(cwd), shell], capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError(f"tmux launch failed: {(r.stdout + r.stderr).strip()[-300:]}")
    return target


def type_into_terminal(target: str, text: str) -> None:
    """Send one message to the interactive session in tmux `target`, as if typed.
    The session queues it if busy. Newlines would submit early, so they become spaces."""
    flat = " ".join(text.split())
    subprocess.run(["tmux", "send-keys", "-t", target, "-l", flat], check=True, timeout=15)
    subprocess.run(["tmux", "send-keys", "-t", target, "Enter"], check=True, timeout=15)


def background_sessions(include_done: bool = True) -> list[dict]:
    """`claude agents --json`: every Claude session on this machine, background
    and interactive, with state (working, blocked, done, failed, stopped)."""
    claude = config.engine_settings("claude").get("cmd") or "claude"
    cmd = [claude, "agents", "--json"] + (["--all"] if include_done else [])
    r = subprocess.run(cmd, env=config.agent_env(), capture_output=True, text=True, timeout=60,
                       stdin=subprocess.DEVNULL)
    try:
        return json.loads(r.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"claude agents --json failed: {(r.stdout + r.stderr).strip()[-300:]}") from exc


def respawn_background(short_id: str) -> str:
    """Bring a stopped background session (`claude --bg`) back, in place.

    `claude respawn <id>` resumes the same transcript under Claude's daemon with
    the flags it was started with, so a session started with Remote Control
    rejoins its existing claude.ai conversation rather than forking a new one
    (verified 6 December 2026 on umdloop-site). Nothing is sent to it; it waits
    for the user's next message. Returns the CLI output; raises RuntimeError."""
    if not re.fullmatch(r"[0-9a-f]{8}", short_id or ""):
        raise RuntimeError(f"not a background session id: {short_id!r}")
    claude = config.engine_settings("claude").get("cmd") or "claude"
    r = subprocess.run([claude, "respawn", short_id], env=config.agent_env(), capture_output=True,
                       text=True, timeout=120, stdin=subprocess.DEVNULL)
    out = (r.stdout + r.stderr).strip()
    if r.returncode != 0 or f"restarted {short_id}" not in out:
        raise RuntimeError(f"claude respawn {short_id} failed: {out[-300:]}")
    return out


def _with_tool_detail(func):
    """Turn on "tool_detail" progress for one `think` call whose label starts
    with `_TOOL_DETAIL_PREFIX` or that passes `tool_detail=True` (the bridge,
    when a native gateway serves the Bot API), for the duration of that call and on its
    thread (the stream handlers run there). Private sessions never get it."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        label = kwargs.get("label") or ""
        requested = bool(kwargs.pop("tool_detail", False))
        wanted = ((requested or (isinstance(label, str) and label.startswith(_TOOL_DETAIL_PREFIX)))
                  and kwargs.get("on_progress") is not None and not kwargs.get("private")
                  and _private_scratch() is None)
        previous = getattr(_private, "tool_detail", None)
        if wanted and previous is not None:
            return func(*args, **kwargs)
        # A nested call with any other label must not inherit detail.
        _private.tool_detail = _detail_scrubber() if wanted else None
        try:
            return func(*args, **kwargs)
        finally:
            _private.tool_detail = previous
    return wrapper


@_with_tool_detail
def think(prompt: str, *, label: str,
          model: str | None = None, cwd: Path | str | None = None,
          timeout: int | None = None, idle_timeout: int | None = None,
          allowed_tools: list[str] | None = None,
          append_system_prompt: str | None = None, json_schema: dict | None = None,
          resume: str | None = None, permission_mode: str | None = None,
          add_dirs: list[str] | None = None,
          cancel_key: str | None = None,
          on_progress=None,
          engine: str | None = None, effort: str | None = None,
          codex_transport: str = "exec", audio_paths: tuple[str, ...] = (),
          private: Path | str | None = None, lean: bool = False,
          claude_account: str | None = None,
          claude_account_preference: dict | None = None,
          codex_account_preference: dict | None = None) -> Result:
    """Run one metered agent invocation.

    `label` is what shows up in the runs table — use `cycle:dawn`,
    `collector:opportunities`, `ask`, so spend can be attributed later.

    `engine` is "claude", "codex" or "kiro"; None means `engines.default_engine` from
    the config. `model` and `effort` are read as belonging to that engine:
    a model name is passed through as given, and None means the engine's
    configured model (`engines.claude.model` for claude, `engines.codex.model`
    for codex; null uses either CLI's native default). `effort` is one
    of `EFFORTS`; None means `engines.<engine>.effort`, which itself defaults
    to null -- the CLI's own default. Explicit "auto" bypasses that configured
    effort override and lets the CLI choose for the selected model.

    `on_progress` receives a `Progress` for each thing the turn does: the
    model's own narration as it writes it, and each tool call as it makes
    it. Both come from the event stream that is already flowing.

    `codex_transport` defaults to exec for batch jobs. Telegram opts into
    app-server for native mid-turn steering with the same subscription login.

    `private` is the scratch directory of a private session, from
    `private.new_scratch()`. The engine then runs inside a read-only sandbox
    with its own state kept in that directory, the run is recorded nowhere,
    and the caller deletes the directory when the session ends. Pass the same
    directory for every turn of one session: the transcript a later turn
    resumes is in it.

    `lean` strips the run to a reply with no tools, project instructions or
    saved session, for a call whose only purpose is to reach the provider.
    Pass an empty `cwd` with it. `claude_account` targets an exact cswap email
    for a fresh, non-private Claude lean probe only; it never changes the
    default login or a conversation's account.
    `claude_account_preference` selects an exact subscription identity for a
    fresh conversation. Existing session ownership always wins.

    `allowed_tools=[]` gives a Claude or Kiro run no tools at all: an answer
    from the prompt alone, in one round trip. Codex cannot do this.

    `cancel_key`, if given, registers the underlying subprocess with
    `cancel()` under that key for exactly as long as this call is running --
    pass the same key to `cancel()` from another thread to interrupt this
    call in flight (see `bin/herald-telegram`'s `/stop`).

    There is no fallback between engines here. A rate limit, a timeout or a crash
    comes back as `ok=False` with the session id attached where one exists, so
    the caller can resume into the work that did happen rather than starting
    over on top of half-finished files -- on the same engine, since a
    session id means nothing to the other one.
    """
    if codex_account_preference is not None and (
            resolve_engine(engine) != 'codex' or lean or private is not None
            or _private_scratch() is not None):
        return Result(ok=False, engine=resolve_engine(engine), model=model,
                      error='A Codex account preference requires a non-private Codex conversation')
    if claude_account_preference is not None and (
            resolve_engine(engine) != "claude" or lean or private is not None
            or _private_scratch() is not None):
        return Result(ok=False, engine=resolve_engine(engine), model=model,
                      error="A Claude account preference requires a non-private Claude conversation")
    if claude_account is not None and (
            resolve_engine(engine) != "claude" or not lean or resume
            or private is not None or _private_scratch() is not None):
        return Result(ok=False, engine=resolve_engine(engine), model=model,
                      error="An explicit Claude probe account requires a fresh, non-private Claude lean call")
    if private is not None:
        if resolve_engine(engine) == "kiro":
            return Result(ok=False, engine="kiro", model=model,
                          error="Kiro private sessions are not supported; choose Claude or Codex.")
        reason = private_mod.unavailable()
        if reason:
            return Result(ok=False, engine=engine or "", model=model, error=reason)
        _private.scratch = Path(private)
        try:
            return think(prompt, label=label, model=model, cwd=cwd,
                         timeout=timeout, idle_timeout=idle_timeout,
                         allowed_tools=allowed_tools,
                         append_system_prompt="\n\n".join(
                             t for t in (append_system_prompt, private_mod.PROMPT) if t),
                         json_schema=json_schema, resume=resume,
                         permission_mode=permission_mode, add_dirs=add_dirs,
                         cancel_key=cancel_key, on_progress=on_progress,
                         engine=engine, effort=effort,
                         codex_transport=codex_transport, audio_paths=audio_paths)
        finally:
            _private.scratch = None
    _private.topic = cancel_key
    cwd = Path(cwd) if cwd else config.ROOT
    if engine is None and (label or "").startswith("cycle:"):
        engine = config.get("engines.cycle_engine")
    engine = resolve_engine(engine)
    if codex_transport not in ("exec", "app-server"):
        raise ValueError(f"unknown Codex transport {codex_transport!r}")
    # `timeout` is an absolute ceiling on the run; `idle_timeout` is how long
    # it may produce nothing at all before being treated as hung. The second
    # is the one that normally fires -- see the comment in _run_process.
    # 0 in the config means no ceiling at all, so only a missing argument
    # falls through to it.
    if timeout is None:
        timeout = config.get("engines.think_timeout_seconds", 7200)
    idle_timeout = idle_timeout or config.get("engines.think_idle_timeout_seconds", 900)
    block = f"engines.{engine}"
    # Explicit auto leaves the selected CLI's native effort default.
    effort = (None if isinstance(effort, str) and effort.strip().lower() == "auto" else
              normalize_effort(effort) or normalize_effort(config.get(f"{block}.effort")))
    if model is None:
        model = config.get(f"{block}.model")
    if audio_paths and (engine != "codex" or model != "gpt-6.3-astra" or codex_transport != "app-server"):
        raise ValueError("Audio input requires Codex app-server with gpt-6.3-astra")
    # Who decides what a Claude session may do without asking. Since 4 Oct 2026
    # this is Herald's `safety.engine_mode`, per surface: "auto" keeps Claude's
    # own classifier on top of Herald's guard; "herald" makes the guard
    # (lib/herald/safety.py) the only check, as it always was for Codex. An
    # explicit engines.claude.permission_mode still overrides everything.
    if not permission_mode:
        permission_mode = config.get(f"{block}.permission_mode")
    if not permission_mode:
        permission_mode = claude_permission_mode((label or "think").split(":", 1)[0])
    # Telegram conversations get Herald's session profile too (8 Dec 2026):
    # its prompt in place of Claude Code's, the fixed tool list, Herald's skills
    # only, no MCP servers. Cycles and collectors keep their own narrow
    # prompts and structured outputs, so only a free-form Telegram turn
    # qualifies. A resumed conversation reuses the prompt it started with, so
    # the profile reaches a topic from its next fresh session.
    profile_args = (herald_profile_args("telegram")
                    if engine == "claude" and not lean and not json_schema
                    and (label or "").split(":", 1)[0] == "telegram" else None)

    # The person's half, $HERALD_HOME, is always a working directory. The
    # repository reaches it through the `ledger` symlink, but Claude Code
    # resolves a symlink before its permission check, and from 2.1.280
    # (installed 22 Sep 2026) a write that resolves outside the working
    # directories needs approval. With no approval surface the approval is
    # refused, so every session silently lost the ability to write its own
    # memory: journal, state, commitments. Granting it here, once, is what
    # the architecture already assumed was true.
    add_dirs = list(add_dirs or [])
    home = str(config.HOME.resolve())
    if home not in add_dirs and not lean:
        add_dirs.append(home)

    def _run_launch(text: str, resume_id: str | None, timing: dict):
        if engine == "kiro":
            try:
                return _run_kiro(text, model=model, effort=effort, cwd=cwd,
                    timeout=timeout, idle_timeout=idle_timeout, resume=resume_id,
                    append_system_prompt=append_system_prompt, json_schema=json_schema,
                    allowed_tools=allowed_tools, permission_mode=permission_mode,
                    on_progress=on_progress, cancel_key=cancel_key, timing=timing, lean=lean)
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                return (1, {"is_error": True, "result": "Kiro launch failed: " + str(exc),
                            "session_id": resume_id}, None, "", "", False)
        if engine == "codex":
            from . import codex_accounts
            runner = _run_codex_app_server if codex_transport == "app-server" else _run_codex
            old_home = getattr(_private, 'codex_home', None)
            try:
                account = (codex_accounts.select(resume_id, codex_account_preference)
                           if not lean and _private_scratch() is None else None)
                if account:
                    _private.codex_home = account['home']
                    timing['codex_account'] = codex_accounts.identity(account)
                def account_progress(event):
                    if account and event.kind == 'session':
                        codex_accounts.bind(event.text, account)
                    if on_progress:
                        return on_progress(event)
                with capacity.chat_load(account, agent_scope.get()):
                    result = runner(
                        text, model=model, effort=codex_effort(effort), cwd=cwd,
                        timeout=timeout, idle_timeout=idle_timeout,
                        append_system_prompt=append_system_prompt, json_schema=json_schema,
                        resume=resume_id, permission_mode=permission_mode, add_dirs=add_dirs,
                        on_progress=account_progress if account else on_progress,
                        cancel_key=cancel_key, timing=timing,
                        **({"audio_paths": audio_paths} if audio_paths else {}),
                        **({"lean": True} if lean else {}))
                if account and isinstance(result[1], dict) and result[1].get('session_id'):
                    codex_accounts.bind(result[1]['session_id'], account)
                return result
            except (codex_accounts.AccountError, OSError, ValueError) as exc:
                return (1, {'is_error': True, 'result': 'Codex account selection failed: ' + str(exc),
                            'session_id': resume_id}, None, '', '', False)
            finally:
                _private.codex_home = old_home
        return _run_claude(
            text, model=model, effort=claude_effort(effort), cwd=cwd,
            timeout=timeout, idle_timeout=idle_timeout, allowed_tools=allowed_tools,
            append_system_prompt=append_system_prompt, json_schema=json_schema,
            resume=resume_id, permission_mode=permission_mode, add_dirs=add_dirs,
            on_progress=on_progress, cancel_key=cancel_key, timing=timing, lean=lean,
            profile_args=profile_args,
            **({"claude_account_preference": claude_account_preference} if claude_account_preference is not None else {}),
            **({"claude_account": claude_account} if claude_account is not None else {}))

    def _launch(text: str, resume_id: str | None, timing: dict):
        from .debugtrace import Trace  # noqa: PLC0415
        trace = None if _private_scratch() is not None else Trace(
            engine=engine, model=model, effort=effort, label=label, cwd=str(cwd),
            resume=resume_id, prompt=text, append_system_prompt=append_system_prompt)
        _private.debug_trace = trace
        _private.last_trace = trace.path if trace else None
        try:
            result = _run_launch(text, resume_id, timing)
            if trace:
                trace.emit("outcome", {"exit_code": result[0], "payload": result[1],
                                      "context_tokens": result[2], "cancelled": result[5]})
            return result
        finally:
            if trace:
                trace.close()
            _private.debug_trace = None

    started = time.monotonic()
    timing: dict = {}
    code, payload, context_tokens, out, stderr, cancelled = _launch(prompt, resume, timing)
    elapsed = int((time.monotonic() - started) * 1000)
    kiro_credits = None
    if engine == "kiro":
        from . import kiro
        receipt = timing.get("kiro_usage") or {}
        kiro_credits = receipt.get("credits")
        if kiro_credits is None:
            kiro_credits = (payload or {}).get("credits_used")
        if payload is not None:
            payload["credits_used"] = kiro_credits
        kiro.record_attempt(label=label, model=model,
            session_id=receipt.get("session_id") or (payload or {}).get("session_id") or _session_from_stream(out) or resume,
            credits=kiro_credits, turn_ids=receipt.get("turn_ids", []),
            outcome="cancelled" if cancelled else "timeout" if code == 124 else
                    "success" if code == 0 and payload and not payload.get("is_error") else "failed")

    if cancelled:
        # A deliberate interruption, not a failure, and worth telling apart
        # from "it broke" so a caller can say something calmer than
        # "That failed: exit -15".
        _record(timing=timing, label=label, engine=engine, model=model,
                duration_ms=elapsed, exit_code=code,
                error="cancelled by user")
        return Result(ok=False, engine=engine, model=model, duration_ms=elapsed,
                      error="cancelled by user", cancelled=True,
                      credits_used=kiro_credits,
                      session_id=_session_from_stream(out))

    # The empty-result anomaly is a claude-code CLI bug (see _is_anomalous);
    # Codex reports no cost at all, so its zero-cost half would fire on every
    # Codex run, and an empty final message from Codex is simply an empty
    # answer.
    anomalous = engine == "claude" and payload is not None and _is_anomalous(payload)

    if payload and not payload.get("is_error") and code == 0 and not anomalous:
        result, usage = _ok_result(payload, engine, model, payload.get("duration_ms", elapsed),
                                   context_tokens)
        if engine == "kiro":
            from . import kiro
            kiro.record(result, prompt, label)
        _record(timing=timing, label=label, engine=engine, model=model,
                session_id=result.session_id, duration_ms=result.duration_ms,
                cost_usd=result.cost_usd,
                input_tokens=usage.get("input_tokens"),
                output_tokens=usage.get("output_tokens"),
                cache_read=usage.get("cache_read_input_tokens"),
                cache_write=usage.get("cache_creation_input_tokens"),
                num_turns=payload.get("num_turns"), context_tokens=context_tokens,
                context_window=result.context_window, exit_code=0)
        return result

    if payload and not payload.get("is_error") and code == 0 and anomalous:
        # A clean-looking success with the payload itself empty or free --
        # see _is_anomalous's docstring. Never let this become a silent
        # "(no reply)" to whoever is waiting on the other end: log the raw
        # evidence, then retry once by asking the same session to resend
        # its last answer, the same way herald-telegram already retries once
        # on a stale --resume id rather than failing outright.
        _log_anomaly("first", label, model, resume, payload, out, stderr)
        _record(timing=timing, label=label, engine=engine, model=model,
                session_id=payload.get("session_id"), duration_ms=elapsed,
                num_turns=payload.get("num_turns"), context_tokens=context_tokens,
                exit_code=0,
                error="empty/zero-cost result on an ok run, retrying")

        retry_session = payload.get("session_id")
        if not retry_session:
            # Nothing to resume against -- can't ask it to resend anything.
            # By every other signal (is_error false, exit 0) this succeeded,
            # so return it rather than inventing a failure; the anomaly is
            # at least on record now instead of vanishing unnoticed.
            result, _ = _ok_result(payload, engine, model, payload.get("duration_ms", elapsed))
            return result

        nudge = ("Your last reply to my previous message did not reach me -- "
                 "a CLI transport issue lost it before I saw it. Resend the "
                 "final answer to that message now, in full. Do not repeat, "
                 "redo, or re-run any actions; only restate the text you "
                 "already produced.")
        r_started = time.monotonic()
        r_code, r_payload, r_ctx, r_out, r_err, r_cancelled = _launch(
            nudge, retry_session, timing)
        r_elapsed = int((time.monotonic() - r_started) * 1000)

        if r_cancelled:
            _record(timing=timing, label=label, engine=engine, model=model,
                    duration_ms=r_elapsed, exit_code=r_code,
                    error="cancelled by user (during empty-result retry)")
            return Result(ok=False, engine=engine, model=model,
                          duration_ms=elapsed + r_elapsed,
                          error="cancelled by user", cancelled=True)

        if r_payload and not r_payload.get("is_error") and r_code == 0 \
                and not _is_anomalous(r_payload):
            result, usage = _ok_result(r_payload, engine, model, elapsed + r_elapsed, r_ctx)
            _record(timing=timing, label=label, engine=engine, model=model,
                    session_id=result.session_id, duration_ms=r_elapsed,
                    cost_usd=result.cost_usd,
                    input_tokens=usage.get("input_tokens"),
                    output_tokens=usage.get("output_tokens"),
                    cache_read=usage.get("cache_read_input_tokens"),
                    cache_write=usage.get("cache_creation_input_tokens"),
                    num_turns=r_payload.get("num_turns"), context_tokens=r_ctx,
                    context_window=result.context_window, exit_code=0,
                    error="recovered after empty-result retry")
            return result

        # The retry didn't recover it either. Log it and fail honestly rather
        # than returning a second silent empty "ok" -- an explicit error at
        # least tells the caller (and, via send()'s fallback, the user) that
        # something is wrong, instead of reading as a turn that simply had
        # nothing to say.
        _log_anomaly("retry", label, model, retry_session, r_payload or {}, r_out, r_err)
        _record(timing=timing, label=label, engine=engine, model=model,
                duration_ms=r_elapsed, exit_code=r_code,
                error="retry also came back empty/anomalous")
        return Result(
            ok=False, engine=engine, model=model, duration_ms=elapsed + r_elapsed,
            session_id=retry_session,
            error=("the reply was lost to a claude-code CLI bug -- an empty "
                   "result field on an otherwise-successful turn (known "
                   "upstream issue, e.g. anthropics/claude-code#38805) -- and "
                   "a retry did not recover it. Any real work this turn did "
                   "should still have happened; check the session transcript "
                   "or git log directly."))

    # cswap emits a launch notice on stderr even when Claude returns a
    # structured failure. Do not let that notice hide the actual quota error.
    engine_error = (payload or {}).get("result") or (stderr or "").strip() or f"exit {code}"
    limited = _looks_rate_limited(code, payload, stderr)
    if limited:
        engine_error = f"{engine.capitalize()} is rate limited or out of quota: {engine_error}"
        if (payload or {}).get("stopped_tasks"):
            engine_error += "\nBackground commands stopped with it, their results unread: " + "; ".join(
                " ".join(t.split())[:200] for t in payload["stopped_tasks"])

    failed_session = (payload or {}).get('session_id') or _session_from_stream(out) or resume
    _record(timing=timing, label=label, engine=engine, model=model,
            duration_ms=elapsed, exit_code=code, session_id=failed_session,
            context_tokens=context_tokens, context_window=_context_window(payload or {}),
            input_tokens=((payload or {}).get('usage') or {}).get('input_tokens'),
            output_tokens=((payload or {}).get('usage') or {}).get('output_tokens'),
            cache_read=((payload or {}).get('usage') or {}).get('cache_read_input_tokens'),
            cache_write=((payload or {}).get('usage') or {}).get('cache_creation_input_tokens'),
            error=engine_error[:2000])
    # Carry the session id even though this failed. A timeout kills the
    # process, not the transcript -- the hours of work it did are still
    # there, and this is what lets the next turn resume into it instead
    # of starting over on top of half-finished files.
    return Result(ok=False, engine=engine, model=model, duration_ms=elapsed,
                  credits_used=kiro_credits,
                  session_id=failed_session,
                  rate_limited=limited, error=engine_error, context_tokens=context_tokens,
                  context_window=_context_window(payload or {}))



def interactive(engine: str | None = None) -> int:
    """A first-party terminal conversation with the selected provider."""
    engine = resolve_engine(engine)
    settings = config.engine_settings(engine)
    cmd = [settings.get("cmd") or engine]
    if engine == "kiro":
        from . import kiro
        name = kiro.profile()
        kiro.verify_workspace(name, config.ROOT)
        cmd += ["chat", "--v3", "--mode", "default", "--agent", name, "--trust-workspace"]
    if engine == "codex":
        cmd += ["--dangerously-bypass-hook-trust", "-c", 'project_doc_fallback_filenames=["CLAUDE.md"]']
        cmd += _codex_agent_args()
    if settings.get("model"):
        cmd += ["--model", settings["model"]]
    effort = normalize_effort(settings.get("effort"))
    if effort:
        if engine in ("claude", "kiro"):
            cmd += ["--effort", claude_effort(effort) if engine == "claude" else effort]
        else:
            cmd += ["-c", "model_reasoning_effort=" + json.dumps(codex_effort(effort))]
    return subprocess.call(cmd, cwd=config.ROOT, env=config.agent_env())
