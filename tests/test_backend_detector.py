from __future__ import annotations

import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import backend_detector as bd  # noqa: E402


REAL_BOOT_SAMPLE = """\
2026-12-04 13:43:48,485 - INFO - discord identity: Chrome 159 -> Chrome 152
[STUBWV] create_window title='Nighty' url='https://nighty.one/download/files/ui/loading.html'
[STUBWV] CTL server up (threaded) on 127.0.0.1:8765
2026-12-04 13:43:52,400 - INFO - Logging in using static token.
2026-12-04 13:43:54,525 - INFO - Connected to Gateway (session ID: abc).
2026-12-04 13:43:59,045 - INFO - Logged in as nightyyyyyyyyyy#8561
2026-12-04 13:43:59,715 - INFO - Connected to the server.
2026-12-04 13:44:01,428 - INFO - CF - 3_rest: OK
2026-12-04 13:44:02,201 - INFO - Browser API available at: http://127.0.0.1:8090
 * Serving Flask app 'Nighty'
2026-12-04 13:44:06,378 - INFO - Commands synced
"""


class ParseBootSignalsTests(unittest.TestCase):
    def test_parses_full_nighty_boot_sequence(self) -> None:
        res = bd.parse_boot_signals(REAL_BOOT_SAMPLE)
        self.assertEqual(res["stage"], "commands_synced")
        self.assertEqual(res["account"], "nightyyyyyyyyyy#8561")
        self.assertTrue(res["commands_synced"])
        self.assertTrue(res["cf_ok"])
        self.assertFalse(res["bot_unauthorized"])
        self.assertEqual(res["known_failures"], [])

    def test_detects_setup_auth_page(self) -> None:
        log = "[STUBWV] CTL server up (threaded) on 127.0.0.1:8765\n[STUBWV] load_url: https://nighty.one/download/files/ui/auth.html\n"
        res = bd.parse_boot_signals(log)
        self.assertEqual(res["stage"], "setup_required")
        self.assertTrue(res["setup_url"])

    def test_detects_known_failure_and_unauthorized_bot(self) -> None:
        log = "KeyError('motd')\ndiscord.errors.NotFound: 404 Not Found (error code: 10003): Unknown Channel\n"
        res = bd.parse_boot_signals(log)
        self.assertTrue(res["bot_unauthorized"])
        ids = {f["id"] for f in res["known_failures"]}  # type: ignore[index]
        self.assertIn("missing-license", ids)


class ResolveWebAccessTests(unittest.TestCase):
    def test_uses_pterodactyl_server_ip_and_server_port(self) -> None:
        env = {"SERVER_IP": "203.0.113.42", "SERVER_PORT": "2005", "WEBUI_PORT": "8090", "STUB_PORT": "8765"}
        info = bd.resolve_web_access(env=env, allow_public_lookup=False)
        self.assertEqual(info["ip"], "203.0.113.42")
        self.assertEqual(info["ip_source"], "pterodactyl")
        self.assertEqual(info["port"], "2005")
        self.assertEqual(info["url"], "http://203.0.113.42:2005/")

    def test_ignores_unspecified_bind_ip_and_falls_back(self) -> None:
        env = {"SERVER_IP": "0.0.0.0", "BRIDGE_PORT": "2005"}
        with patch.object(bd, "_fetch_public_ip", return_value="198.51.100.7"):
            info = bd.resolve_web_access(env=env, allow_public_lookup=True)
        self.assertEqual(info["ip"], "198.51.100.7")
        self.assertEqual(info["ip_source"], "public")
        self.assertEqual(info["url"], "http://198.51.100.7:2005/")


class RenderBannerTests(unittest.TestCase):
    def test_clears_console_and_renders_cyan_to_ocean_gradient(self) -> None:
        access = {"ip": "203.0.113.42", "port": "2005", "webui_port": "8090", "stub_port": "8765", "url": "http://203.0.113.42:2005/"}
        out = bd.render_launched_banner(
            access=access,
            account="nighty#1234",
            boot_seconds=14.2,
            wine_version="wine-11.5 (Staging)",
            arch="x86_64",
            diag_dir="/home/container/diagnostics",
            commands_synced=True,
            cf_ok=True,
            clear_screen=True,
        )
        self.assertTrue(out.startswith("\033[2J\033[H"))
        self.assertIn("\033[38;2;0;245;255m", out)
        self.assertIn("\033[38;2;0;82;204m", out)
        self.assertIn("http://203.0.113.42:2005/", out)
        self.assertIn("nighty#1234", out)
        self.assertIn("Commands Synced", out)
        self.assertIn("Bridge :2005", out)


class MonitorLiveFlowTests(unittest.TestCase):
    def test_monitor_detects_real_time_launch_and_renders_banner(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            diag = Path(tmp)
            backend_log = diag / "backend.log"
            nighty_log = diag / "nighty.log"
            backend_log.write_text("", encoding="utf-8")
            nighty_log.write_text("", encoding="utf-8")

            stub_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            stub_sock.bind(("127.0.0.1", 0))
            stub_sock.listen(5)
            stub_port = stub_sock.getsockname()[1]

            web_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            web_sock.bind(("127.0.0.1", 0))
            web_sock.listen(5)
            web_port = web_sock.getsockname()[1]

            proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
            try:
                def feed_logs() -> None:
                    time.sleep(0.3)
                    nighty_log.write_text(
                        "2026-12-04 13:43:59,045 - INFO - Logged in as nighty_test#0001\n"
                        "2026-12-04 13:44:06,378 - INFO - Commands synced\n",
                        encoding="utf-8",
                    )

                feeder = threading.Thread(target=feed_logs, daemon=True)
                feeder.start()

                args = bd.build_parser().parse_args([
                    "--pid", str(proc.pid),
                    "--stub-port", str(stub_port),
                    "--webui-port", str(web_port),
                    "--boot-timeout", "10",
                    "--webui-timeout", "10",
                    "--stall-warn", "30",
                    "--sync-grace", "1",
                    "--diag-dir", str(diag),
                    "--wine-bin", "wine",
                ])

                with patch.dict(os.environ, {"SERVER_IP": "198.51.100.10", "SERVER_PORT": "2005"}), \
                     patch.object(bd, "_detect_wine_version", return_value="wine-11.5 (Staging)"), \
                     patch.object(bd, "_is_onboarded", return_value=True), \
                     patch.object(bd, "_query_stub_events", return_value={"current_url": ""}):
                    import io
                    from contextlib import redirect_stdout
                    buf = io.StringIO()
                    with redirect_stdout(buf):
                        rc = bd.monitor_backend(args)
                output = buf.getvalue()
                self.assertEqual(rc, 0)
                self.assertIn("http://198.51.100.10:2005/", output)
                self.assertIn("nighty_test#0001", output)
                self.assertIn("Backend Launched & Online", output)
            finally:
                proc.terminate()
                proc.wait(timeout=5)
                stub_sock.close()
                web_sock.close()


if __name__ == "__main__":
    unittest.main()
