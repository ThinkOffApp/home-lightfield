"""Scenes for the phone control service.

A scene is anything with frame(t) -> parameters dict. Animated scenes take
t in seconds so the sender thread can just keep calling frame().
"""

import math

from . import artnet, fixtures

PINK = (255, 105, 180)
FUCHSIA = (255, 0, 255)
WARM = (255, 170, 90)
AMBER = (255, 140, 40)
OFF = (0, 0, 0)


def _params(strip=(255, 255, 255), strip_level=0.0, spots=OFF,
            spots_level=0.0, left=OFF, right=OFF, blinders_on=False,
            blinder_level=1.0):
    return {
        "strip_rgb": strip,
        "strip_brightness": strip_level,
        "spots_rgb": spots,
        "spots_brightness": spots_level,
        "left_rgb": left,
        "right_rgb": right,
        "blinders_on": blinders_on,
        "blinder_brightness": blinder_level,
    }


class Blackout:
    name = "blackout"
    label = "Blackout"
    animated = False

    def frame(self, t):
        return _params(strip_level=0.0, spots_level=0.0, blinders_on=False)


class PinkFuchsia:
    """Same pulse as artnet/pink_fuchsia.py: pink <-> fuchsia, 20% dim."""

    name = "pink"
    label = "Pink pulse"
    animated = True

    def __init__(self, level=0.20):
        self.level = level

    def frame(self, t):
        phase = (math.sin(t * 0.5) + 1) / 2
        rgb = (
            255,
            int(105 * (1 - phase)),
            int(180 + 75 * phase),
        )
        return _params(strip=rgb, strip_level=self.level, spots=rgb,
                       spots_level=self.level, blinders_on=False)


class SteadyPinkBlinders:
    """artnet/steady_pink_blinders.py: steady pink on both blinders."""

    name = "blinders_pink"
    label = "Blinders pink"
    animated = False

    def frame(self, t):
        return _params(strip_level=0.0, spots_level=0.0, left=PINK, right=PINK,
                       blinders_on=True)


class Warm:
    name = "warm"
    label = "Warm"
    animated = False

    def __init__(self, level=0.6):
        self.level = level

    def frame(self, t):
        return _params(strip=WARM, strip_level=self.level, spots=AMBER,
                       spots_level=self.level * 0.5, blinders_on=False)


class Custom:
    """Live values, mutated through the API (colour pickers on the phone)."""

    name = "custom"
    label = "Custom"
    animated = False

    def __init__(self):
        self.state = _params(strip=WARM, strip_level=0.3, spots=AMBER,
                             spots_level=0.2, left=PINK, right=PINK,
                             blinders_on=False)

    def update(self, **changes):
        for key, value in changes.items():
            if key not in self.state:
                raise KeyError(key)
            self.state[key] = value
        return self.state

    def frame(self, t):
        return self.state


def _clamp_colour(rgb):
    return tuple(max(0, min(255, int(c))) for c in rgb)


def _clamp_level(value):
    return max(0.0, min(1.0, float(value)))


class SceneRegistry:
    def __init__(self):
        self.custom = Custom()
        self.scenes = {
            "blackout": Blackout(),
            "pink": PinkFuchsia(),
            "blinders_pink": SteadyPinkBlinders(),
            "warm": Warm(),
            "custom": self.custom,
        }
        # The "eyes" scene is owned by the eye-tracking engine, which drives
        # universe 0x1E itself. The service still needs a real scene object
        # under that name so the frame loop and state() keep working while
        # the engine runs; it renders the pink blinders params, whose 0x1E
        # universe is dropped from the stream while the engine is up.
        self.scenes["eyes"] = SteadyPinkBlinders()
        self.order = ["blackout", "pink", "blinders_pink", "warm", "custom"]

    def get(self, name):
        try:
            return self.scenes[name]
        except KeyError:
            raise ValueError(f"unknown scene: {name}")

    def list(self):
        return [
            {"name": s.name, "label": s.label, "animated": s.animated}
            for s in (self.scenes[n] for n in self.order)
        ]

    def set_custom(self, payload):
        changes = {}
        colour_keys = {"strip_rgb": None, "spots_rgb": None,
                       "left_rgb": None, "right_rgb": None}
        level_keys = {"strip_brightness", "spots_brightness",
                      "blinder_brightness"}
        for key, value in payload.items():
            if key in colour_keys:
                changes[key] = _clamp_colour(value)
            elif key in level_keys:
                changes[key] = _clamp_level(value)
            elif key == "blinders_on":
                changes[key] = bool(value)
            else:
                raise ValueError(f"unknown field: {key}")
        return self.custom.update(**changes)


def universes_for(params):
    return fixtures.build_frame(
        strip_rgb=params["strip_rgb"],
        strip_brightness=params["strip_brightness"],
        spots_rgb=params["spots_rgb"],
        spots_brightness=params["spots_brightness"],
        left_rgb=params["left_rgb"],
        right_rgb=params["right_rgb"],
        blinders_on=params["blinders_on"],
        blinder_brightness=params["blinder_brightness"],
    )


EYES_UNIVERSE = artnet.RIGHT_BLINDER_UNIVERSE
