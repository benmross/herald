"""`herald app`: pair devices, list and forget them, and set the app surface up.

`setup` is the guided switch for an install that has used Telegram: it finds
this machine's Tailscale address and name, gets a certificate with `tailscale
cert`, writes `surfaces.app`, enables the app beside Telegram (which stays
primary until the person chooses otherwise), explains the firewall step
without running anything as root, and prints a pairing code. Nothing here
restarts a service.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import urllib.parse

from ... import config
from . import pairing

NAME = "app"


def root() -> pathlib.Path:
    from . import data_dir
    return data_dir()


def base_url() -> str | None:
    """The HTTPS address the app connects to: the certificate's name if set,
    else the configured host."""
    from . import setting
    host = setting("cert_name") or setting("host")
    if not host:
        return None
    port = int(setting("port", 8471) or 8471)
    if ":" in str(host) and not str(host).startswith("["):
        host = f"[{host}]"
    return f"https://{host}" + ("" if port == 443 else f":{port}")


def pair_link(code: str) -> str | None:
    base = base_url()
    if not base:
        return None
    return "herald://pair?" + urllib.parse.urlencode({"url": base, "code": code})


def qr(text: str) -> str | None:
    """A QR code for a terminal, if a QR library or `qrencode` is installed."""
    try:
        import segno  # type: ignore
        import io
        buf = io.StringIO()
        segno.make(text, error="m").terminal(out=buf, compact=True)
        return buf.getvalue()
    except ImportError:
        pass
    except Exception:  # noqa: BLE001 -- the link is enough
        return None
    try:
        import io
        import qrcode  # type: ignore
        code = qrcode.QRCode(border=1)
        code.add_data(text)
        buf = io.StringIO()
        code.print_ascii(out=buf, invert=True)
        return buf.getvalue()
    except ImportError:
        pass
    except Exception:  # noqa: BLE001
        return None
    if shutil.which("qrencode"):
        try:
            r = subprocess.run(["qrencode", "-t", "UTF8", "-m", "1", text], capture_output=True, text=True,
                               timeout=10)
            if r.returncode == 0:
                return r.stdout
        except (OSError, subprocess.SubprocessError):
            return None
    return None


def pair(name: str | None = None) -> dict:
    code = pairing.new_code(root(), name)
    link = pair_link(code)
    return {"code": code, "link": link, "minutes": pairing.CODE_TTL // 60, "qr": qr(link) if link else None}


def devices() -> list[dict]:
    from . import AppSurface
    return pairing.devices(root(), AppSurface.devices())


def forget(name: str) -> bool:
    return pairing.forget(root(), name)


# ---------------------------------------------------------------------------
# Setup
# ---------------------------------------------------------------------------

class SetupError(RuntimeError):
    pass


def _tailscale(*args, timeout: int = 30) -> subprocess.CompletedProcess:
    return subprocess.run(["tailscale", *args], capture_output=True, text=True, timeout=timeout)


def detect() -> dict:
    """This machine's tailnet IPv4 address and MagicDNS name."""
    if not shutil.which("tailscale"):
        raise SetupError("Tailscale is not installed here. The app reaches Herald over your tailnet: "
                         "install Tailscale (https://tailscale.com/download), sign in, and run this again.")
    try:
        r = _tailscale("ip", "-4")
        address = (r.stdout.split() or [None])[0] if r.returncode == 0 else None
        s = _tailscale("status", "--json")
        status = json.loads(s.stdout) if s.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise SetupError(f"could not ask Tailscale for this machine's address ({type(exc).__name__})") from exc
    if not address:
        raise SetupError("Tailscale is installed but not connected. Run `tailscale up`, then this again.")
    me = status.get("Self") or {}
    name = (me.get("DNSName") or "").rstrip(".") or None
    return {"address": address, "name": name, "host": me.get("HostName")}


