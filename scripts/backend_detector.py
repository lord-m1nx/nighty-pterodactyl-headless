#!/usr/bin/env python3
"""Real-time Nighty backend launch detector, stall monitor, and status dashboard.

Watches the live Wine/PyInstaller backend process, loopback TCP ports (stub
control server and native Web UI), stub event stream, and Nighty's own logs
(`backend.log`, `nighty.log`, `stub_webview.log`) from initial launch through
Discord/Nighty readiness.

Once the backend is launched and serving, clears the console and renders a
cyan-to-ocean-blue Nighty ASCII banner with resolved Pterodactyl web access
details, account status, port mappings, and runtime diagnostics.
"""

from __future__ import annotations

import argparse
import glob
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import socket
import subprocess
import sys
import time
from typing import Dict, List, Optional, Tuple
import urllib.request

_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import enforce_config as ec  # noqa: E402
import preflight  # noqa: E402


STAGE_ORDER = {
    "starting": 0,
    "extracting": 1,
    "stub_initializing": 2,
    "stub_ready": 3,
    "setup_required": 4,
    "logging_in": 5,
    "gateway_connected": 6,
    "authenticated": 7,
    "nighty_server_connected": 8,
    "cf_checks": 9,
    "webui_starting": 10,
    "commands_synced": 11,
    "launched": 12,
}

STAGE_LABELS = {
    "starting": "Launching Wine & Nighty stub",
    "extracting": "Extracting PyInstaller runtime (_MEI)",
    "stub_initializing": "Initializing headless webview stub",
    "stub_ready": "Stub control server listening",
    "setup_required": "Waiting for Web UI setup wizard",
    "logging_in": "Authenticating with Discord",
    "gateway_connected": "Connected to Discord Gateway",
    "authenticated": "Discord account signed in",
    "nighty_server_connected": "Connected to Nighty server",
    "cf_checks": "Cloudflare & runtime checks passed",
    "webui_starting": "Native Web UI listening",
    "commands_synced": "Discord commands synced",
    "launched": "Backend launched & healthy",
}

NIGHTY_ASCII = [
    r" _   _ ___ ____ _   _ _______   __",
    r"| \ | |_ _/ ___| | | |_   _\ \ / /",
    r"|  \| || | |  _| |_| | | |  \ V / ",
    r"| |\  || | |_| |  _  | | |   | |  ",
    r"|_| \_|___\____|_| |_| |_|   |_|  ",
]


def _is_valid_public_or_lan_ip(value: str) -> bool:
    if not value:
        return False
    cleaned = value.strip()
    if cleaned in ("0.0.0.0", "127.0.0.1", "::", "::1", "localhost"):
        return False
    try:
        ip = ipaddress.ip_address(cleaned)
        return not ip.is_unspecified and not ip.is_loopback
    except ValueError:
        return False


def _fetch_public_ip(timeout: float = 1.5) -> Optional[str]:
    for url in ("https://api.ipify.org", "https://checkip.amazonaws.com"):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "NightyHeadlessDetector/1.0"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                candidate = resp.read().decode("utf-8", "replace").strip()
            if _is_valid_public_or_lan_ip(candidate):
                return candidate
        except Exception:
            continue
    return None


def _container_interface_ip() -> Optional[str]:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.5)
            s.connect(("1.1.1.1", 80))
            ip = s.getsockname()[0]
            if _is_valid_public_or_lan_ip(ip):
                return ip
    except Exception:
        pass
    return None


def resolve_web_access(
    env: Optional[Dict[str, str]] = None,
    allow_public_lookup: bool = True,
) -> Dict[str, str]:
    """Resolve the user-facing Pterodactyl Web UI URL, IP, and port."""
    source = env if env is not None else os.environ
    port = (source.get("BRIDGE_PORT") or source.get("SERVER_PORT") or "8088").strip() or "8088"
    webui_port = (source.get("WEBUI_PORT") or "8090").strip() or "8090"
    stub_port = (source.get("STUB_PORT") or source.get("NIGHTY_STUB_PORT") or "8765").strip() or "8765"

    server_ip = (source.get("SERVER_IP") or "").strip()
    ip_source = "pterodactyl"
    resolved_ip = ""

    if _is_valid_public_or_lan_ip(server_ip):
        resolved_ip = server_ip
    else:
        if allow_public_lookup:
            pub = _fetch_public_ip()
            if pub:
                resolved_ip = pub
                ip_source = "public"
        if not resolved_ip:
            iface = _container_interface_ip()
            if iface:
                resolved_ip = iface
                ip_source = "interface"
        if not resolved_ip:
            resolved_ip = "<NODE_IP>"
            ip_source = "placeholder"

    return {
        "ip": resolved_ip,
        "ip_source": ip_source,
        "port": port,
        "webui_port": webui_port,
        "stub_port": stub_port,
        "url": f"http://{resolved_ip}:{port}/",
    }


