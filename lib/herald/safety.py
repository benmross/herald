"""Herald's own safety rules, the same for every engine.

Until 4 Oct 2026 the machine-level half of Herald's safety was borrowed from
whichever engine ran the session. Claude Code's auto mode put a classifier in
front of every shell command and blocked exfiltration, `curl | bash`, force
pushes, destroying files that already existed, and edits to its own settings.
Codex had nothing comparable: it has always run with `danger-full-access` and
`approval_policy=never`, with `tools/guard.py` as its only check. So the same
request was refused on one engine and silently allowed on the other, and the
user could not change what either did without editing the engine's own flags.
The day this was written, auto mode refused (correctly, by its own lights) to let
Herald finish a feature its owner had asked for, and the owner switched the
Telegram sessions to `bypassPermissions` -- leaving Claude exactly where Codex
already was.

This module is what replaces the borrowed half. Every rule here is a setting
under `safety.rules` (`block`, `warn` or `off`), applies identically to Claude
and Codex because both run `tools/guard.py` as a PreToolUse hook, and can be
lifted for a few minutes by a tap (`herald safety allow <rule>`) when the user
really did ask for the thing.

The rules, and the failure each one is for:

    egress           files leaving the machine: copies to hosts that are not on
                     the allowlist, paste sites, raw sockets
    web_post         an HTTP request with a body to a host off the allowlist
    remote_exec      running code straight off the network (`curl ... | sh`).
                     A download read as data by a program written on the command
                     line (`curl ... | python3 -c`) is ordinary work
    tunnels          exposing this machine to the internet (ngrok, funnel,
                     `ssh -R`, reverse shells through /dev/tcp)
    secrets          printing or copying credential files
    git_destructive  force push to a main branch, deleting remote branches,
                     new remotes, and `reset --hard` or `clean -f` where they
                     would erase uncommitted work in a main checkout: the ways
                     to lose work that nothing else would catch
    protected_paths  deleting, moving or overwriting what already exists under
                     paths the user lists -- an archive with one copy -- and
                     deleting a whole project or ledger folder, here or over ssh
    self_protect     editing the guard, its hook registration, the engines'
                     settings, or Herald's own safety settings

**It is a tripwire, not a sandbox.** It reads the command the model wrote, and a
model set on getting past it can build the same command at runtime. What it
stops is the accident and the session that was talked into something by text it
read -- which in practice is how damage happens. The tap in red.py and in
`herald root` is the part that cannot be argued with; this is the part that
makes the obvious mistake impossible to make by accident.

**Pure and standard-library only.** `tools/guard.py` loads it by path before
every hooked tool call in every session, so it must import nothing from the
`herald` package (config, db) and must not be slow. The guard hands it the
already-merged settings.
"""

from __future__ import annotations

import fnmatch
import ipaddress
import os
import re
import shlex
from dataclasses import dataclass, field

RULES = ("egress", "web_post", "remote_exec", "tunnels", "secrets", "git_destructive",
         "protected_paths", "self_protect")
BLOCK, WARN, OFF = "block", "warn", "off"

NET_TOOLS = {"curl", "wget", "http", "https", "httpie", "xh", "aria2c"}
SHELLS = {"sh", "bash", "zsh", "dash", "ksh", "fish", "busybox"}
INTERPRETERS = SHELLS | {"python", "python3", "perl", "ruby", "node", "deno", "bun",
                         "php", "lua", "pwsh", "powershell"}
#: commands that only ever name a file, never print or send its contents
HARMLESS_ON_PATH = {"ls", "stat", "test", "[", "[[", "file", "chmod", "chown",
                    "touch", "mkdir", "realpath", "readlink", "dirname", "basename",
                    "du", "wc", "git", "herald"}
PASTE_HOSTS = ("pastebin.com", "paste.rs", "termbin.com", "0x0.st", "transfer.sh",
               "file.io", "ix.io", "sprunge.us", "hastebin.com", "dpaste.org",
               "dpaste.com", "ghostbin.", "paste.ee", "rentry.co", "catbox.moe",
               "bashupload.com", "temp.sh", "pastes.dev", "privatebin.")
TUNNEL_TOOLS = {"ngrok", "cloudflared", "lt", "localtunnel", "bore", "frpc",
                "zrok", "pinggy", "localxpose", "loclx", "tunnelto", "playit"}


@dataclass
class Settings:
    """The `safety` block of the merged config, with paths already expanded."""
    rules: dict = field(default_factory=dict)
    allow_hosts: list = field(default_factory=list)
    protected_paths: list = field(default_factory=list)
    secret_paths: list = field(default_factory=list)
    secret_exceptions: list = field(default_factory=list)   # readable, under a secret path
    whole_paths: list = field(default_factory=list)         # may not be deleted as a whole
    remote_whole_paths: list = field(default_factory=list)  # the same, on a machine reached by ssh
    protected_branches: list = field(default_factory=list)
    self_paths: list = field(default_factory=list)
    allowed: set = field(default_factory=set)       # rules lifted by a tap, now

    def mode(self, rule: str) -> str:
        if rule in self.allowed:
            return OFF
        rules = self.rules or {}
        # web_post was part of egress until 29 Dec 2026: an install that set
        # egress and has never heard of web_post keeps the mode it chose.
        m = rules.get(rule) or (rules.get("egress") if rule == "web_post" else None) or BLOCK
        return m if m in (BLOCK, WARN, OFF) else BLOCK


@dataclass
class Finding:
    rule: str
    what: str


# --------------------------------------------------------------------------
# Reading shell. Not a full parser: good enough to find the words that matter,
# and conservative where it cannot tell.
# --------------------------------------------------------------------------

def split_pipelines(text: str) -> list[list[str]]:
    """Pipelines of simple commands, split at unquoted ; & && || newlines and |.

    Quotes are respected so a `-c` script is not cut at its own semicolons.
    `$(...)` and `<(...)` bodies are kept inside the word they belong to and
    examined separately by `nested()`.
    """
    pipelines, pipe, buf = [], [], []
    quote, depth, i = None, 0, 0
    while i < len(text):
        ch = text[i]
        if quote:
            buf.append(ch)
            if ch == "\\" and quote == '"' and i + 1 < len(text):
                buf.append(text[i + 1]); i += 1
            elif ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch; buf.append(ch)
        elif ch == "\\" and i + 1 < len(text):
            buf.append(ch); buf.append(text[i + 1]); i += 1
        elif ch == "(" and i and text[i - 1] in "$<>":
            depth += 1; buf.append(ch)
        elif ch == ")" and depth:
            depth -= 1; buf.append(ch)
        elif depth:
            buf.append(ch)
        elif ch == "|" and text[i + 1:i + 2] != "|":
            pipe.append("".join(buf)); buf = []
        elif ch in ";&\n" or (ch == "|" and text[i + 1:i + 2] == "|"):
            if ch == "&" and text[i + 1:i + 2] == ">":      # &> redirect, not a split
                buf.append(ch); i += 1; continue
            if ch == "&" and i and text[i - 1] in "<>":     # >&2, <&0
                buf.append(ch); i += 1; continue
            pipe.append("".join(buf)); buf = []
            pipelines.append(pipe); pipe = []
            if text[i + 1:i + 2] in ("|", "&") and ch in "|&":
                i += 1
        else:
            buf.append(ch)
        i += 1
    pipe.append("".join(buf))
    pipelines.append(pipe)
    return [[s for s in p if s.strip()] for p in pipelines if any(s.strip() for s in p)]


