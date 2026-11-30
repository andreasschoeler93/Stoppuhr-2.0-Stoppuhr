"""OLED status display for the Waveshare PoE HAT (B) on the Bad-Pi."""
from __future__ import annotations

import os
import time
from typing import Any


WIDTH = 128
HEIGHT = 32
I2C_ADDRESS = 0x3C
POLL_INTERVAL_S = 5
RETRY_INTERVAL_S = 30

FONT_5X7: dict[str, tuple[str, ...]] = {
    " ": ("00000",) * 7,
    "-": ("00000", "00000", "00000", "11111", "00000", "00000", "00000"),
    ":": ("00000", "00100", "00100", "00000", "00100", "00100", "00000"),
    "A": ("01110", "10001", "10001", "11111", "10001", "10001", "10001"),
    "B": ("11110", "10001", "10001", "11110", "10001", "10001", "11110"),
    "D": ("11110", "10001", "10001", "10001", "10001", "10001", "11110"),
    "E": ("11111", "10000", "10000", "11110", "10000", "10000", "11111"),
    "F": ("11111", "10000", "10000", "11110", "10000", "10000", "10000"),
    "I": ("11111", "00100", "00100", "00100", "00100", "00100", "11111"),
    "K": ("10001", "10010", "10100", "11000", "10100", "10010", "10001"),
    "N": ("10001", "11001", "10101", "10011", "10001", "10001", "10001"),
    "O": ("01110", "10001", "10001", "10001", "10001", "10001", "01110"),
    "P": ("11110", "10001", "10001", "11110", "10000", "10000", "10000"),
    "R": ("11110", "10001", "10001", "11110", "10100", "10010", "10001"),
}


def _status_line(label: str, node: Any) -> str:
    if not isinstance(node, dict) or not node.get("reachable"):
        return f"{label} PI:OFF APP:--"
    app = "ON" if node.get("stoppuhr_active") is True else "OFF"
    return f"{label} PI:ON APP:{app}"


def status_lines(cluster: dict[str, Any]) -> tuple[str, str]:
    """Return Bad-Pi and Koffer-Pi reachability and app states in display order."""
    own = cluster.get("self")
    peer = cluster.get("peer")
    own = own if isinstance(own, dict) else {}
    peer = peer if isinstance(peer, dict) else {}
    if own.get("kind") == "koffer":
        bad, koffer = peer, own
    else:
        bad, koffer = own, peer
    return _status_line("BAD", bad), _status_line("KOFFER", koffer)


def framebuffer(lines: tuple[str, str]) -> bytes:
    if len(lines) != 2:
        raise ValueError("The OLED status display requires exactly two lines.")

    pixels = bytearray(WIDTH * HEIGHT // 8)
    for line_index, text in enumerate(lines):
        text = text.upper()
        line_width = len(text) * 6 - (1 if text else 0)
        if line_width > WIDTH:
            raise ValueError("OLED status line is wider than the display.")
        x_start = (WIDTH - line_width) // 2
        y_start = 4 + line_index * 16
        for char in text:
            glyph = FONT_5X7.get(char)
            if glyph is None:
                raise ValueError(f"Unsupported OLED character: {char}")
            for row, row_bits in enumerate(glyph):
                for column, bit in enumerate(row_bits):
                    if bit == "1":
                        y = y_start + row
                        x = x_start + column
                        pixels[(y // 8) * WIDTH + x] |= 1 << (y % 8)
            x_start += 6
    return bytes(pixels)


class SSD1306:
    def __init__(self, device: str = "/dev/i2c-1", address: int = I2C_ADDRESS):
        import fcntl

        self._fd = os.open(device, os.O_RDWR)
        try:
            fcntl.ioctl(self._fd, 0x0703, address)
            self._write(bytes((
                0x00, 0xAE, 0xD5, 0x80, 0xA8, 0x1F, 0xD3, 0x00, 0x40,
                0x8D, 0x14, 0x20, 0x02, 0xA1, 0xC8, 0xDA, 0x02, 0x81,
                0x8F, 0xD9, 0xF1, 0xDB, 0x40, 0xA4, 0xA6, 0xAF,
            )))
        except OSError:
            os.close(self._fd)
            self._fd = -1
            raise
        self._last_frame: bytes | None = None

    def _write(self, payload: bytes) -> None:
        written = os.write(self._fd, payload)
        if written != len(payload):
            raise OSError(f"Short I2C write to OLED: {written}/{len(payload)} bytes")

    def display(self, lines: tuple[str, str]) -> None:
        frame = framebuffer(lines)
        if frame == self._last_frame:
            return
        for page in range(HEIGHT // 8):
            self._write(bytes((0x00, 0xB0 | page, 0x00, 0x10)))
            start = page * WIDTH
            self._write(b"\x40" + frame[start:start + WIDTH])
        self._last_frame = frame

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1

    def __enter__(self) -> SSD1306:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()


def run() -> None:
    import node_info

    while True:
        try:
            with SSD1306() as display:
                while True:
                    display.display(status_lines(node_info.cluster_status()))
                    time.sleep(POLL_INTERVAL_S)
        except OSError as exc:
            print(f"PoE-OLED-Statusanzeige: {exc}", flush=True)
            time.sleep(RETRY_INTERVAL_S)