def _tcp_open(host: str, port: int, timeout: float = 0.4) -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(timeout)
            return s.connect_ex((host, port)) == 0
    except OSError:
        return False


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    proc_stat = Path(f"/proc/{pid}/stat")
    if proc_stat.is_file():
        try:
            text = proc_stat.read_text(encoding="utf-8", errors="replace")
            rparen = text.rfind(")")
            if rparen != -1 and len(text) > rparen + 2:
                state = text[rparen + 2]
                if state == "Z":
                    return False
        except OSError:
            pass
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _has_mei_dir(wineprefix: str) -> bool:
    if not wineprefix:
        return False
    pattern = os.path.join(wineprefix, "drive_c", "users", "*", "AppData", "Local", "Temp", "_MEI*")
    return bool(glob.glob(pattern))


def _query_stub_events(stub_port: int) -> Optional[dict]:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{stub_port}/bridge/events?since=0", timeout=1.5) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except Exception:
        return None


def _is_onboarded() -> bool:
    appdata = ec.find_appdata()
    if not appdata:
        return False
    auth_path = os.path.join(appdata, "auth.json")
    cfg_path = os.path.join(appdata, "nighty.config")
    try:
        with open(auth_path, "r", encoding="utf-8") as f:
            has_license = bool((json.load(f) or {}).get("license"))
    except Exception:
        has_license = False
    if not has_license:
        return False
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f) or {}
        logins = cfg.get("logins") or {}
        for info in logins.values():
            if not isinstance(info, dict):
                continue
            app = info.get("app")
            if info.get("token") and isinstance(app, dict) and app.get("token"):
                return True
    except Exception:
        pass
    return False


def _read_active_account_from_config() -> Optional[str]:
    appdata = ec.find_appdata()
    if not appdata:
        return None
    cfg_path = os.path.join(appdata, "nighty.config")
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            cfg = json.load(f) or {}
        active = cfg.get("active_account")
        if isinstance(active, str) and active.strip():
            return active.strip()
        logins = cfg.get("logins") or {}
        for name, info in logins.items():
            if isinstance(info, dict) and info.get("active"):
                return name
    except Exception:
        pass
    return None


def _detect_wine_version(wine_bin: str) -> str:
    if not wine_bin:
        return "unknown"
    try:
        res = subprocess.run([wine_bin, "--version"], capture_output=True, text=True, timeout=3)
        out = (res.stdout or res.stderr or "").strip().splitlines()
        if out:
            return out[0].strip()
    except Exception:
        pass
    return os.path.basename(wine_bin)


def parse_boot_signals(text: str) -> Dict[str, object]:
    """Parse Nighty runtime progress and anomalies from current-boot log text."""
    stage = "starting"
    account: Optional[str] = None
    commands_synced = False
    cf_ok = False
    setup_url = False
    bot_unauthorized = False

    def advance(new_stage: str) -> None:
        nonlocal stage
        if STAGE_ORDER.get(new_stage, 0) > STAGE_ORDER.get(stage, 0):
            stage = new_stage

    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if "discord identity" in line or "webview localStorage" in line or "[STUBWV] create_window" in line:
            advance("stub_initializing")
        if "[STUBWV] CTL server up" in line:
            advance("stub_ready")
        if "load_url:" in line and ("auth.html" in line or "discord_login.html" in line):
            setup_url = True
            advance("setup_required")
        if "Logging in using static token" in line or "logging in using static token" in line:
            advance("logging_in")
        if "Connected to Gateway" in line or "has connected to Gateway" in line:
            advance("gateway_connected")
        m_login = re.search(r"Logged in as\s+(.+)$", line)
        if m_login:
            account = m_login.group(1).strip()
            advance("authenticated")
        if "Connected to the server." in line:
            advance("nighty_server_connected")
        if "CF - 3_rest: OK" in line or "CF - 1_core: OK" in line:
            cf_ok = True
            advance("cf_checks")
        if "Serving Flask app" in line or "Browser API available at:" in line:
            advance("webui_starting")
        if "Commands synced" in line or "Script slash commands synced" in line:
            commands_synced = True
            advance("commands_synced")
        if "Unknown Channel" in line or "10003" in line:
            bot_unauthorized = True

    findings = preflight.scan_known_failures(text)
    return {
        "stage": stage,
        "account": account,
        "commands_synced": commands_synced,
        "cf_ok": cf_ok,
        "setup_url": setup_url,
        "bot_unauthorized": bot_unauthorized,
        "known_failures": findings,
    }