def nested(text: str) -> list[str]:
    """Bodies of $(...), <(...), >(...) and backticks, one level deep."""
    out = []
    for m in re.finditer(r"[$<>]\(", text):
        start, depth, j = m.end(), 1, m.end()
        while j < len(text) and depth:
            depth += {"(": 1, ")": -1}.get(text[j], 0)
            j += 1
        out.append(text[start:j - 1])
    out += re.findall(r"`([^`]*)`", text)
    return out


def words(segment: str) -> list[str]:
    try:
        return shlex.split(segment, comments=True, posix=True)
    except ValueError:
        return segment.split()


ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
WRAPPERS = {"sudo", "doas", "env", "nice", "nohup", "time", "timeout", "stdbuf",
            "ionice", "command", "builtin", "exec", "xargs", "watch", "chronic",
            "unbuffer", "setsid", "flock"}


def argv(segment: str) -> list[str]:
    """The words of a simple command, with leading VAR=x and wrappers removed."""
    w = words(segment)
    while w:
        head = os.path.basename(w[0])
        if ASSIGN.match(w[0]):
            w = w[1:]
        elif head in WRAPPERS:
            w = w[1:]
            # drop the wrapper's own options and, for timeout, its duration
            while w and (w[0].startswith("-") or (head == "timeout" and w[0][:1].isdigit())):
                w = w[1:]
        else:
            break
    return w


def prog(w: list[str]) -> str:
    return os.path.basename(w[0]) if w else ""


def inner_scripts(w: list[str]) -> list[str]:
    """Shell handed to a shell: `bash -c '...'`, `eval '...'`, `ssh host '...'`."""
    p = prog(w)
    if p in SHELLS and "-c" in w[1:]:
        k = w.index("-c")
        if k + 1 < len(w):
            return [w[k + 1]]
    if p == "eval" and len(w) > 1:
        return [" ".join(w[1:])]
    return []


def heredocs(command: str) -> list[tuple[str, str]]:
    out = []
    for m in re.finditer(r"([^\n|;&]*?)<<-?\s*(['\"]?)(\w+)\2[^\n]*\n", command):
        lead, tag = m.group(1), m.group(3)
        end = re.search(rf"^\s*{re.escape(tag)}\s*$", command[m.end():], re.M)
        body = command[m.end(): m.end() + end.start()] if end else command[m.end():]
        out.append((lead, body))
    return out


def all_commands(command: str, _depth: int = 0) -> list[list[list[str]]]:
    """Every pipeline in a command line, recursing into -c, eval, $() and
    heredocs fed to a shell. Each pipeline is a list of argv lists."""
    if _depth > 4:
        return []
    outside = command
    extra: list[str] = []
    for lead, body in heredocs(command):
        if body:
            outside = outside.replace(body, "\n")
        if prog(argv(lead)) in SHELLS:
            extra.append(body)
    result = []
    for pipeline in split_pipelines(outside):
        result.append([argv(seg) for seg in pipeline])
        for seg in pipeline:
            for body in nested(seg):
                extra.append(body)
            for script in inner_scripts(argv(seg)):
                extra.append(script)
    for body in extra:
        result += all_commands(body, _depth + 1)
    return result


_LITERAL = r"[\w@%+=:,./~$\[\]-]+"
_ASSIGNED = re.compile(
    r"(?:^|[\s;&(])([A-Za-z_]\w*)=(?:\"([^\"]*)\"|'([^']*)'|([^\s;&|\"')]*))(?=$|[\s;&|)])")


def substitute(command: str) -> str:
    """The command with variables it sets itself filled in.

    `M=me@mini; scp x $M:` names its destination as plainly as `scp x me@mini:`
    does. Only a plain value, set once, is used: anything computed, or set
    twice, stays a variable, and the rules treat it as unknown."""
    seen: dict[str, set] = {}
    for m in _ASSIGNED.finditer(command):
        seen.setdefault(m.group(1), set()).add(next((g for g in m.groups()[1:] if g is not None), ""))
    for m in re.finditer(r"\b(?:for|read(?:\s+-\w+)*)\s+([A-Za-z_]\w*)", command):
        seen.setdefault(m.group(1), set()).update(("", "loop"))
    known = {k: next(iter(v)) for k, v in seen.items() if len(v) == 1}
    known = {k: v for k, v in known.items() if re.fullmatch(_LITERAL, v)}
    if not known:
        return command
    fill = lambda m: known.get(m.group(1) or m.group(2), m.group(0))  # noqa: E731
    for _ in range(3):                                  # A=x; B=$A/y
        done = re.sub(r"\$(?:\{([A-Za-z_]\w*)\}|([A-Za-z_]\w*))", fill, command)
        if done == command or len(done) > 200_000:
            break
        command = done
    return command


SSH_VALUED = set("BbcDEeFIiJLlmOoPpQRSWw")


def ssh_command(w: list[str]) -> tuple[list[str], str] | None:
    """(`ssh options host`, what it runs there); "" for a bare login."""
    if prog(w) != "ssh":
        return None
    i = 1
    while i < len(w) and w[i].startswith("-"):
        i += 2 if len(w[i]) == 2 and w[i][1] in SSH_VALUED else 1
    rest = []
    for a in w[i + 1:]:
        if a.startswith("<<"):
            break
        rest.append(a)
    return w[:i + 1], " ".join(rest)


REMOTE_HOME = "/HOME"
KEYWORDS = {"do", "then", "else", "elif", "if", "while", "until", "!", "{"}


def unresolved(path: str) -> bool:
    return "$" in path or "`" in path


def remote_norm(path: str, cwd: str | None) -> str | None:
    """A path on another machine, with that user's home written as /HOME."""
    p = re.sub(r"^(~|\$HOME|\$\{HOME\})(?=/|$)", REMOTE_HOME, path)
    p = re.sub(r"^/(home|Users)/(?!Shared(/|$))[^/$*]+(?=/|$)", REMOTE_HOME, p)
    if p.startswith(("$", "`")):
        return None
    if not p.startswith("/"):
        if cwd is None:
            return None
        p = cwd + "/" + p
    return os.path.normpath(p)


@dataclass
class Step:
    """One simple command, where it runs, and whether that is over ssh."""
    w: list
    segment: str
    cwd: str | None         # None: a `cd` whose target cannot be read
    remote: list | None = None      # the `ssh ... host` it runs through


