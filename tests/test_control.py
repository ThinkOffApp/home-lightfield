import json
import socket
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

from control import artnet, fixtures, scenes, server


class PacketTests(unittest.TestCase):
    def test_roundtrip(self):
        dmx = bytes(range(256)) + bytes(256)
        pkt = artnet.build_packet(universe=0x1E, dmx=dmx, sequence=7)
        self.assertTrue(pkt.startswith(b"Art-Net\x00"))
        parsed = artnet.parse_packet(pkt)
        self.assertEqual(parsed["opcode"], 0x5000)
        self.assertEqual(parsed["version"], 14)
        self.assertEqual(parsed["sequence"], 7)
        self.assertEqual(parsed["universe"], 0x1E)
        self.assertEqual(parsed["length"], 512)
        self.assertEqual(parsed["dmx"], dmx)
        self.assertEqual(len(pkt), 530)

    def test_sequence_wraps(self):
        sender = artnet.ArtNetSender.__new__(artnet.ArtNetSender)
        sender.sequence = 255
        self.assertEqual(sender._next_sequence(), 0)

    def test_short_payload_is_padded(self):
        parsed = artnet.parse_packet(artnet.build_packet(0, b"\x01\x02"))
        self.assertEqual(parsed["length"], 512)
        self.assertEqual(parsed["dmx"][:2], b"\x01\x02")

    def test_oversize_rejected(self):
        with self.assertRaises(ValueError):
            artnet.build_packet(0, bytes(513))


class FrameTests(unittest.TestCase):
    def test_strip_universe_map(self):
        self.assertEqual(len(artnet.STRIP_UNIVERSES), 29)
        self.assertNotIn(artnet.SPOTS_UNIVERSE, artnet.STRIP_UNIVERSES)
        self.assertNotIn(artnet.RIGHT_BLINDER_UNIVERSE, artnet.STRIP_UNIVERSES)
        self.assertNotIn(artnet.LEFT_BLINDER_UNIVERSE, artnet.STRIP_UNIVERSES)

    def test_strip_frame_solid_rgbw(self):
        dmx = fixtures.strip_frame((255, 105, 180), 0.2)
        self.assertEqual(len(dmx), 512)
        self.assertEqual(dmx[0], 51)      # gamma 2.5 at 20% of 255
        self.assertEqual(dmx[3], 0)       # white channel always zero
        self.assertEqual(dmx[4:8], dmx[0:4])
        self.assertEqual(dmx[508], 51)

    def test_strip_zero_is_dark(self):
        dmx = fixtures.strip_frame((255, 255, 255), 0.0)
        self.assertEqual(set(dmx), {0})

    def test_spots_layout(self):
        dmx = fixtures.spot_frame((200, 100, 50), 0.5)
        self.assertEqual(list(dmx[0:4]), [100, 50, 25, 0])
        self.assertEqual(list(dmx[20:24]), [100, 50, 25, 0])
        self.assertEqual(set(dmx[24:]), {0})

    def test_blinder_layout(self):
        dmx = fixtures.blinder_frame((255, 105, 180), (10, 20, 30), 1.0)
        self.assertEqual(list(dmx[0:3]), [255, 255, 255])
        self.assertEqual(list(dmx[3:6]), [10, 20, 30])
        self.assertEqual(list(dmx[75:78]), [10, 20, 30])
        self.assertEqual(list(dmx[100:102]), [255, 255])
        self.assertEqual(list(dmx[103:106]), [255, 105, 180])
        self.assertEqual(list(dmx[175:178]), [255, 105, 180])
        self.assertEqual(set(dmx[178:]), {0})

    def test_build_frame_covers_all_universes(self):
        universes = fixtures.build_frame((1, 2, 3), 0.5, (4, 5, 6), 0.5,
                                        (7, 8, 9), (10, 11, 12))
        self.assertEqual(sorted(universes), sorted(artnet.ALL_UNIVERSES))
        self.assertEqual(len(universes), 32)
        for payload in universes.values():
            self.assertEqual(len(payload), 512)


