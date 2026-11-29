"""Phone control service for the home-lightfield DMX rig.

Single-file stdlib HTTP server (no Flask, no venv) that:

  * serves a touch-first web UI at /
  * accepts scene / colour commands at /api/*
  * keeps an Art-Net frame stream running at a fixed FPS so nodes do not
    drop out on timeout
  * optionally starts and stops the eye-tracking engine

Run on the machine whose NIC is on the Art-Net network:

    LIGHTFIELD_BIND=2.0.0.5 LIGHTFIELD_TOKEN=<secret> \
        python3 -m control.server

Environment:
  LIGHTFIELD_HOST      HTTP bind address, default 0.0.0.0; refused with no
                       token unless it is a loopback address (127.0.0.1)
  LIGHTFIELD_PORT      HTTP port, default 8099
  LIGHTFIELD_BIND      Art-Net source IP (e.g. 2.0.0.5); REQUIRED unless
                       LIGHTFIELD_DRYRUN=1, so packets cannot leak out the
                       default route
  LIGHTFIELD_TARGETS   comma list, default 2.0.0.11..22 + .201/.202
  LIGHTFIELD_RELAY     host:port relay for blinders frames, default off
  LIGHTFIELD_FPS       frame rate, default 20
  LIGHTFIELD_TOKEN     shared secret; when set, required on every request
  LIGHTFIELD_DRYRUN    "1" = build frames, do not send

Safety: the service refuses to start with auth off on a non-loopback bind
address, and refuses to open a real Art-Net socket without LIGHTFIELD_BIND.
"""

import hmac
import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import artnet, scenes

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.dirname(HERE)
UI_PATH = os.path.join(HERE, "ui", "index.html")

# Expressions the eyes engine understands (artnet/eyes/engine.py seq_map).
# Kept here so /api/eyes can reject anything else before spawning a process.
EYE_EXPRESSIONS = frozenset({
    "blink", "double_blink", "slow_blink", "surprise", "supernova",
    "hypnotize", "love", "death", "idle", "scan_lr", "scan_rl", "ripple",
    "plasma", "pinwheel", "rain", "kaleidoscope", "breathe", "tk_ripple",
    "tk_plasma", "tk_pinwheel", "tk_kaleidoscope", "tk_spiral", "pf_ripple",
    "pf_plasma", "pf_spiral",
})

LOOPBACK_HOSTS = ("127.0.0.1", "::1", "localhost")


class NullSender:
    """Sender used in dry-run mode and tests: records instead of sending."""

    def __init__(self):
        self.sent_packets = 0
        self.last_error = None
        self.last_frame = None

    def send(self, universe, dmx):
        self.sent_packets += 1
        self.last_frame = (universe, bytes(dmx))

    def send_frame(self, universes):
        self.sent_packets += len(universes)
        self.last_frame = universes

    def close(self):
        pass