def certificate(name: str) -> tuple[bool, str]:
    """Get or renew the tailnet certificate for `name`. (ok, what happened)."""
    from . import AppSurface
    cert, key = AppSurface()._tls_paths()
    cert.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        r = _tailscale("cert", "--cert-file", str(cert), "--key-file", str(key), name, timeout=120)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, f"tailscale cert failed to run ({type(exc).__name__})"
    if r.returncode == 0:
        try:
            os.chmod(key, 0o600)
        except OSError:
            pass
        return True, f"certificate for {name} written to {cert.parent}"
    detail = (r.stderr or r.stdout or "").strip().splitlines()
    reason = detail[0] if detail else "no reason given"
    hint = ""
    low = (r.stderr or "").lower()
    if "access denied" in low or "permission" in low or "operator" in low:
        hint = (" Tailscale lets only root or its operator fetch certificates. Make this user the "
                "operator once with `herald root run --why 'let Herald fetch its tailnet certificate' "
                f"-- tailscale set --operator={os.environ.get('USER') or '<your user>'}`, then run "
                "`herald app setup` again.")
    elif "https" in low or "not enabled" in low or "magicdns" in low:
        hint = (" Turn on MagicDNS and HTTPS certificates for your tailnet in the Tailscale admin console "
                "(DNS page), then run `herald app setup` again.")
    return False, f"tailscale cert did not succeed: {reason}.{hint}"


def setup(*, port: int | None = None, device: str | None = None) -> list[tuple[str, str]]:
    """The guided switch. Returns (status, line) pairs: ok, warn, todo or info."""
    from .. import enabled, primary
    out: list[tuple[str, str]] = []
    found = detect()
    out.append(("ok", f"Tailscale: this machine is {found['address']}"
                      + (f" ({found['name']})" if found["name"] else "")))
    cert_ok = False
    if found["name"]:
        cert_ok, said = certificate(found["name"])
        out.append(("ok" if cert_ok else "todo", said))
    else:
        out.append(("todo", "Tailscale reports no MagicDNS name for this machine, so no certificate can be "
                            "issued. Turn on MagicDNS and HTTPS certificates in the Tailscale admin console, "
                            "then run `herald app setup` again."))
    changes = {"surfaces.app.host": found["address"]}
    if found["name"]:
        changes["surfaces.app.cert_name"] = found["name"]
    if port:
        changes["surfaces.app.port"] = int(port)
    config.reload()
    on = enabled()
    if on == ["telegram"] and not config.secret("telegram.bot_token"):
        # Telegram is only the default and was never set up. As the primary it
        # would swallow every digest and alert.
        on = []
    if NAME not in on:
        changes["surfaces.enabled"] = [*on, NAME]
    if not on:
        changes["surfaces.primary"] = NAME
    elif not config.get("surfaces.primary"):
        # Unset means "the first enabled one": pin it, so adding the app
        # changes nothing about where digests and alerts go.
        changes["surfaces.primary"] = primary()
    config.set_users(changes)
    config.reload()
    port_now = int(config.get("surfaces.app.port", 8471) or 8471)
    out.append(("ok", f"settings written: surfaces.app.host {found['address']}, port {port_now}"
                      + (f", cert_name {found['name']}" if found["name"] else "")))
    out.append(("ok", f"surfaces enabled: {', '.join(enabled())}; unprompted messages still go to {primary()}"))
    out.append(("todo", f"Firewall: the app API listens only on {found['address']}:{port_now}. If this machine "
                        f"runs a host firewall, allow TCP {port_now} on the tailscale0 interface only. With ufw: "
                        f"`herald root run --why 'let the Herald app reach this machine over the tailnet' -- "
                        f"ufw allow in on tailscale0 to any port {port_now} proto tcp`. Without a host "
                        "firewall there is nothing to do."))
    if not cert_ok:
        out.append(("warn", "The app surface will not start until the certificate exists."))
    paired = pair(device)
    out.append(("pair", json.dumps(paired)))
    return out