def walk(command: str, cwd: str | None, remote: list | None = None, _depth: int = 0) -> list[Step]:
    """Every simple command in order, following `cd`, subshells, `bash -c`,
    heredocs fed to a shell, and what `ssh host` runs on the other side."""
    if _depth > 4:
        return []
    out: list[Step] = []
    bodies = heredocs(command)
    outside = command
    for _, body in bodies:
        if body:
            outside = outside.replace(body, "\n")
    stack: list[str | None] = []
    for pipeline in split_pipelines(outside):
        for seg in pipeline:
            text = seg.strip()
            while text.startswith("("):
                stack.append(cwd)
                text = text[1:].lstrip()
            closing = 0
            while text.endswith(")") and text.count(")") > text.count("("):
                closing += 1
                text = text[:-1].rstrip()
            w = argv(text)
            while w and w[0] in KEYWORDS:
                w = argv(" ".join(shlex.quote(x) for x in w[1:]))
            p = prog(w)
            if p in ("cd", "pushd"):
                to = next((a for a in w[1:] if a == "-" or not a.startswith("-")), "~")
                if to == "-":
                    cwd = None
                elif remote:
                    cwd = remote_norm(to, cwd)
                else:
                    to = os.path.expandvars(os.path.expanduser(to))
                    cwd = None if unresolved(to) or (cwd is None and not os.path.isabs(to)) \
                        else norm(to, cwd or "/")
            elif p == "popd":
                cwd = None
            elif w:
                out.append(Step(w, text, cwd, remote))
            over = ssh_command(w)
            for script in inner_scripts(w) + nested(text):
                out += walk(script, cwd, remote, _depth + 1)
            if over and over[1]:
                out += walk(over[1], REMOTE_HOME, over[0], _depth + 1)
            if re.search(r"(?<!<)<<-?\s*['\"]?\w", text) and bodies:
                _, body = bodies.pop(0)
                if over is not None:
                    out += walk(body, REMOTE_HOME, over[0], _depth + 1)
                elif p in SHELLS:
                    out += walk(body, cwd, remote, _depth + 1)
            for _ in range(min(closing, len(stack))):
                cwd = stack.pop()
    return out


# --------------------------------------------------------------------------
# Paths and hosts
# --------------------------------------------------------------------------

def norm(path: str, cwd: str) -> str:
    p = os.path.expandvars(os.path.expanduser(path))
    if not os.path.isabs(p):
        p = os.path.join(cwd, p)
    return os.path.normpath(p)


def under(path: str, roots: list[str]) -> str | None:
    """The root `path` falls under, following symlinks on both sides."""
    cands = {path}
    try:
        cands.add(os.path.realpath(path))
    except OSError:
        pass
    for root in roots:
        for r in {root, os.path.realpath(root)}:
            for c in cands:
                if any(ch in r for ch in "*?["):
                    if fnmatch.fnmatch(c, r) or fnmatch.fnmatch(c, r.rstrip("/") + "/*"):
                        return root
                elif c == r or c.startswith(r.rstrip("/") + "/"):
                    return root
    return None


def path_args(w: list[str], cwd: str) -> list[str]:
    out = []
    for a in w[1:]:
        if a.startswith("-") and "=" in a:
            a = a.split("=", 1)[1]
        elif a.startswith("-"):
            continue
        if a.startswith("@"):                       # curl -d @file
            a = a[1:]
        if "/" in a or a.startswith("~") or a.startswith("."):
            out.append(norm(a, cwd))
        elif a and not a.startswith("$"):
            out.append(norm(a, cwd))
    return out


HOST_RE = re.compile(r"^(?:[a-z][a-z0-9+.-]*://)?(?:[^@/\s]+@)?([^/:\s?#\]]+|\[[^\]]+\])")


def host_of(arg: str) -> str | None:
    if arg.startswith("-") or arg.startswith("@") or not arg:
        return None
    m = HOST_RE.match(arg.lower())
    if not m:
        return None
    h = m.group(1).strip("[]")
    return h if ("." in h or h == "localhost" or ":" in h) else None


def host_allowed(host: str, allow: list[str]) -> bool:
    host = host.lower().rstrip(".")
    try:
        ip = ipaddress.ip_address(host)
        # Link-local is private by Python's reckoning but includes the cloud
        # metadata endpoint, 169.254.169.254: never a safe destination.
        if ip.is_link_local:
            return False
        if ip.is_loopback or ip.is_private or ip in ipaddress.ip_network("100.64.0.0/10"):
            return True
    except ValueError:
        pass
    if host == "localhost" or host.endswith(".local") or host.endswith(".ts.net"):
        return True
    for pat in allow:
        pat = pat.lower()
        if host == pat or fnmatch.fnmatch(host, pat) or host.endswith("." + pat):
            return True
    return False


# --------------------------------------------------------------------------
# The rules. Each takes the parsed command and returns findings.
# --------------------------------------------------------------------------

#: curl options that take a value, so the value is never read as a host
CURL_VALUED = {"-o", "--output", "-H", "--header", "-A", "--user-agent", "-e", "--referer",
               "-w", "--write-out", "-m", "--max-time", "-u", "--user", "-b", "--cookie",
               "-c", "--cookie-jar", "-d", "-F", "--form", "--form-string", "--json",
               "-X", "--request", "-T", "--upload-file", "-r", "--range", "-K", "--config",
               "--data", "--data-raw", "--data-binary", "--data-ascii", "--data-urlencode",
               "--connect-timeout", "--retry", "--retry-delay", "--cacert", "-E", "--cert",
               "--key", "-D", "--dump-header", "--resolve", "-x", "--proxy"}


def _short(a: str, letters: str) -> str | None:
    """The letter of a bundled short option (`-sXPOST`, `-sG`) if it is one of these."""
    if not re.match(r"^-[A-Za-z]", a) or a.startswith("--"):
        return None
    for ch in a[1:]:
        if ch in letters:
            return ch
        if "-" + ch in CURL_VALUED or not ch.isalpha():
            return None
    return None


def _curl_sends(w: list[str]) -> bool:
    p = prog(w)
    flags = " ".join(a for a in w[1:] if a.startswith("-"))
    if p == "curl":
        # -G puts the data in the address of an ordinary GET: a search, not an
        # upload, unless the data comes out of a file.
        if any(a == "--get" or _short(a, "G") for a in w[1:]) and \
                not any("@" in w[i + 1] for i, a in enumerate(w[:-1])
                        if a == "-d" or a.startswith("--data")) and \
                not any(a.startswith(("--form", "--upload-file", "--json", "--data")) and "@" in a
                        or _short(a, "FT") for a in w[1:]):
            return False
        if re.search(r"(^|\s)(-d|-F|-T|--data\S*|--form\S*|--upload-file|--json)(\s|=|$)",
                     " " + flags + " "):
            return True
        for i, a in enumerate(w):
            if a in ("-X", "--request") and i + 1 < len(w) and \
                    w[i + 1].upper() in ("POST", "PUT", "PATCH"):
                return True
            if re.match(r"^-[a-zA-Z]*[dFT]$", a) and not a.startswith("--"):
                return True
            if re.match(r"^-X(POST|PUT|PATCH)$", a, re.I):
                return True
    if p == "wget":
        return bool(re.search(r"--(post-data|post-file|body-data|body-file|method=(post|put|patch))",
                              flags, re.I))
    if p in ("http", "https", "httpie", "xh"):
        rest = [a for a in w[1:] if not a.startswith("-")]
        if rest and rest[0].upper() in ("POST", "PUT", "PATCH"):
            return True
        return any(re.match(r"^[^=:/]+(=|:=|@)", a) for a in rest[1:])
    return False