class Controller:
    def __init__(self, sender=None, fps=None, enable_eyes=True,
                 render_eyes_frames=False):
        self.registry = scenes.SceneRegistry()
        self.scene_name = "blackout"
        self.sender = sender or NullSender()
        self.fps = fps or int(os.environ.get("LIGHTFIELD_FPS", "20"))
        self.enable_eyes = enable_eyes
        # When the eyes engine runs it owns universe 0x1E; the service then
        # keeps sending everything else so the strip keeps refreshing.
        self.render_eyes_frames = render_eyes_frames
        self.eyes_process = None
        self.lock = threading.Lock()
        self.started = time.monotonic()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="artnet-loop",
                                        daemon=True)

    # ---- lifecycle -----------------------------------------------------
    def start(self):
        self._thread.start()
        return self

    def stop(self):
        self._stop.set()
        self._thread.join(timeout=2)
        self.stop_eyes()
        self.sender.close()

    def _run(self):
        period = 1.0 / self.fps
        while not self._stop.is_set():
            tick = time.monotonic()
            try:
                self._emit()
            except Exception as exc:  # never kill the stream on a bad frame
                self.sender.last_error = f"frame error: {exc}"
            elapsed = time.monotonic() - tick
            self._stop.wait(max(0.0, period - elapsed))

    def _emit(self):
        with self.lock:
            scene = self.registry.get(self.scene_name)
            name = self.scene_name
            eyes_running = self.eyes_process is not None
            t = time.monotonic() - self.started
            params = scene.frame(t)
        universes = scenes.universes_for(params)
        if eyes_running and not self.render_eyes_frames:
            universes.pop(scenes.EYES_UNIVERSE, None)
        self.sender.send_frame(universes)
        return name, params

    # ---- commands ------------------------------------------------------
    def set_scene(self, name):
        self.registry.get(name)  # raises ValueError on unknown
        with self.lock:
            self.scene_name = name
        if name != "eyes" and self.eyes_process is not None:
            self.stop_eyes()
        return self.state()

    def set_custom(self, payload):
        with self.lock:
            self.registry.set_custom(payload)
            self.scene_name = "custom"
        return self.state()

    def start_eyes(self, expression=None):
        if not self.enable_eyes:
            raise RuntimeError("eyes engine disabled on this host")
        if self.eyes_process is not None:
            return self.state()
        engine = os.path.join(REPO_ROOT, "artnet", "eyes", "engine.py")
        if not os.path.exists(engine):
            raise RuntimeError(f"eyes engine not found at {engine}")
        cmd = [sys.executable, engine]
        if expression:
            if expression not in EYE_EXPRESSIONS:
                raise ValueError(
                    f"unknown expression {expression!r}; known: "
                    + ", ".join(sorted(EYE_EXPRESSIONS)))
            cmd += ["--expression", expression]
        env = dict(os.environ)
        env.setdefault("ARTNET_BIND", os.environ.get("LIGHTFIELD_BIND", "0.0.0.0"))
        self.eyes_process = subprocess.Popen(
            cmd, cwd=os.path.join(REPO_ROOT, "artnet", "eyes"), env=env,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        with self.lock:
            self.scene_name = "eyes"
        return self.state()

    def stop_eyes(self):
        proc, self.eyes_process = self.eyes_process, None
        if proc is None:
            return
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def state(self):
        with self.lock:
            scene = self.registry.get(self.scene_name)
            params = scene.frame(time.monotonic() - self.started)
            return {
                "scene": self.scene_name,
                "scenes": self.registry.list(),
                "params": params,
                "fps": self.fps,
                "eyes_running": self.eyes_process is not None,
                "sent_packets": getattr(self.sender, "sent_packets", 0),
                "last_error": getattr(self.sender, "last_error", None),
                "targets": getattr(self.sender, "targets",
                                   artnet.DEFAULT_TARGETS),
                "uptime_s": round(time.monotonic() - self.started, 1),
            }


def make_handler(controller, token=None):
    class Handler(BaseHTTPRequestHandler):
        server_version = "lightfield-control/1.0"

        def log_message(self, fmt, *args):
            if os.environ.get("LIGHTFIELD_LOG"):
                super().log_message(fmt, *args)

        # ---- helpers ---------------------------------------------------
        def _authorised(self, query):
            if not token:
                return True
            supplied = (self.headers.get("X-Auth-Token")
                        or query.get("token", [""])[0]) or ""
            return hmac.compare_digest(supplied.encode("utf-8"),
                                       token.encode("utf-8"))

        def _send(self, status, body, content_type="application/json"):
            if isinstance(body, (dict, list)):
                body = json.dumps(body).encode()
            elif isinstance(body, str):
                body = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _json_body(self):
            length = int(self.headers.get("Content-Length") or 0)
            if not length:
                return {}
            try:
                return json.loads(self.rfile.read(length) or b"{}")
            except json.JSONDecodeError:
                raise ValueError("body is not valid JSON")

        # ---- routes ----------------------------------------------------
        def do_GET(self):
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            if not self._authorised(query):
                return self._send(401, {"error": "unauthorised"})
            if parsed.path in ("/", "/index.html"):
                with open(UI_PATH, "rb") as fh:
                    return self._send(200, fh.read(), "text/html; charset=utf-8")
            if parsed.path == "/health":
                state = controller.state()
                return self._send(200, {
                    "ok": True,
                    "scene": state["scene"],
                    "sent_packets": state["sent_packets"],
                    "last_error": state["last_error"],
                })
            if parsed.path == "/api/state":
                return self._send(200, controller.state())
            return self._send(404, {"error": "not found"})

        def do_POST(self):
            parsed = urllib.parse.urlparse(self.path)
            query = urllib.parse.parse_qs(parsed.query)
            if not self._authorised(query):
                return self._send(401, {"error": "unauthorised"})
            try:
                body = self._json_body()
            except ValueError as exc:
                return self._send(400, {"error": str(exc)})

            if parsed.path == "/api/scene":
                try:
                    return self._send(200, controller.set_scene(body.get("name")))
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
            if parsed.path == "/api/custom":
                try:
                    return self._send(200, controller.set_custom(body))
                except (ValueError, KeyError) as exc:
                    return self._send(400, {"error": str(exc)})
            if parsed.path == "/api/eyes":
                try:
                    if body.get("on"):
                        return self._send(200,
                                          controller.start_eyes(body.get("expression")))
                    return self._send(200, controller.stop_eyes() or controller.state())
                except ValueError as exc:
                    return self._send(400, {"error": str(exc)})
                except RuntimeError as exc:
                    return self._send(409, {"error": str(exc)})
            return self._send(404, {"error": "not found"})

    return Handler


def build_controller():
    dry_run = os.environ.get("LIGHTFIELD_DRYRUN") == "1"
    targets = os.environ.get("LIGHTFIELD_TARGETS")
    targets = [t.strip() for t in targets.split(",")] if targets else None
    relay = os.environ.get("LIGHTFIELD_RELAY")
    relay = tuple(relay.rsplit(":", 1)) if relay else None
    if relay:
        relay = (relay[0], int(relay[1]))
    sender = None
    if not dry_run:
        bind_ip = os.environ.get("LIGHTFIELD_BIND")
        if not bind_ip:
            raise SystemExit(
                "LIGHTFIELD_BIND is required outside dry-run (e.g. 2.0.0.5). "
                "Without it the unicast 2.0.0.x packets leave through the "
                "default route, i.e. to the house router. Set "
                "LIGHTFIELD_DRYRUN=1 for a no-send run.")
        sender = artnet.ArtNetSender(
            bind_ip=bind_ip,
            targets=targets,
            relay=relay,
        )
    return Controller(sender=sender)


def main():
    host = os.environ.get("LIGHTFIELD_HOST", "0.0.0.0")
    port = int(os.environ.get("LIGHTFIELD_PORT", "8099"))
    token = os.environ.get("LIGHTFIELD_TOKEN") or None
    if not token and host not in LOOPBACK_HOSTS:
        raise SystemExit(
            f"refusing to start: no LIGHTFIELD_TOKEN and LIGHTFIELD_HOST={host} "
            "is not loopback. Anyone on the LAN or Tailscale could drive the "
            "lights and start the eyes process. Set LIGHTFIELD_TOKEN, or "
            "LIGHTFIELD_HOST=127.0.0.1 for a local-only run.")
    controller = build_controller().start()
    httpd = ThreadingHTTPServer((host, port), make_handler(controller, token))
    print(f"lightfield-control on http://{host}:{port} "
          f"(fps={controller.fps}, targets={len(controller.state()['targets'])}, "
          f"auth={'on' if token else 'off'})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        controller.stop()
        httpd.server_close()


if __name__ == "__main__":
    main()
