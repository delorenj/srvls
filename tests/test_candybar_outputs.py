"""Candybar inventory output contracts, with no host processes or public HTTP."""
import io
import json
import re
import runpy
import socket
import subprocess
import threading
import time
import unittest
import urllib.request
from contextlib import ExitStack, contextmanager, redirect_stdout
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

WAVE = {
    "cache-prune-codex-tmp": ("17 * * * *", "America/New_York"),
    "cache-prune-daily": ("23 5 * * *", "America/New_York"),
    "cache-prune": ("7 5 * * 0", "America/New_York"),
    "docker-prune": ("41 5 * * *", "America/New_York"),
    "state-maintain": ("40 5 * * *", "America/New_York"),
    "user-logrotate": ("17 5 * * *", "America/New_York"),
    "zellij-ark": ("*/2 * * * *", "UTC"),
    "gnome-shell-restart": ("0 * * * *", "America/New_York"),
    "srvls-metrics": ("*/5 * * * *", "UTC"),
    "srvls-snapshot": ("10 4 * * *", "America/New_York"),
}
BARS = [dict(id=f"fixture-{n}", name=n, schedule=s, timezone=z, enabled=n != "srvls-snapshot")
        for n, (s, z) in WAVE.items()]
NATIVE = dict(type="usr-svc", name="private-native.service", state="active/running",
              schedule="", source="fixture", detail="private")


class Escape(BaseException):
    """Must not be swallowed by the collector's API-failure fallback."""


class RegistryOutputsTest(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.allowed = set()
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        connect = socket.socket.connect
        connect_ex = socket.socket.connect_ex

        def deny(*args, **kwargs):
            raise Escape("subprocess prohibited in private collector tests")

        def guard_connect(sock, address):
            if address not in self.allowed:
                raise Escape(f"socket outside private allowlist: {address!r}")
            return connect(sock, address)

        def guard_connect_ex(sock, address):
            if address not in self.allowed:
                raise Escape(f"socket outside private allowlist: {address!r}")
            return connect_ex(sock, address)

        def guard_http(url, *args, **kwargs):
            parsed = urlsplit(url.full_url if isinstance(url, urllib.request.Request) else url)
            if parsed.scheme != "http" or (parsed.hostname, parsed.port) not in self.allowed or parsed.path != "/candybars":
                raise Escape("HTTP outside private registry allowlist")
            return opener.open(url, *args, **kwargs)

        for name in ("run", "check_output", "Popen"):
            self.stack.enter_context(patch.object(subprocess, name, deny))
        self.stack.enter_context(patch.object(socket.socket, "connect", guard_connect))
        self.stack.enter_context(patch.object(socket.socket, "connect_ex", guard_connect_ex))
        self.stack.enter_context(patch.object(urllib.request, "urlopen", guard_http))
        self.state = runpy.run_path(str(Path(__file__).resolve().parents[1] / "srvls"), run_name="private_srvls")["collect_all"].__globals__
        for name in ("collect_cron", "collect_docker", "collect_pm2"):
            self.stack.enter_context(patch.dict(self.state, {name: list}))
        self.stack.enter_context(patch.dict(self.state, {"_systemd": lambda scope: [NATIVE] if scope == "user" else []}))

    @contextmanager
    def api(self, bars=BARS, hang=False):
        release, accepted = threading.Event(), threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                accepted.set()
                if hang:
                    release.wait(8)
                    return
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps(bars).encode())

            def log_message(self, format, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        address = server.server_address
        self.allowed.add(address)
        self.state["CANDYBAR_API"] = f"http://{address[0]}:{address[1]}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield accepted
        finally:
            release.set()
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
            self.allowed.remove(address)

    def render(self, mode, items):
        output = io.StringIO()
        with redirect_stdout(output):
            if mode == "json":
                print(json.dumps(items))
            else:
                self.state["out_" + mode](items)
        return output.getvalue()

    def test_all_ten_full_schedules_and_paused_state_in_every_output(self):
        with self.api():
            items = self.state["collect_all"]()
        self.assertIn(NATIVE, items)
        self.assertEqual(len(items), 11)
        for mode in ("table", "json", "md", "prom"):
            output = self.render(mode, items)
            for name, (cron, zone) in WAVE.items():
                with self.subTest(mode=mode, name=name):
                    if mode == "json":
                        row = next(i for i in json.loads(output) if i["name"] == name)
                        self.assertEqual(row["cron"], cron)
                        self.assertEqual(row["timezone"], zone)
                    else:
                        row = next(line for line in output.splitlines() if
                                   (line.startswith(f"candybar  {name} ") if mode == "table" else
                                    line.startswith(f"| {name} |") if mode == "md" else
                                    f'name="{name}"' in line))
                        self.assertIn(cron, row)
                        if zone != "UTC" or mode == "prom":
                            self.assertIn(zone, row)
            self.assertIn("disabled", output)
        prom = self.render("prom", items)
        self.assertEqual(sum(line.startswith("srvls_candybar_info{") for line in prom.splitlines()), 10)
        self.assertIn('srvls_items{type="candybar",state="enabled"} 9', prom)
        self.assertIn('srvls_items{type="candybar",state="disabled"} 1', prom)
        bars = [item for item in items if item["type"] == "candybar"]
        self.assertEqual({i["name"]: (i["cron"], i["timezone"]) for i in bars}, WAVE)

    def test_info_escaping_and_duplicate_identity_are_bounded(self):
        bar = dict(BARS[0], name='quoted"back\\slash\nname', schedule='cron"\\\n', timezone='zone"\\\n', description="not-a-label", id="not-an-invocation-label")
        with self.api([bar, dict(bar, enabled=False)]):
            items = self.state["collect_all"]()
        prom = self.render("prom", items)
        lines = [line for line in prom.splitlines() if line.startswith("srvls_candybar_info{")]
        self.assertEqual(len(lines), 1)
        encoded = re.findall(r'(\w+)=("(?:\\.|[^"\\])*")', lines[0])
        labels = {k: json.loads(v) for k, v in encoded}
        self.assertEqual(labels, dict(name=bar["name"], schedule=bar["schedule"], timezone=bar["timezone"], state="disabled"))
        self.assertNotIn(bar["id"], prom)
        self.assertNotIn(bar["description"], prom)
        self.assertIn('srvls_items{type="candybar",state="enabled"} 1', prom)
        self.assertIn('srvls_items{type="candybar",state="disabled"} 1', prom)

    def test_real_five_second_timeout_leaves_native_inventory_usable(self):
        with self.api(hang=True) as accepted:
            started = time.monotonic()
            items = self.state["collect_all"]()
            elapsed = time.monotonic() - started
            self.assertTrue(accepted.is_set())
            self.assertGreaterEqual(elapsed, 4.5)
            self.assertLess(elapsed, 6.5)
            self.assertEqual(items, [NATIVE])

    def test_escape_guards_fail_closed(self):
        for name in ("run", "check_output", "Popen"):
            with self.assertRaises(Escape):
                getattr(subprocess, name)(["systemctl", "--user", "restart", "private"])
        with self.assertRaises(Escape):
            urllib.request.urlopen("http://127.0.0.1:8700/candybars")
        with self.assertRaises(Escape):
            urllib.request.urlopen("https://example.org/candybars")
        with socket.socket() as sock, self.assertRaises(Escape):
            sock.connect(("127.0.0.1", 8700))
        with self.api():
            self.assertEqual(len(self.state["collect_candybar"]()), 10)


if __name__ == "__main__":
    unittest.main()
