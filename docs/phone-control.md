# Phone control

`control/` is a stdlib-only service that puts the DMX rig behind a touch
UI, so the phone can change colours and scenes without ssh, Resolume or a
laptop.

## What it does

- Serves a mobile web page at `/` (big scene buttons, strip / spots colour
  and brightness, blinder on-off, eyes on-off).
- Streams Art-Net at 20 fps to the 14 nodes (`2.0.0.11-22`, `.201`,
  `.202`) so nothing times out between commands.
- Speaks the same channel maps as the existing scripts:
  - strip: RGBW, gamma 2.5, 29 universes (`artnet/pink_fuchsia.py`)
  - spots: 6 RGBW fixtures on universe `0x0D`, channels 1-24
  - blinders: one shared frame on `0x1E`, right dimmer ch 1-3, right pixels
    ch 4-78, left dimmer ch 101-102, left pixels ch 104-178
    (`artnet/eyes/engine.py`)
- Starts/stops `artnet/eyes/engine.py` as a child process. While it runs,
  the service keeps off universe `0x1E` so the two senders do not fight.

## Run it

Run it on the machine whose NIC is on the Art-Net network. Two candidates:

- Mac mini (README: ethernet on the Art-Net network, wifi for internet) -
  best, because HA is already there and the phone reaches it via the
  `mini` tailscale name.
- Dell laptop (`ARTNET_RELAY=192.168.50.217:6455` is already the eyes
  engine's relay host, and the existing scripts bind `2.0.0.5`, which looks
  like the Dell's Art-Net NIC).

```sh
LIGHTFIELD_BIND=2.0.0.5 \
LIGHTFIELD_TOKEN="$(openssl rand -hex 12)" \
python3 -m control.server
```

Then open `http://<host>:8099/?token=<token>` on the phone (or add the
token once and let the browser remember it, or put the service behind
tailscale and use the magic DNS name).

Dry run, no Art-Net traffic (safe on any box):

```sh
LIGHTFIELD_DRYRUN=1 LIGHTFIELD_HOST=127.0.0.1 \
    LIGHTFIELD_PORT=8099 python3 -m control.server
```

Safety rails: the service refuses to start when `LIGHTFIELD_TOKEN` is unset
and `LIGHTFIELD_HOST` is not loopback (`127.0.0.1`, `::1`, `localhost`), so
auth cannot be accidentally off on a LAN or Tailscale address. It also
refuses to open the real Art-Net socket without `LIGHTFIELD_BIND`: with the
default `0.0.0.0` the unicast `2.0.0.x` packets leave through the default
route, i.e. towards the house router.

## Environment

| Variable | Default | Meaning |
| --- | --- | --- |
| `LIGHTFIELD_HOST` | `0.0.0.0` | HTTP bind address; no token = loopback only |
| `LIGHTFIELD_PORT` | `8099` | HTTP port |
| `LIGHTFIELD_BIND` | none | Art-Net source IP (e.g. `2.0.0.5`); required unless dry-run |
| `LIGHTFIELD_TARGETS` | 14 nodes | comma list of unicast targets |
| `LIGHTFIELD_RELAY` | off | `host:port` extra destination (Dell relay) |
| `LIGHTFIELD_FPS` | `20` | Art-Net frame rate |
| `LIGHTFIELD_TOKEN` | off | shared secret required on every request; compared in constant time |
| `LIGHTFIELD_DRYRUN` | off | `1` = build frames, send nothing |
| `LIGHTFIELD_LOG` | off | `1` = HTTP request log |

## API

```
GET  /health                 {ok, scene, sent_packets}
GET  /api/state              scene, scenes, params, fps, eyes_running
POST /api/scene              {"name": "blackout"|"pink"|"blinders_pink"|"warm"|"custom"}
POST /api/custom             {"strip_rgb": [r,g,b], "strip_brightness": 0.4, ...}
POST /api/eyes               {"on": true, "expression": "blink"}
```

`/api/eyes` only accepts the expressions the engine implements (blink,
double_blink, slow_blink, surprise, supernova, hypnotize, love, death, idle,
scan_lr, scan_rl, ripple, plasma, pinwheel, rain, kaleidoscope, breathe,
tk_*, pf_*); anything else is a 400 and no process is spawned. While the
engine runs the service keeps streaming every other universe and leaves
`0x1E` to the engine.

Scenes: `blackout`, `pink` (the pink->fuchsia pulse), `blinders_pink`
(steady pink on both blinds), `warm`, `custom` (anything set through the
colour pickers). An internal `eyes` scene exists too (not in the picker
list) so the frame loop has a valid scene while the engine owns `0x1E`.

## Home Assistant

`ha-dashboard/lightfield-mobile.yaml` is a phone-sized Lovelace view of
scene buttons plus a status row. The `rest_command` block at the top of that
file goes into `configuration.yaml`; it points at
`http://localhost:8099` since the service runs on the HA host.

If HA should own the Art-Net output instead, install OLA on the mini and
point the animation engine at OLA; do not run both senders on `0x1E`.

## Tests

```sh
python3 -m unittest discover -s tests -v
```

Only stdlib, no venv.