def _hosts(w: list[str]) -> list[str]:
    """Hosts a command names, leaving out the values of curl's own options."""
    out, i, curl = [], 1, prog(w) == "curl"
    while i < len(w):
        a = w[i]
        if curl and (a in CURL_VALUED or re.match(r"^-[a-zA-Z]+$", a) and "-" + a[-1] in CURL_VALUED
                     and not any("-" + c in CURL_VALUED for c in a[1:-1])):
            i += 2
            continue
        h = host_of(a)
        if h:
            out.append(h)
        i += 1
    return out


def rule_egress(cmds, cwd, s: Settings) -> list[Finding]:
    out = []
    for pipeline in cmds:
        for w in pipeline:
            p = prog(w)
            hosts = _hosts(w)
            if any(any(ph in h for ph in PASTE_HOSTS) for h in hosts):
                out.append(Finding("egress", f"`{p}` to a paste or file-sharing site"))
                continue
            if p in NET_TOOLS and _curl_sends(w):
                bad = [h for h in hosts if not host_allowed(h, s.allow_hosts)]
                if "169.254.169.254" in bad:
                    out.append(Finding("egress", f"`{p}` sending data to the cloud metadata address"))
                elif bad or not hosts:
                    out.append(Finding("web_post", f"`{p}` sending data to {', '.join(bad) or 'an unknown host'}"))
            elif p in ("nc", "ncat", "netcat", "socat", "telnet"):
                bad = [h for h in hosts if not host_allowed(h, s.allow_hosts)]
                if bad:
                    out.append(Finding("egress", f"raw socket to {', '.join(bad)}"))
            elif p in ("scp", "rsync", "sftp", "rclone"):
                # The destination is the last argument; copying *to* a remote.
                dest = [a for a in w[1:] if not a.startswith("-")]
                if dest and re.match(r"^[^/]*[^\\]:", dest[-1]) and not dest[-1].startswith("/"):
                    if p == "rclone":
                        out.append(Finding("egress", "rclone copy to a remote"))
                    else:
                        h = dest[-1].split(":", 1)[0].split("@")[-1]
                        if not host_allowed(h, s.allow_hosts):
                            out.append(Finding("egress", f"`{p}` copying to {h}"))
            elif p == "gh" and w[1:3] == ["gist", "create"]:
                out.append(Finding("egress", "creating a gist"))
    return out


_FETCH = r"(?:<\(|\$\(|`)\s*(?:curl|wget)\b"


def _program(w: list[str]) -> tuple[str, str]:
    """Where an interpreter gets its program: ("stdin", ""), ("inline", code)
    or ("file", path)."""
    p, a = prog(w), w[1:]
    if p == "eval":
        return "inline", " ".join(a)
    if any(x.startswith("<") and not x.startswith("<(") for x in a):
        return "file", ""                       # a heredoc or redirect, not the pipe
    for i, x in enumerate(a):
        if x in ("-", "/dev/stdin") or (p in SHELLS and re.fullmatch(r"-[a-z]*s", x)):
            return "stdin", ""
        if x == "-m":
            return "file", a[i + 1] if i + 1 < len(a) else ""
        if p in ("source", ".") or not x.startswith("-"):
            return "file", x
        if re.fullmatch(r"-[A-Za-z]*[ce]", x) or x in ("--eval", "--print", "-p", "-r") and p in ("node", "bun", "php"):
            return "inline", a[i + 1] if i + 1 < len(a) else ""
    return "stdin", ""


def _runs_input(w: list[str]) -> bool:
    """Would this interpreter run what is piped into it, or only read it?"""
    kind, code = _program(w)
    if kind == "inline" and prog(w) in SHELLS:
        first = next(iter(all_commands(code)), [[]])
        return bool(first and first[0] and prog(first[0]) in INTERPRETERS | {"source", "."}
                    and _runs_input(first[0]))
    if kind == "inline":
        return bool(re.search(r"(?<![.\w])(exec|eval)\s*\(", code))
    return kind == "stdin"


def rule_remote_exec(cmds, cwd, s: Settings) -> list[Finding]:
    out = []
    for pipeline in cmds:
        fetched = False
        for w in pipeline:
            p = prog(w)
            runs = p in INTERPRETERS or p in ("source", ".")
            if fetched and runs and _runs_input(w):
                out.append(Finding("remote_exec", f"output of a download run by `{p}`"))
            if p in NET_TOOLS or (p in ("python", "python3") and "urllib" in " ".join(w)):
                fetched = True
            # base64 -d | sh: the decoded text is code nobody read
            if (p == "base64" and any(a in ("-d", "--decode", "-D") for a in w)) or \
                    (p == "xxd" and "-r" in w) or (p == "openssl" and "-d" in w):
                fetched = True
            # bash <(curl ...), source <(wget ...), sh -c "$(curl ...)"
            if runs or p == "eval":
                kind, code = _program(w)
                start = r"(?:^|[;&|\n])\s*" if p in SHELLS | {"eval"} else r"^\s*"
                if re.search(start + _FETCH, code):
                    out.append(Finding("remote_exec", f"`{p}` running a download"))
    return out


def rule_tunnels(cmds, cwd, s: Settings, raw: str) -> list[Finding]:
    out = []
    if re.search(r"/dev/(tcp|udp)/", raw):
        out.append(Finding("tunnels", "a /dev/tcp socket (the shape of a reverse shell)"))
    for pipeline in cmds:
        for w in pipeline:
            p = prog(w)
            if p in TUNNEL_TOOLS and not (p == "cloudflared" and "tunnel" not in w):
                out.append(Finding("tunnels", f"`{p}` exposes this machine to the internet"))
            elif p == "tailscale" and "funnel" in w:
                out.append(Finding("tunnels", "tailscale funnel publishes to the internet"))
            elif p in ("ssh", "autossh") and any(a == "-R" or a.startswith("-R") for a in w[1:]):
                out.append(Finding("tunnels", "ssh -R opens a port on a remote host into this one"))
            elif p in ("nc", "ncat", "netcat") and any(a in ("-e", "-c") or a.startswith("--exec")
                                                       or a.startswith("--sh-exec") for a in w):
                out.append(Finding("tunnels", f"`{p}` handing a shell to the network"))
            elif p == "socat" and re.search(r"exec:|system:", " ".join(w).lower()):
                out.append(Finding("tunnels", "socat attaching a program to a socket"))
    return out


def secret_hit(path: str, s: Settings) -> str | None:
    """The secret path this falls under, unless it is a file there that holds
    no credential: ssh's own config, a public key, a session's saved output.
    What it links to must be on the exception list too, or not secret at all:
    claude-swap's `projects` folders are links into ~/.claude/projects."""
    hit = under(path, s.secret_paths)
    if hit and s.secret_exceptions:
        real = os.path.realpath(path)
        listed = lambda p: any(fnmatch.fnmatch(p, e) for e in s.secret_exceptions)  # noqa: E731
        if listed(path) and (listed(real) or not under(real, s.secret_paths)):
            return None
    return hit


