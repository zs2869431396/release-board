"""Render a rounded indigo release-branch icon as four PNGs inside an ICO."""
import math
import struct
import zlib
from pathlib import Path


def chunk(kind, data):
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def png(size):
    image = bytearray()
    samples = 4
    for y in range(size):
        image.append(0)
        for x in range(size):
            inside = white = 0
            for yy in range(samples):
                v = (y + (yy + .5) / samples) * 64 / size
                for xx in range(samples):
                    u = (x + (xx + .5) / samples) * 64 / size
                    if math.hypot(max(0, abs(u-32)-17), max(0, abs(v-32)-17)) > 14.5:
                        continue
                    inside += 1
                    ring = min(math.hypot(u-a, v-b) for a, b in ((20,16), (20,48), (45,18)))
                    if ring <= 7:
                        white += ring >= 2.6
                    elif (abs(u-20) <= 2.5 and 16 < v < 48 or
                          20 <= u <= 31 and abs(v-36) <= 2.5 or
                          u >= 31 and v >= 22 and abs(math.hypot(u-31, v-22)-14) <= 2.5):
                        white += 1
            t = (x * .4 + y * .6) / size
            mix = white / max(1, inside)
            image.extend(round(base * (1-mix) + 255*mix) for base in (42+58*t, 145-83*t, 253-18*t))
            image.append(round(255 * inside / samples**2))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">2I5B", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(image, 9)) + chunk(b"IEND", b""))


def build():
    sizes = (16, 32, 48, 256)
    header = bytearray(struct.pack("<HHH", 0, 1, len(sizes)))
    data = bytearray()
    for size in sizes:
        pixels = png(size)
        offset = 6 + 16 * len(sizes) + len(data)
        header.extend(struct.pack("<4BHHII", size % 256, size % 256, 0, 0, 1, 32, len(pixels), offset))
        data.extend(pixels)
    path = Path(__file__).resolve().parent / "assets" / "app.ico"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(header + data)


if __name__ == "__main__":
    build()
