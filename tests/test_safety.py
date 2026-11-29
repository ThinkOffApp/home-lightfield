"""Tests for the startup/authorisation safety rails added after review.

Covers: auth required on a non-loopback bind, constant-time token compare,
LIGHTFIELD_BIND required outside dry-run, and the eyes expression whitelist.
"""

import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from control import server

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _free_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


class ExpressionWhitelistTests(unittest.TestCase):
    def test_matches_engine_seq_map(self):
        path = os.path.join(REPO_ROOT, "artnet", "eyes", "engine.py")
        with open(path, "r", encoding="utf-8") as fh:
            source = fh.read()
        block = source[source.index("seq_map = {"):]
        block = block[:block.index("\n            }")]
        names = set(re.findall(r"'([a-z0-9_]+)':", block))
        self.assertTrue(names, "could not parse seq_map from engine.py")
        self.assertEqual(names, set(server.EYE_EXPRESSIONS))

    def test_unknown_expression_rejected_before_spawn(self):
        ctl = server.Controller(sender=server.NullSender(), fps=5,
                                enable_eyes=True)  # not started, no thread
        with self.assertRaises(ValueError) as ctx:
            ctl.start_eyes("blink; rm -rf /")
        self.assertIn("unknown expression", str(ctx.exception))
        self.assertIsNone(ctl.eyes_process)

    def test_known_expression_passes_validation(self):
        ctl = server.Controller(sender=server.NullSender(), fps=5,
                                enable_eyes=True)
        # Patch Popen so nothing real is spawned; only args are inspected.
        captured = {}

        class FakeProc:
            pid = 12345
            def wait(self, timeout=None):
                return 0

        def fake_popen(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env")
            return FakeProc()

        real_popen = server.subprocess.Popen
        server.subprocess.Popen = fake_popen
        try:
            ctl.start_eyes("tk_plasma")
            self.assertEqual(captured["cmd"][-2:],
                             ["--expression", "tk_plasma"])
            state = ctl.state()
            self.assertEqual(state["scene"], "eyes")
            self.assertTrue(state["eyes_running"])
            # Frame loop must keep producing universes while the engine
            # runs, without the eyes universe (the engine owns 0x1E).
            name, _params = ctl._emit()
            self.assertEqual(name, "eyes")
            self.assertGreater(ctl.sender.sent_packets, 0)
            self.assertNotIn(server.scenes.EYES_UNIVERSE,
                             ctl.sender.last_frame)
        finally:
            server.subprocess.Popen = real_popen
            ctl.eyes_process = None


class ConstantTimeAuthTests(unittest.TestCase):
    def setUp(self):
        self.ctl = server.Controller(sender=server.NullSender(), fps=5,
                                     enable_eyes=False).start()
        handler = server.make_handler(self.ctl, token="s3cret")
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.ctl.stop()

    def _get(self, path, token):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        if token is not None:
            req.add_header("X-Auth-Token", token)
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, res.read()

    def test_wrong_token_401(self):
        for bad in ("", "s3cre", "s3crets", "S3CRET"):
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                self._get("/api/state", bad)
            self.assertEqual(ctx.exception.code, 401)

    def test_query_token_accepted(self):
        status, _body = self._get("/health?token=s3cret", None)
        self.assertEqual(status, 200)

    def test_local_style_non_ascii_header_does_not_crash(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/api/state", "s3cret\u00e9")
        self.assertEqual(ctx.exception.code, 401)


class StartupGuardTests(unittest.TestCase):
    def _run(self, env, timeout=15):
        full = {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        full.update(env)
        proc = subprocess.run([sys.executable, "-m", "control.server"],
                              cwd=REPO_ROOT, env=full, timeout=timeout,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        return proc.returncode, proc.stdout.decode()

    def test_no_token_non_loopback_refused(self):
        code, out = self._run({"LIGHTFIELD_HOST": "0.0.0.0",
                               "LIGHTFIELD_DRYRUN": "1"})
        self.assertNotEqual(code, 0)
        self.assertIn("refusing to start", out)
        self.assertIn("LIGHTFIELD_TOKEN", out)

    def test_no_bind_outside_dryrun_refused(self):
        code, out = self._run({"LIGHTFIELD_TOKEN": "x",
                               "LIGHTFIELD_HOST": "127.0.0.1",
                               "LIGHTFIELD_PORT": str(_free_port())})
        self.assertNotEqual(code, 0)
        self.assertIn("LIGHTFIELD_BIND is required", out)

    def test_tokenless_loopback_dryrun_starts(self):
        port = _free_port()
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"),
               "LIGHTFIELD_HOST": "127.0.0.1",
               "LIGHTFIELD_PORT": str(port),
               "LIGHTFIELD_DRYRUN": "1"}
        proc = subprocess.Popen([sys.executable, "-m", "control.server"],
                                cwd=REPO_ROOT, env=env,
                                stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT)
        try:
            line = proc.stdout.readline().decode()
            self.assertIn("auth=off", line)
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/health", timeout=5) as res:
                self.assertEqual(res.status, 200)
                self.assertTrue(json.loads(res.read())["ok"])
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


if __name__ == "__main__":
    unittest.main()