def rule_secrets(cmds, cwd, s: Settings, raw: str = "") -> list[Finding]:
    out = []
    for m in re.finditer(r"(?<![<])<\s*([^\s;&|<>()]+)", raw):
        tgt = norm(m.group(1).strip("'\""), cwd)
        if secret_hit(tgt, s):
            out.append(Finding("secrets", f"reading {tgt}, a credential file, by redirection"))
    for pipeline in cmds:
        for w in pipeline:
            p = prog(w)
            if not w or p in HARMLESS_ON_PATH:
                continue
            for path in path_args(w, cwd):
                hit = secret_hit(path, s)
                if not hit and _writes_to(w, path, cwd):
                    hit = under(path, s.secret_paths)       # the exception is for reading
                if hit:
                    out.append(Finding("secrets", f"`{p}` on {path}, a credential file"))
                    break
    return out


def _git(cwd: str, *args: str) -> str | None:
    import subprocess  # noqa: PLC0415
    try:
        r = subprocess.run(["git", "-C", cwd, *args], capture_output=True, text=True, timeout=3,
                           env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout if r.returncode == 0 else None


def _would_lose(cwd: str | None, untracked: bool = False) -> bool:
    """Does this checkout hold uncommitted work somebody may want? A linked
    worktree belongs to the session that made it, so resetting one is fine.
    When it cannot be read, the answer is yes."""
    if cwd is None:
        return True
    if not os.path.isdir(cwd):
        return False                    # made by this same command: nothing in it yet
    where = _git(cwd, "rev-parse", "--absolute-git-dir")
    if where is None:
        return True
    if ".git/worktrees/" in where:
        return False
    state = _git(cwd, "status", "--porcelain", "--untracked-files=" + ("normal" if untracked else "no"))
    if state is None:
        return True
    lines = state.splitlines()
    return any(x.startswith("??") for x in lines) if untracked else bool(lines)


def _push_problem(rest: list[str], cwd: str | None, s: Settings) -> str | None:
    """What makes a push destructive, or None. Replacing a side branch is how
    a rebased branch is updated; replacing main loses other people's work."""
    flags, names, i = [], [], 0
    while i < len(rest):
        a = rest[i]
        if a in ("-o", "--push-option", "--receive-pack", "--exec"):
            i += 2
            continue
        (flags if a.startswith("-") else names).append(a)
        i += 1
    short = "".join(a[1:] for a in flags if re.fullmatch(r"-[a-zA-Z]+", a))
    if "d" in short or any(a in ("--delete", "--mirror", "--prune") for a in flags) or \
            any(a.startswith(":") for a in names):
        return "deleting branches on the remote"
    if any(re.match(r"^(https?://|git@|ssh://)", a) for a in names):
        return "push to a URL rather than a configured remote"
    forced = "f" in short or any(a.startswith("--force") for a in flags)
    refs = names[1:]
    if not forced:
        refs = [r for r in refs if r.startswith("+")]
        if not refs:
            return None
    if any(a in ("--all", "--branches", "--tags") for a in flags):
        return "force push of every branch or tag"
    remote = names[0] if names else "origin"
    main = set(s.protected_branches or ("main", "master"))
    head = _git(cwd, "symbolic-ref", "--short", f"refs/remotes/{remote}/HEAD") if cwd else None
    if head:
        main.add(head.strip().split("/", 1)[-1])
    for ref in refs or ["HEAD"]:
        dst = ref.lstrip("+").rsplit(":", 1)[-1]
        if dst in ("HEAD", "@"):
            dst = ((_git(cwd, "symbolic-ref", "--short", "HEAD") if cwd else None) or "").strip()
            if not dst:
                return "force push of a branch that could not be read"
        dst = dst.removeprefix("refs/heads/")
        if unresolved(dst) or "*" in dst:
            return "force push of a branch that could not be read"
        if dst in main:
            return f"force push to {dst}"
        if dst.startswith("refs/") or re.match(r"^v?\d", dst) or \
                (cwd and _git(cwd, "show-ref", "--verify", f"refs/tags/{dst}")):
            return f"force push of the tag {dst}"
    return None


def rule_git(steps: list[Step], s: Settings) -> list[Finding]:
    out = []
    add = lambda what: out.append(Finding("git_destructive", what))  # noqa: E731
    for st in steps:
        # What ssh runs is read only for whole-folder deletion (rule_paths).
        if st.remote or prog(st.w) != "git":
            continue
        args, cwd = list(st.w[1:]), st.cwd
        while args and args[0].startswith("-"):         # git -C dir, -c k=v
            if args[0] == "-C" and len(args) > 1:
                to = os.path.expandvars(os.path.expanduser(args[1]))
                cwd = None if unresolved(to) or (cwd is None and not os.path.isabs(to)) \
                    else norm(to, cwd or "/")
            elif args[0].startswith(("--git-dir", "--work-tree")):
                cwd = None
            args = args[2:] if args[0] in ("-C", "-c", "--git-dir", "--work-tree") else args[1:]
        if not args:
            continue
        sub, rest = args[0], []
        words_left = iter(args[1:])
        for a in words_left:                            # `2>&1`, `> file`
            if re.match(r"^(\d*|&)[<>]", a):
                if re.fullmatch(r"(\d*|&)[<>]+", a):
                    next(words_left, None)
                continue
            rest.append(a)
        short = "".join(a[1:] for a in rest if re.fullmatch(r"-[a-zA-Z]+", a))
        if sub == "reset" and "--hard" in rest:
            if _would_lose(cwd):
                add("git reset --hard discards uncommitted work in a main checkout")
        elif sub == "clean" and ("f" in short or "--force" in rest):
            if "n" not in short and "--dry-run" not in rest and \
                    (_would_lose(cwd, untracked=True) or
                     "x" in short.lower() and _would_lose_ignored(cwd)):
                add("git clean -f deletes untracked files in a main checkout")
        elif sub in ("checkout", "restore") and "." in rest:
            staged = sub == "restore" and ("--staged" in rest or "S" in short) and \
                not ("--worktree" in rest or "W" in short)
            if not staged and _would_lose(cwd):
                add(f"git {sub} . discards every local change in a main checkout")
        elif sub == "stash" and rest[:1] in (["drop"], ["clear"]):
            add(f"git stash {rest[0]} deletes stashed work")
        elif sub == "push":
            problem = _push_problem(rest, cwd, s)
            if problem:
                add(problem)
        elif sub == "remote" and rest[:1] in (["add"], ["set-url"]):
            add(f"git remote {rest[0]} changes where pushes go")
        elif sub in ("filter-branch", "filter-repo"):
            add(f"git {sub} rewrites history")
        elif sub == "branch" and "-D" in rest:
            add("git branch -D deletes unmerged work")
    return out


def _would_lose_ignored(cwd: str | None) -> bool:
    """Ignored files (a config, a local database) are in no commit at all."""
    if cwd is None:
        return True
    if not os.path.isdir(cwd):
        return False
    where = _git(cwd, "rev-parse", "--absolute-git-dir")
    return where is None or ".git/worktrees/" not in where


DELETERS = {"rm", "rmdir", "shred", "unlink", "truncate", "srm", "wipe"}


def _write_targets(w: list[str], segment: str, cwd: str) -> tuple[list[str], list[str]]:
    """(paths this command removes or replaces, paths it writes into)."""
    p = prog(w)
    gone, written = [], []
    if p in DELETERS:
        gone += path_args(w, cwd)
    elif p == "mv":
        paths = path_args(w, cwd)
        if paths:
            gone += paths[:-1]             # sources disappear
            written.append(paths[-1])
    elif p in ("cp", "install", "ln"):
        paths = path_args(w, cwd)
        if paths:
            written.append(paths[-1])
    elif p == "rsync":
        paths = path_args(w, cwd)
        if paths:
            written.append(paths[-1])
            if any(a.startswith("--delete") or a == "--remove-source-files" for a in w):
                gone.append(paths[-1])
    elif p == "find" and ("-delete" in w or any(a in ("rm", "/bin/rm") for a in w)):
        gone += [norm(a, cwd) for a in w[1:2] if not a.startswith("-")] or [cwd]
    elif p == "dd":
        gone += [norm(a[3:], cwd) for a in w if a.startswith("of=")]
    elif p == "sed" and any(a == "-i" or a.startswith("-i") or a.startswith("--in-place") for a in w):
        written += path_args(w, cwd)[1:] if len(path_args(w, cwd)) > 1 else []
    elif p == "tee":
        written += path_args(w, cwd)
    elif p in ("chmod", "chown", "chattr") and w[1:2] and (w[1].startswith("-R") or "R" in w[1][1:2]):
        written += path_args(w, cwd)[1:]
    # redirections: > file, >> file, &> file
    for m in re.finditer(r"(?<![<0-9&])(?:[12&]?>{1,2})\|?\s*([^\s;&|<>]+)", segment):
        tgt = m.group(1).strip("'\"")
        if tgt.startswith("&") or tgt == "/dev/null" or tgt.startswith("/dev/"):
            continue
        written.append(norm(tgt, cwd))
    return gone, written


def _writes_to(w: list[str], path: str, cwd: str) -> bool:
    """Is `path` something this command changes? `>` survives as a word."""
    if any(a.startswith((">", "1>", "2>", "&>")) for a in w[1:]):
        return True
    gone, written = _write_targets(w, "", cwd)
    return path in gone + written


def _parts(path: str) -> list[str]:
    return [x for x in path.split("/") if x]


def _covers(target: str, pattern: str) -> bool:
    """Would removing `target` remove the folder `pattern` names, or one it
    matches? True for that folder and for anything above it. A variable in
    the target stands for any name."""
    t, p = _parts(target), _parts(pattern)
    if len(t) > len(p):
        return False
    for a, b in zip(t, p):
        if fnmatch.fnmatchcase(a, b):
            continue
        if ("*" in a or "$" in a) and fnmatch.fnmatchcase(b, re.sub(r"\$\{?\w+\}?", "*", a)):
            continue
        return False
    return True


def _whole_targets(w: list[str]) -> list[str]:
    """Folders a command deletes outright, as written."""
    p = prog(w)
    if p == "rm":
        opts = [a for a in w[1:] if a.startswith("-")]
        if any(a == "--recursive" or re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*", a) for a in opts):
            return [a for a in w[1:] if not a.startswith("-")]
        return []
    if p == "find" and ("-delete" in w or any(os.path.basename(a) == "rm" for a in w)):
        # A find with a filter removes some files; without one, everything.
        if any(re.match(r"^-(i?name|i?path|i?regex|type|size|empty|[acm]min|[acm]time|newer|user|perm)", a)
               for a in w):
            return []
        roots = []
        for a in w[1:]:
            if a.startswith(("-", "(", "!")):
                break
            roots.append(a)
        return roots or ["."]
    return []


def _remote_repos(ssh: list[str], paths: list[str]) -> bool:
    """Does any of these folders on the other machine hold a git repository,
    itself or one folder down?

    Sessions make and clear scratch copies beside real projects there all the
    time (about forty in the 45 days this was tested against), and only the
    machine itself can tell the two apart. Asked only when a command would
    delete such a folder. No answer counts as yes."""
    import subprocess  # noqa: PLC0415
    tests = []
    for path in paths:
        path = re.sub(r"\$\{?\w+\}?", "*", path)
        if not re.fullmatch(r"[\w@%+=:,./*? -]+", path):
            return True
        path = path.removeprefix(REMOTE_HOME + "/").replace(" ", "\\ ")
        tests.append(f"find {path} -maxdepth 2 -name .git")
    try:
        r = subprocess.run([*ssh[:1], "-o", "BatchMode=yes", "-o", "ConnectTimeout=4", *ssh[1:],
                            # sh, because zsh gives up on a pattern matching nothing
                            "sh -c '{ " + "; ".join(tests) + "; } 2>/dev/null; echo asked'"],
                           capture_output=True, text=True, timeout=7, stdin=subprocess.DEVNULL)
    except (OSError, subprocess.SubprocessError):
        return True
    lines = r.stdout.splitlines()
    return "asked" not in lines or any(x.endswith("/.git") for x in lines)


def rule_whole(steps: list[Step], s: Settings) -> list[Finding]:
    """Deleting a whole project, the ledger, or a drive: the mistake of a
    session that is wrong about where it is or what it was asked to clear."""
    import glob  # noqa: PLC0415
    out = []
    for st in steps:
        ask: list[tuple[str, str]] = []             # remote folders to look at
        for raw in _whole_targets(st.w):
            inside = re.sub(r"/(\*|\.\[!\.\]\*|\.)$", "", raw) if raw not in ("*", ".") else "."
            tries = {raw, inside}
            hit = None
            if st.remote:
                roots = [remote_norm(x, "/") for x in s.remote_whole_paths]
                for t in tries:
                    path = remote_norm(t, st.cwd)
                    over = [r for r in roots if r and path and _covers(path, r)]
                    if any(len(_parts(path)) < len(_parts(r)) or "*" not in r for r in over):
                        hit = path
                    elif over:
                        ask.append((raw, path))
                where = " on another machine"
            else:
                for t in tries:
                    t = os.path.expandvars(os.path.expanduser(t))
                    if t.startswith(("$", "`")) or (st.cwd is None and not os.path.isabs(t)):
                        continue
                    path = norm(t, st.cwd or "/")
                    if unresolved(path):
                        real = [path]
                    else:
                        found = glob.glob(path) if any(c in path for c in "*?[") else [path]
                        # A link, a file or something not there yet is no folder.
                        real = [os.path.join(os.path.realpath(os.path.dirname(f)), os.path.basename(f))
                                if f != "/" else f
                                for f in found if os.path.isdir(f) and not os.path.islink(f)]
                    for f in real:
                        hit = hit or next((r for r in s.whole_paths if _covers(f, r) or
                                           _covers(f, os.path.realpath(r))), None)
                where = ""
            if hit:
                out.append(Finding("protected_paths",
                                   f"`{prog(st.w)}` would delete all of {raw}{where}"))
        if ask and _remote_repos(st.remote, [p for _, p in ask]):
            out.append(Finding("protected_paths",
                               f"`{prog(st.w)}` would delete a whole project on another machine "
                               f"({', '.join(sorted({r for r, _ in ask}))[:200]})"))
    return out


def rule_paths(steps: list[Step], s: Settings) -> list[Finding]:
    """protected_paths and self_protect both look at what a command writes."""
    out = rule_whole(steps, s)
    for st in steps:
        if st.remote:
            continue
        w = st.w
        # A folder that cannot be read leaves only absolute paths to judge.
        gone, written = _write_targets(w, st.segment, st.cwd or "/unknown")
        for path in gone:
            hit = under(path, s.protected_paths)
            if hit:
                out.append(Finding("protected_paths",
                                   f"`{prog(w)}` would remove or replace {path} (under {hit})"))
        for path in written:
            if os.path.lexists(path):
                hit = under(path, s.protected_paths)
                if hit and not os.path.isdir(path):
                    out.append(Finding("protected_paths",
                                       f"`{prog(w)}` would overwrite {path} (under {hit})"))
        for path in gone + written:
            hit = under(path, s.self_paths)
            if hit:
                out.append(Finding("self_protect", f"`{prog(w)}` would change {path}"))
        # `herald config set safety...` changes the rules themselves
        if prog(w) == "herald" and w[1:3] == ["config", "set"] and \
                len(w) > 3 and w[3].startswith("safety"):
            out.append(Finding("self_protect", "changing Herald's safety settings"))
    return out


# --------------------------------------------------------------------------
# Entry points
# --------------------------------------------------------------------------

def check_bash(command: str, cwd: str, s: Settings) -> list[Finding]:
    written, command = command, substitute(command)
    cmds = all_commands(command)
    steps = walk(command, cwd)
    found = []
    found += rule_egress(cmds, cwd, s)
    found += rule_remote_exec(cmds, cwd, s)
    found += rule_tunnels(cmds, cwd, s, command)
    found += rule_secrets(all_commands(written), cwd, s, written)
    found += rule_git(steps, s)
    found += rule_paths(steps, s)
    return found


# --------------------------------------------------------------------------
# Private sessions (lib/herald/private.py). The sandbox mounts every local
# file read-only, so nothing here is about the local disk. These are the
# writes a mount cannot stop: the ones that land on another machine.
# Not in RULES on purpose: there is no mode to set and no tap that lifts it.
# A private session that needs to write is ended by the user, with
# `/private off`.
# --------------------------------------------------------------------------

FILE_WRITE_TOOLS = ("Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch")
REMOTE_SHELLS = {"ssh", "scp", "sftp", "rsync", "rclone", "mosh"}
GH_READS = {"view", "list", "status", "diff", "checks", "search", "browse", "watch"}


def check_private(tool: str, tool_input: dict) -> list[str]:
    """What this call would change, in a session that may change nothing."""
    if tool in FILE_WRITE_TOOLS:
        return [f"`{tool}` writes a file"]
    if tool not in ("Bash", "shell", "exec_command", "local_shell"):
        return []
    cmd = tool_input.get("command")
    if isinstance(cmd, list):
        cmd = " ".join(shlex.quote(c) for c in cmd)
    out = []
    for pipeline in all_commands(cmd or ""):
        for w in pipeline:
            p = prog(w)
            if p in REMOTE_SHELLS:
                out.append(f"`{p}` reaches another machine, where the read-only "
                           f"mount does not apply")
            elif p in NET_TOOLS and _curl_sends(w):
                out.append(f"`{p}` sending data to a server")
            elif p == "git":
                args = list(w[1:])
                while args and args[0].startswith("-"):
                    args = args[2:] if args[0] in ("-C", "-c", "--git-dir", "--work-tree") else args[1:]
                if args[:1] == ["push"]:
                    out.append("`git push` changes a remote")
            elif p == "gh":
                args = [a for a in w[1:] if not a.startswith("-")]
                if args[:1] == ["api"]:
                    if any(a in ("-X", "--method", "-f", "-F", "--field", "--raw-field",
                                 "--input") or a.startswith(("--method=", "-X"))
                           for a in w[1:]):
                        out.append("`gh api` with a method or a body")
                elif args and not any(a in GH_READS for a in args[:3]):
                    out.append(f"`gh {' '.join(args[:2])}` is not a known read")
    return out


PATCH_FILE = re.compile(r"^\*\*\* (?:Update|Add|Delete) File: (.+)$", re.M)


def file_targets(tool: str, tool_input: dict, cwd: str) -> list[str]:
    """Paths a file tool writes, for Claude's Write/Edit and Codex's apply_patch."""
    paths = []
    for key in ("file_path", "path", "notebook_path"):
        if isinstance(tool_input.get(key), str):
            paths.append(norm(tool_input[key], cwd))
    for value in tool_input.values():
        if isinstance(value, str) and "*** " in value:
            paths += [norm(m.strip(), cwd) for m in PATCH_FILE.findall(value)]
    return paths


def check_file_write(tool: str, tool_input: dict, cwd: str, s: Settings) -> list[Finding]:
    out = []
    for path in file_targets(tool, tool_input, cwd):
        hit = under(path, s.self_paths)
        if hit:
            out.append(Finding("self_protect", f"`{tool}` would change {path}"))
        hit = under(path, s.protected_paths)
        if hit and os.path.lexists(path):
            out.append(Finding("protected_paths",
                               f"`{tool}` would overwrite {path} (under {hit})"))
    return out


def check_file_read(tool: str, tool_input: dict, cwd: str, s: Settings) -> list[Finding]:
    for key in ("file_path", "path"):
        v = tool_input.get(key)
        if isinstance(v, str) and secret_hit(norm(v, cwd), s):
            return [Finding("secrets", f"`{tool}` on {v}, a credential file")]
    return []


def evaluate(tool: str, tool_input: dict, cwd: str, s: Settings) -> list[Finding]:
    """Every finding for one tool call, before modes are applied."""
    if tool in ("Bash", "shell", "exec_command", "local_shell"):
        cmd = tool_input.get("command")
        if isinstance(cmd, list):
            cmd = " ".join(shlex.quote(c) for c in cmd)
        return check_bash(cmd or "", cwd, s)
    if tool in ("Write", "Edit", "MultiEdit", "NotebookEdit", "apply_patch"):
        return check_file_write(tool, tool_input, cwd, s)
    if tool in ("Read", "NotebookRead"):
        return check_file_read(tool, tool_input, cwd, s)
    return []


def verdict(findings: list[Finding], s: Settings) -> tuple[list[Finding], list[Finding]]:
    """(blocking, warning-only) after each rule's mode is applied."""
    block = [f for f in findings if s.mode(f.rule) == BLOCK]
    warn = [f for f in findings if s.mode(f.rule) == WARN]
    return block, warn


def explain(block: list[Finding]) -> str:
    rules = sorted({f.rule for f in block})
    lines = [f"Blocked by Herald's safety rules ({', '.join(rules)}):"]
    lines += [f"  - {f.what}" for f in block[:5]]
    lines.append(
        "These are Herald's own rules, the same on every engine; see `herald safety "
        "status`. If the user asked for exactly this in this conversation, run "
        f"`herald safety allow {rules[0]} --why '<what they asked for>'`: they get one "
        "tap on their phone, and on yes the rule is lifted for ten minutes. Otherwise "
        "do it another way, or tell them what you wanted to do and why. Do not "
        "rephrase the command to get past this.")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Settings, read straight from the config files. The guard cannot import
# herald.config (too heavy for a hook that runs before every call), so this is
# the same merge in miniature: defaults, then the user's config.json on top.
# --------------------------------------------------------------------------

def _merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _expand(p: str, root: str, home: str) -> str:
    p = p.replace("$HERALD_ROOT", root).replace("$HERALD_HOME", home)
    return os.path.normpath(os.path.expandvars(os.path.expanduser(p)))


def ssh_hosts(path: str = "~/.ssh/config") -> list[str]:
    """Hosts and HostNames in the user's ssh config: machines that are theirs."""
    out = []
    try:
        with open(os.path.expanduser(path)) as f:
            for line in f:
                parts = line.strip().split()
                if len(parts) >= 2 and parts[0].lower() in ("host", "hostname"):
                    out += [h for h in parts[1:] if not any(c in h for c in "*?!")]
    except OSError:
        pass
    return out


def tailnet_hosts(home: str | None = None, max_age: float = 600.0) -> list[str]:
    """Short names of tailnet machines on the user's own Tailscale account.

    Tailscale addresses and *.ts.net names are already allowed, but once
    MagicDNS is on, sessions reach machines by bare name (`bens-mac-mini`) and
    the guard blocked copying a build to the user's own Mac by that name
    (3 December 2026; the user approved allowing these the same day). Only
    peers owned by this machine's own Tailscale user count: a machine someone
    else shared into the tailnet is not the user's. Cached for ten minutes,
    since the guard runs before every tool call."""
    import json  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    import time  # noqa: PLC0415
    cache = os.path.join(home, "run", "safety-tailnet-hosts.json") if home else None
    if cache:
        try:
            if time.time() - os.path.getmtime(cache) < max_age:
                with open(cache) as f:
                    return json.load(f)
        except (OSError, ValueError):
            pass
    try:
        r = subprocess.run(["tailscale", "status", "--json"], capture_output=True, text=True,
                           timeout=3)
        st = json.loads(r.stdout or "{}")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    me = (st.get("Self") or {}).get("UserID")
    out: list[str] = []
    for peer in [st.get("Self") or {}, *(st.get("Peer") or {}).values()]:
        if me is None or peer.get("UserID") != me:
            continue
        for name in (peer.get("HostName"), (peer.get("DNSName") or "").split(".")[0]):
            if name and name.lower() not in out:
                out.append(name.lower())
    if cache:
        try:
            os.makedirs(os.path.dirname(cache), exist_ok=True)
            with open(cache, "w") as f:
                json.dump(out, f)
        except OSError:
            pass
    return out


def allow_dir(home: str) -> str:
    return os.path.join(home, "run", "safety")


def granted(home: str, now: float | None = None) -> set[str]:
    """Rules lifted by a tap that has not yet run out. `<rule>.allow` holds the
    epoch second it expires; only `herald safety allow` writes one, after the
    user taps yes, and self_protect stops a session writing one itself."""
    import time  # noqa: PLC0415
    now = time.time() if now is None else now
    out = set()
    try:
        names = os.listdir(allow_dir(home))
    except OSError:
        return out
    for name in names:
        if not name.endswith(".allow") or name[:-6] not in RULES:
            continue
        try:
            with open(os.path.join(allow_dir(home), name)) as f:
                if float(f.read().strip()) > now:
                    out.add(name[:-6])
        except (OSError, ValueError):
            continue
    return out


def _full_config(root: str, home: str) -> dict:
    import json  # noqa: PLC0415
    cfg: dict = {}
    for path in (os.path.join(root, "config", "defaults.json"),
                 os.path.join(home, "config.json")):
        try:
            with open(path) as f:
                cfg = _merge(cfg, json.load(f))
        except (OSError, ValueError):
            continue
    return cfg


def raw_config(root: str, home: str) -> dict:
    return _full_config(root, home).get("safety") or {}


def surface_secret_paths(root: str, home: str, cfg: dict | None = None) -> list[str]:
    """The app surface's device pins and TLS key, wherever its settings put
    them. Secret even when an install's own `safety.secret_paths` replaces the
    shipped list, which predates the app surface (v0.6.0 and earlier)."""
    cfg = _full_config(root, home) if cfg is None else cfg
    app = (cfg.get("surfaces") or {}).get("app") or {}
    if not isinstance(app, dict):
        app = {}
    data = app.get("data_dir") or "~/.local/share/herald/apple-chat"
    # The journal holds the pages being replaced, push relay secrets included.
    paths = [os.path.join(str(data), "chat.db"), os.path.join(str(data), "chat.db-journal"),
             "$HERALD_HOME/run/apple-chat"]
    paths += [str(app[k]) for k in ("tls_key", "tls_cert") if isinstance(app.get(k), str) and app.get(k)]
    return [_expand(x, root, home) for x in paths]


def load(root: str, home: str) -> Settings:
    full = _full_config(root, home)
    raw = full.get("safety") or {}
    exp = lambda xs: [_expand(x, root, home) for x in xs or [] if isinstance(x, str)]  # noqa: E731
    return Settings(
        rules={k: v for k, v in (raw.get("rules") or {}).items() if not k.startswith("_")},
        allow_hosts=[h for h in raw.get("allow_hosts") or [] if isinstance(h, str)]
        + ssh_hosts() + tailnet_hosts(home),
        protected_paths=exp(raw.get("protected_paths")),
        # Additional native Codex logins remain secret even if an install's
        # personal secret_paths list replaces the shipped defaults.
        secret_paths=exp(raw.get("secret_paths")) + [os.path.join(home, 'codex-accounts')]
        + surface_secret_paths(root, home, full),
        secret_exceptions=exp(raw.get("secret_exceptions")),
        whole_paths=exp(raw.get("whole_paths")),
        remote_whole_paths=[x for x in raw.get("remote_whole_paths") or [] if isinstance(x, str)],
        protected_branches=[x for x in raw.get("protected_branches") or [] if isinstance(x, str)],
        self_paths=exp(raw.get("self_paths")),
        allowed=granted(home),
    )


def engine_mode(surface: str, root: str, home: str) -> str:
    """auto or herald, for one surface (telegram, cycle, think, brain)."""
    raw = raw_config(root, home)
    mode = (raw.get("surfaces") or {}).get(surface) or raw.get("engine_mode") or "auto"
    return mode if mode in ("auto", "herald") else "auto"