def _gradient_rgb(step: int, total: int) -> Tuple[int, int, int]:
    """Interpolate from bright cyan (0, 245, 255) to deep ocean blue (0, 82, 204)."""
    if total <= 1:
        return (0, 245, 255)
    t = max(0.0, min(1.0, step / float(total - 1)))
    r = 0
    g = int(round(245 + (82 - 245) * t))
    b = int(round(255 + (204 - 255) * t))
    return (r, g, b)


def render_launched_banner(
    access: Dict[str, str],
    account: Optional[str],
    boot_seconds: float,
    wine_version: str,
    arch: str,
    diag_dir: str,
    commands_synced: bool = False,
    cf_ok: bool = False,
    clear_screen: bool = True,
) -> str:
    """Format the cleared-console Cyan-to-Ocean-Blue Nighty ASCII dashboard."""
    parts: List[str] = []
    if clear_screen:
        parts.append("\033[2J\033[H")

    reset = "\033[0m"
    bold = "\033[1m"
    dim = "\033[38;2;125;155;185m"
    cyan = "\033[38;2;0;235;255m"
    ocean = "\033[38;2;24;144;255m"
    green = "\033[38;2;55;211;153m"
    white = "\033[38;2;232;244;255m"

    total_lines = len(NIGHTY_ASCII)
    parts.append("")
    for idx, line in enumerate(NIGHTY_ASCII):
        r, g, b = _gradient_rgb(idx, total_lines)
        parts.append(f"  {bold}\033[38;2;{r};{g};{b}m{line}{reset}")

    parts.append(f"  {ocean}{'─' * 56}{reset}")
    parts.append(f"  {cyan}{bold}Nighty Headless{reset}  {dim}•{reset}  {green}● Backend Launched & Online{reset}")
    parts.append(f"  {ocean}{'─' * 56}{reset}")

    acct_label = account or "Connected"
    flags: List[str] = []
    if cf_ok:
        flags.append("CF OK")
    if commands_synced:
        flags.append("Commands Synced")
    boot_extra = f" ({', '.join(flags)})" if flags else ""

    rows = [
        ("Web Access", f"{cyan}{bold}{access['url']}{reset}"),
        ("Account", f"{white}{acct_label}{reset}"),
        ("Boot Time", f"{white}{boot_seconds:.1f}s{reset}{dim}{boot_extra}{reset}"),
        (
            "Ports",
            f"{white}Bridge :{access['port']}{reset} {dim}->{reset} "
            f"{white}WebUI :{access['webui_port']}{reset} {dim}|{reset} "
            f"{white}Stub :{access['stub_port']}{reset}",
        ),
        ("Runtime", f"{white}{wine_version}{reset} {dim}({arch}){reset}"),
        ("Logs", f"{dim}{diag_dir}{reset}"),
    ]

    for label, val in rows:
        parts.append(f"  {ocean}{label:<11}{reset} {dim}:{reset} {val}")

    parts.append(f"  {ocean}{'─' * 56}{reset}")
    parts.append("")
    return "\n".join(parts)


class _LogTailTracker:
    """Incrementally reads appended text from one or more log files."""

    def __init__(self, paths: List[Path], start_at_end: bool = True) -> None:
        self.paths = paths
        self.offsets: Dict[Path, int] = {}
        self.buffer = ""
        for p in paths:
            try:
                self.offsets[p] = p.stat().st_size if (start_at_end and p.is_file()) else 0
            except OSError:
                self.offsets[p] = 0

    def poll(self) -> Tuple[str, bool]:
        appended: List[str] = []
        had_new = False
        for p in self.paths:
            if not p.is_file():
                continue
            try:
                size = p.stat().st_size
                prev = self.offsets.get(p, 0)
                if size < prev:
                    prev = 0
                if size > prev:
                    with p.open("rb") as fh:
                        fh.seek(prev)
                        chunk = fh.read(size - prev)
                    self.offsets[p] = size
                    appended.append(chunk.decode("utf-8", errors="replace"))
                    had_new = True
            except OSError:
                continue
        if appended:
            self.buffer += "\n".join(appended) + "\n"
        return self.buffer, had_new


