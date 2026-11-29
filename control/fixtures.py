"""DMX frame construction for the Helsinki rig.

Channel maps are copied from the working scripts, not invented:

  strip      RGBW, 4 channels per pixel, all universes except spots and
             blinders (artnet/pink_fuchsia.py)
  spots      6 RGBW fixtures at channels 1-24 of universe 0x0D
             (artnet/pink_fuchsia.py)
  blinders   one shared frame on universe 0x1E:
             ch 1-3 right dimmer, ch 4-78 right 25 RGB pixels,
             ch 101-102 left dimmer, ch 104-178 left 25 RGB pixels
             (artnet/eyes/engine.py build_dmx_frames)

All values are 0-255. Brightness is applied as a plain scale, the way the
existing scripts do it; gamma correction stays in the scene layer.
"""

from . import artnet

GAMMA = 2.5


def _blank():
    return bytearray(512)


def gamma_scaled(value, brightness):
    """Gamma-correct at full range, then scale down (pink_fuchsia.py gc())."""
    if value <= 0 or brightness <= 0:
        return 0
    corrected = 255 * (value / 255.0) ** GAMMA
    return max(0, min(255, int(corrected * brightness)))


def strip_frame(rgb, brightness):
    """Fill one strip universe with a solid RGBW colour."""
    dmx = _blank()
    r, g, b = rgb
    rg = gamma_scaled(r, brightness)
    gg = gamma_scaled(g, brightness)
    bg = gamma_scaled(b, brightness)
    for ch in range(0, 512, 4):
        dmx[ch] = rg
        dmx[ch + 1] = gg
        dmx[ch + 2] = bg
        dmx[ch + 3] = 0
    return dmx


def spot_frame(rgb, brightness):
    """6 RGBW spots, raw dimmed values (no gamma, matching pink_fuchsia.py)."""
    dmx = _blank()
    r, g, b = (max(0, min(255, int(c * brightness))) for c in rgb)
    for spot in range(6):
        base = spot * 4
        dmx[base] = r
        dmx[base + 1] = g
        dmx[base + 2] = b
        dmx[base + 3] = 0
    return dmx


def blinder_frame(left_rgb, right_rgb, brightness=1.0):
    """Shared blinder frame: dimmers first, then 25 pixels each side."""
    dmx = _blank()

    dmx[0] = dmx[1] = dmx[2] = 255  # right dimmer
    r, g, b = (max(0, min(255, int(c * brightness))) for c in right_rgb)
    for i in range(25):
        idx = 3 + i * 3
        dmx[idx], dmx[idx + 1], dmx[idx + 2] = r, g, b

    dmx[100] = dmx[101] = 255  # left dimmer
    r, g, b = (max(0, min(255, int(c * brightness))) for c in left_rgb)
    for i in range(25):
        idx = 103 + i * 3
        dmx[idx], dmx[idx + 1], dmx[idx + 2] = r, g, b
    return dmx


def build_frame(strip_rgb, strip_brightness, spots_rgb, spots_brightness,
                left_rgb, right_rgb, blinders_on=True, blinder_brightness=1.0):
    """Return {universe: 512-byte payload} for the whole rig."""
    universes = {}
    strip = strip_frame(strip_rgb, strip_brightness)
    for universe in artnet.STRIP_UNIVERSES:
        universes[universe] = bytes(strip)
    universes[artnet.SPOTS_UNIVERSE] = bytes(spot_frame(spots_rgb, spots_brightness))
    if blinders_on:
        universes[artnet.RIGHT_BLINDER_UNIVERSE] = bytes(
            blinder_frame(left_rgb, right_rgb, blinder_brightness)
        )
    else:
        universes[artnet.RIGHT_BLINDER_UNIVERSE] = bytes(_blank())
    # The shared frame carries both blinders; the second blinder universe is
    # still sent blank as a keepalive so the node does not drop out.
    universes.setdefault(artnet.LEFT_BLINDER_UNIVERSE, bytes(_blank()))
    return universes


def all_black():
    black = bytes(_blank())
    return {u: black for u in artnet.ALL_UNIVERSES}