class SceneTests(unittest.TestCase):
    def test_registry_names(self):
        reg = scenes.SceneRegistry()
        self.assertEqual(reg.get("blackout").name, "blackout")
        with self.assertRaises(ValueError):
            reg.get("nope")

    def test_blackout_is_black_everywhere(self):
        universes = scenes.universes_for(scenes.Blackout().frame(0))
        self.assertEqual(sum(sum(p) for p in universes.values()), 0)

    def test_pink_pulses(self):
        scene = scenes.PinkFuchsia()
        a = scenes.universes_for(scene.frame(0.0))
        b = scenes.universes_for(scene.frame(3.14))
        strip_uni = artnet.STRIP_UNIVERSES[0]
        self.assertNotEqual(a[strip_uni], b[strip_uni])
        self.assertEqual(a[strip_uni][0], b[strip_uni][0])  # red held at max

    def test_custom_clamps(self):
        reg = scenes.SceneRegistry()
        reg.set_custom({"strip_rgb": (999, -5, 12.7), "strip_brightness": 7})
        params = reg.get("custom").frame(0)
        self.assertEqual(params["strip_rgb"], (255, 0, 12))
        self.assertEqual(params["strip_brightness"], 1.0)
        with self.assertRaises(ValueError):
            reg.set_custom({"bogus": 1})


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.sink = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sink.bind(("127.0.0.1", 0))
        self.sink.settimeout(3)
        self._saved_port = artnet.DMX_PORT
        artnet.DMX_PORT = self.sink.getsockname()[1]
        self.sender = artnet.ArtNetSender(bind_ip="127.0.0.1",
                                          targets=["127.0.0.1"])
        self.ctl = server.Controller(sender=self.sender, fps=20,
                                     enable_eyes=False).start()

    def tearDown(self):
        self.ctl.stop()
        artnet.DMX_PORT = self._saved_port
        self.sink.close()

    def test_streams_all_universes(self):
        universes = set()
        for _ in range(32 * 3):
            data, _addr = self.sink.recvfrom(2048)
            universes.add(artnet.parse_packet(data)["universe"])
            if len(universes) == 32:
                break
        self.assertEqual(universes, set(artnet.ALL_UNIVERSES))

    def test_blackout_scene_sends_zero(self):
        self.ctl.set_scene("blackout")
        for _ in range(6):
            data, _addr = self.sink.recvfrom(2048)
            self.assertEqual(set(artnet.parse_packet(data)["dmx"]), {0})

    def test_scene_switch_and_custom(self):
        state = self.ctl.set_scene("blinders_pink")
        self.assertEqual(state["scene"], "blinders_pink")
        state = self.ctl.set_custom({"strip_brightness": 0.5})
        self.assertEqual(state["scene"], "custom")
        self.assertAlmostEqual(state["params"]["strip_brightness"], 0.5)

    def test_blinders_pink_pixels(self):
        self.ctl.set_scene("blinders_pink")
        # Frames queued before the switch are still in the socket buffer;
        # read past them and keep the newest blinder frame.
        frame = None
        for _ in range(32 * 8):
            data, _addr = self.sink.recvfrom(2048)
            parsed = artnet.parse_packet(data)
            if parsed["universe"] == artnet.RIGHT_BLINDER_UNIVERSE:
                frame = parsed["dmx"]
        self.assertIsNotNone(frame)
        self.assertEqual(list(frame[3:6]), [255, 105, 180])


class HttpTests(unittest.TestCase):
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

    def _get(self, path, token="s3cret"):
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}{path}")
        if token:
            req.add_header("X-Auth-Token", token)
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, res.read()

    def _post(self, path, body):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}{path}",
            data=json.dumps(body).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     "X-Auth-Token": "s3cret"},
        )
        with urllib.request.urlopen(req, timeout=5) as res:
            return res.status, json.loads(res.read())

    def test_ui_served(self):
        status, body = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn(b"<title>Lightfield</title>", body)

    def test_auth_required(self):
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            self._get("/api/state", token=None)
        self.assertEqual(ctx.exception.code, 401)

    def test_state_scene_custom(self):
        _status, body = self._get("/api/state")
        state = json.loads(body)
        self.assertEqual(state["scene"], "blackout")
        self.assertEqual(len(state["scenes"]), 5)
        _status, state = self._post("/api/scene", {"name": "pink"})
        self.assertEqual(state["scene"], "pink")
        _status, state = self._post("/api/custom", {"strip_rgb": [255, 0, 0],
                                                    "strip_brightness": 0.4})
        self.assertEqual(state["scene"], "custom")
        self.assertEqual(state["params"]["strip_rgb"], [255, 0, 0])

    def test_bad_scene_is_400(self):
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/api/scene",
            data=json.dumps({"name": "nope"}).encode(), method="POST",
            headers={"Content-Type": "application/json",
                     "X-Auth-Token": "s3cret"},
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(req, timeout=5)
        self.assertEqual(ctx.exception.code, 400)

    def test_health(self):
        status, body = self._get("/health")
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])


if __name__ == "__main__":
    unittest.main()