def _dump_tail(path: Path, header: str, max_lines: int = 25) -> None:
    print(f"[run] === {header} (LAST {max_lines} LINES) ===", file=sys.stderr, flush=True)
    if path.is_file():
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
            for line in lines[-max_lines:]:
                print(line, file=sys.stderr, flush=True)
        except OSError:
            pass
    print("[run] ==========================================", file=sys.stderr, flush=True)


def monitor_backend(args: argparse.Namespace) -> int:
    diag_dir = Path(args.diag_dir)
    backend_log = diag_dir / "backend.log"
    nighty_log = diag_dir / "nighty.log"
    stub_log = diag_dir / "stub_webview.log"

    # Also mirror AppData/nighty.log as Nighty writes it so the detector sees
    # Discord/Flask/Command-sync events in real time on the first boot.
    tracker = _LogTailTracker([backend_log, nighty_log, stub_log], start_at_end=True)

    started = time.monotonic()
    last_activity = started
    last_stage = "starting"
    stub_ready_at: Optional[float] = None
    webui_ready_at: Optional[float] = None
    setup_announced = False
    stall_warned_stage: Optional[str] = None
    reported_failures: set[str] = set()
    bot_auth_warned = False
    mei_announced = False

    def dlog(msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        print(f"[detector] {ts} {msg}", flush=True)

    access = resolve_web_access()
    wine_ver = _detect_wine_version(args.wine_bin)
    arch = platform.machine()

    while True:
        now = time.monotonic()
        elapsed = now - started

        if not _pid_alive(args.pid):
            dlog(f"backend process exited during stage '{last_stage}' ({elapsed:.1f}s).")
            return 0

        appdata = ec.find_appdata()
        if appdata:
            ec.sync_nighty_log(appdata, str(diag_dir))

        text, had_new = tracker.poll()
        if had_new:
            last_activity = now

        parsed = parse_boot_signals(text)
        stage = str(parsed["stage"])

        if not mei_announced and _has_mei_dir(args.wineprefix):
            mei_announced = True
            if STAGE_ORDER.get(stage, 0) < STAGE_ORDER["extracting"]:
                stage = "extracting"

        # Check live TCP ports
        stub_up = _tcp_open("127.0.0.1", args.stub_port)
        webui_up = _tcp_open("127.0.0.1", args.webui_port)

        if stub_up and stub_ready_at is None:
            stub_ready_at = now
            last_activity = now
            if STAGE_ORDER.get(stage, 0) < STAGE_ORDER["stub_ready"]:
                stage = "stub_ready"

        in_setup = False
        if stub_up and not webui_up:
            if parsed["setup_url"] or not _is_onboarded():
                ev = _query_stub_events(args.stub_port)
                cur_url = (ev or {}).get("current_url") or ""
                if parsed["setup_url"] or "auth.html" in cur_url or "discord_login.html" in cur_url or not _is_onboarded():
                    in_setup = True
                    stage = "setup_required"

        if webui_up:
            if webui_ready_at is None:
                webui_ready_at = now
                last_activity = now
            if STAGE_ORDER.get(stage, 0) < STAGE_ORDER["webui_starting"]:
                stage = "webui_starting"

        # Report newly discovered known failure signatures immediately
        for finding in parsed["known_failures"]:  # type: ignore[attr-defined]
            fid = finding["id"]
            if fid not in reported_failures:
                reported_failures.add(fid)
                dlog(f"ERROR signature [{fid}]: {preflight.redact_secrets(finding['match'])}")
                dlog(f"  -> {finding['advice']}")

        if parsed["bot_unauthorized"] and not bot_auth_warned:
            bot_auth_warned = True
            dlog(f"STUCK (bot_unauthorized): companion bot is not authorized — open {access['url']} to authorize.")

        # Emit real-time stage transitions
        if STAGE_ORDER.get(stage, 0) > STAGE_ORDER.get(last_stage, 0):
            last_stage = stage
            last_activity = now
            stall_warned_stage = None
            label = STAGE_LABELS.get(stage, stage)
            if stage == "authenticated" and parsed["account"]:
                dlog(f"{label}: {parsed['account']}")
            elif stage == "setup_required":
                if not setup_announced:
                    setup_announced = True
                    dlog(f"{label} — open {access['url']} to activate & link your account.")
            else:
                dlog(label)

        # Check full launch completion: Web UI up AND (commands synced OR settle window elapsed)
        if webui_up and (parsed["commands_synced"] or (webui_ready_at is not None and (now - webui_ready_at) >= args.sync_grace)):
            account = parsed["account"] or _read_active_account_from_config()
            clear_screen = os.environ.get("NIGHTY_NO_CLEAR", "0") != "1"
            banner = render_launched_banner(
                access=access,
                account=str(account) if account else None,
                boot_seconds=elapsed,
                wine_version=wine_ver,
                arch=arch,
                diag_dir=str(diag_dir),
                commands_synced=bool(parsed["commands_synced"]),
                cf_ok=bool(parsed["cf_ok"]),
                clear_screen=clear_screen,
            )
            print(banner, flush=True)
            return 0

        # Watchdog 1: stub port boot timeout
        if stub_ready_at is None and elapsed >= args.boot_timeout:
            dlog(f"TIMEOUT: stub never answered on :{args.stub_port} within {args.boot_timeout}s (stuck at '{last_stage}').")
            _dump_tail(backend_log, "BACKEND LOG TAIL")
            subprocess.run(
                [sys.executable, str(Path(_SCRIPTS_DIR) / "preflight.py"), "report", "--diag-dir", str(diag_dir), "--quiet"],
                check=False,
            )
            dlog("Killing unresponsive backend and retrying...")
            try:
                os.kill(args.pid, signal.SIGKILL)
            except OSError:
                pass
            return 1

        # Watchdog 2: Web UI boot timeout after stub is up
        if stub_ready_at is not None and not webui_up and (now - stub_ready_at) >= args.webui_timeout:
            dlog(f"TIMEOUT: Web UI never answered on :{args.webui_port} within {args.webui_timeout}s (stuck at '{last_stage}').")
            with backend_log.open("a", encoding="utf-8", errors="replace") as bf:
                subprocess.run(
                    [sys.executable, str(Path(_SCRIPTS_DIR) / "preflight.py"), "diag"],
                    stdout=bf,
                    stderr=bf,
                    check=False,
                )
            subprocess.run(
                [sys.executable, str(Path(_SCRIPTS_DIR) / "preflight.py"), "report", "--diag-dir", str(diag_dir), "--quiet"],
                check=False,
            )
            _dump_tail(backend_log, "BACKEND LOG TAIL")
            dlog("Killing unresponsive backend and retrying...")
            try:
                os.kill(args.pid, signal.SIGKILL)
            except OSError:
                pass
            return 1

        # Real-time stall warning (never emit while waiting on user in setup mode)
        silent_for = now - last_activity
        if not in_setup and silent_for >= args.stall_warn and stall_warned_stage != last_stage:
            stall_warned_stage = last_stage
            mei_state = "extracted" if mei_announced else "not extracted yet"
            dlog(
                f"WARNING: backend may be stalled at '{last_stage}' "
                f"(no log/port progress for {int(silent_for)}s; _MEI {mei_state}; "
                f"stub={'up' if stub_up else 'down'}, webui={'up' if webui_up else 'down'})."
            )

        time.sleep(0.5)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--pid", type=int, required=True, help="Backend PID to monitor")
    p.add_argument("--stub-port", type=int, default=int(os.environ.get("STUB_PORT", "8765")))
    p.add_argument("--webui-port", type=int, default=int(os.environ.get("WEBUI_PORT", "8090")))
    p.add_argument("--boot-timeout", type=float, default=float(os.environ.get("BOOT_TIMEOUT", "300")))
    p.add_argument("--webui-timeout", type=float, default=float(os.environ.get("WEBUI_BOOT_TIMEOUT", "3600")))
    p.add_argument("--stall-warn", type=float, default=float(os.environ.get("BACKEND_STALL_WARN", "45")))
    p.add_argument("--sync-grace", type=float, default=float(os.environ.get("BACKEND_SYNC_GRACE", "8")))
    p.add_argument("--diag-dir", default=os.environ.get("NIGHTY_DIAG_DIR", "diagnostics"))
    p.add_argument("--wineprefix", default=os.environ.get("WINEPREFIX", ""))
    p.add_argument("--wine-bin", default=os.environ.get("WINE_BIN", "wine"))
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return monitor_backend(args)


if __name__ == "__main__":
    raise SystemExit(main())
