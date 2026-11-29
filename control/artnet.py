"""Minimal Art-Net DMX512 sender.

Shared by the phone control service. Deliberately dependency-free so it can
run on the Mac mini, the Dell laptop or a spare Pi without a venv.

Layout and universe conventions follow artnet/pink_fuchsia.py and
artnet/eyes/engine.py so the control service produces the same wire format
the fixtures already accept.
"""

import socket
import struct

ARTNET_HEADER = b"Art-Net\x00"
OPCODE_OUTPUT = 0x5000
PROTOCOL_VERSION = 14
DMX_PORT = 6454

# Nodes seen by the existing scripts: 12 Pixel Octo / ODE nodes + 2 blinders.
DEFAULT_TARGETS = [f"2.0.0.{i}" for i in range(11, 23)] + ["2.0.0.201", "2.0.0.202"]

# Art-Net universe = (subnet << 4) | universe, 0..31 in this rig.
ALL_UNIVERSES = [(subnet << 4) | uni for subnet in (0, 1) for uni in range(16)]

# Reserved universes (see artnet/pink_fuchsia.py):
SPOTS_UNIVERSE = (0 << 4) | 13          # 0x0D, 6 RGBW spots at ch 1-24
RIGHT_BLINDER_UNIVERSE = (1 << 4) | 14  # 0x1E, shared blinder frame
LEFT_BLINDER_UNIVERSE = (1 << 4) | 15   # 0x1F, unused by the shared frame
STRIP_UNIVERSES = [
    u for u in ALL_UNIVERSES
    if u not in (SPOTS_UNIVERSE, RIGHT_BLINDER_UNIVERSE, LEFT_BLINDER_UNIVERSE)
]


def build_packet(universe, dmx, sequence=0, physical=0):
    """Build an ArtDMX packet (OpOutput). dmx must be <= 512 bytes."""
    if len(dmx) > 512:
        raise ValueError("DMX payload must be at most 512 bytes")
    dmx = bytes(dmx).ljust(512, b"\x00")
    return (
        ARTNET_HEADER
        + struct.pack("<H", OPCODE_OUTPUT)
        + struct.pack(">H", PROTOCOL_VERSION)
        + struct.pack("BB", sequence & 0xFF, physical & 0xFF)
        + struct.pack("<H", universe & 0x7FFF)
        + struct.pack(">H", len(dmx))
        + dmx
    )


def parse_packet(data):
    """Inverse of build_packet; used by tests and the health probe."""
    if len(data) < 18 or not data.startswith(ARTNET_HEADER):
        raise ValueError("not an ArtDMX packet")
    (opcode,) = struct.unpack("<H", data[8:10])
    (version,) = struct.unpack(">H", data[10:12])
    sequence, physical = data[12], data[13]
    (universe,) = struct.unpack("<H", data[14:16])
    (length,) = struct.unpack(">H", data[16:18])
    return {
        "opcode": opcode,
        "version": version,
        "sequence": sequence,
        "physical": physical,
        "universe": universe,
        "length": length,
        "dmx": data[18:18 + length],
    }


class ArtNetSender:
    """UDP sender for Art-Net output.

    Parameters
    ----------
    bind_ip:
        Local address to send from. The existing scripts bind 2.0.0.5 (the
        Art-Net NIC); 0.0.0.0 works anywhere.
    targets:
        Unicast destinations. Broadcast (2.255.255.255) also works and is
        what artnet/steady_pink_blinders.py uses.
    relay:
        Optional (host, port) pair. The eyes engine ships its frames to a
        relay on the Dell laptop (192.168.50.217:6455) instead of unicasting;
        when set, every packet goes there as well.
    """

    def __init__(self, bind_ip="0.0.0.0", targets=None, relay=None):
        self.targets = list(targets or DEFAULT_TARGETS)
        self.relay = relay
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind((bind_ip, 0))
        self.bind_ip = bind_ip
        self.sequence = 0
        self.sent_packets = 0
        self.last_error = None

    def _next_sequence(self):
        self.sequence = (self.sequence + 1) & 0xFF
        return self.sequence

    def send(self, universe, dmx):
        packet = build_packet(universe, dmx, self._next_sequence())
        destinations = [(t, DMX_PORT) for t in self.targets]
        if self.relay:
            destinations.append(tuple(self.relay))
        for dest in destinations:
            try:
                self.sock.sendto(packet, dest)
            except OSError as exc:  # unreachable unicast target, keep going
                self.last_error = str(exc)
        self.sent_packets += len(destinations)
        return packet

    def send_frame(self, universes):
        """universes: mapping {universe: 512-byte payload}."""
        for universe, dmx in universes.items():
            self.send(universe, dmx)

    def close(self):
        self.sock.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
