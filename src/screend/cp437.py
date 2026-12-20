"""Code page 437 as shown on screen: every code is a glyph, including 00-1F and 7F."""

from __future__ import annotations

_LOW = (" ☺☻♥♦♣♠•◘○◙♂♀♪♫☼►◄↕‼¶§▬↨↑↓→←∟↔▲▼")  # 00-1F (00 shows as a space, like 20)

TO_UNICODE: tuple[str, ...] = tuple(
    _LOW[i] if i < 0x20 else "⌂" if i == 0x7F else " " if i == 0xFF else bytes([i]).decode("cp437")
    for i in range(256)
)
FROM_UNICODE: dict[str, int] = {ch: i for i, ch in enumerate(TO_UNICODE)}  # later wins: " " -> 20

assert len(_LOW) == 32 and len(set(TO_UNICODE)) == 255  # 00 and 20 are both a space


def to_text(codes) -> str:
    return "".join(TO_UNICODE[c] for c in codes)


def from_text(text: str) -> bytes:
    return bytes(FROM_UNICODE[ch] for ch in text)
