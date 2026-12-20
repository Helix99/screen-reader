"""The screen that dos/CALIB.COM draws, cell by cell. CALIB.ASM and this module must agree.

tests/test_calib.py runs CALIB.COM under MS-DOS in QEMU and compares its text memory with cells(). The recogniser
uses the same layout to label every glyph and colour it captures. A layout change means a new LAYOUT_VERSION, in
both files and in the title line.

Layout, version 1 (80x25, rows and columns from 0; attribute 07 light grey on black unless given):

    row 0      ■ at the four corners (DB, attribute 0F) as alignment marks; title "SCREEND CALIBRATION 1" at col 2
    row 1      hex digit of the low nibble above each grid column
    rows 2-17  all 256 characters: code hi*16+lo at row 2+hi, col 8+3*lo, with blanks between them so the
               scaler's blur from a neighbour never reaches a glyph. Hex digit of hi at col 4
    rows 2-17  colour i (0-15) per row: ████ (DB) in colour i at cols 58-61, "Aa8" in colour i at cols 63-65
    rows 2-9   background i (0-7): four spaces at cols 68-71, "Aa8" white on background i at cols 73-75
    row 19     sample text, black on light grey (0x70: inverse video, as menus highlight)
    row 20     sample text, bright white (0x0F)
    row 21     sample text, bright white on blue (0x1F, as BIOS setup screens use)
    row 23     "PRESS ANY KEY TO EXIT"
"""

from __future__ import annotations

LAYOUT_VERSION = 1
COLS, ROWS = 80, 25

A_NORM, A_BRIGHT = 0x07, 0x0F
TITLE = b"SCREEND CALIBRATION 1"
HDR_ROW, GRID_ROW, GRID_COL, GRID_STEP, LABEL_COL = 1, 2, 8, 3, 4
FG_SWATCH_COL, FG_TEXT_COL, BG_SWATCH_COL, BG_TEXT_COL = 58, 63, 68, 73
SAMPLE3 = b"Aa8"
SAMPLE = b"0123456789 ABCDEFGHIJKLMNOPQRSTUVWXYZ abcdefghijklmnopqrstuvwxyz"
SAMPLE_COL = 2
SAMPLE_ROWS = {19: 0x70, 20: 0x0F, 21: 0x1F}
EXIT_TEXT = b"PRESS ANY KEY TO EXIT"
EXIT_ROW = 23
CORNERS = ((0, 0), (0, COLS - 1), (ROWS - 1, 0), (ROWS - 1, COLS - 1))
HEX = b"0123456789ABCDEF"


def grid_cell(code: int) -> tuple[int, int]:
    """(row, col) of character `code` in the 16x16 grid."""
    return GRID_ROW + (code >> 4), GRID_COL + GRID_STEP * (code & 0x0F)


def cells() -> list[list[tuple[int, int]]]:
    """The whole screen as rows of (character code, attribute)."""
    s = [[(0x20, A_NORM) for _ in range(COLS)] for _ in range(ROWS)]

    def put(row: int, col: int, text: bytes, attr: int) -> None:
        for i, ch in enumerate(text):
            s[row][col + i] = (ch, attr)

    for r, c in CORNERS:
        s[r][c] = (0xDB, A_BRIGHT)
    put(0, 2, TITLE, A_NORM)
    for lo in range(16):
        put(HDR_ROW, GRID_COL + GRID_STEP * lo, HEX[lo:lo + 1], A_NORM)
    for code in range(256):
        r, c = grid_cell(code)
        s[r][c] = (code, A_NORM)
        if code & 0x0F == 0:
            put(r, LABEL_COL, HEX[code >> 4:(code >> 4) + 1], A_NORM)
    for i in range(16):
        r = GRID_ROW + i
        put(r, FG_SWATCH_COL, b"\xdb" * 4, i)
        put(r, FG_TEXT_COL, SAMPLE3, i)
        if i < 8:
            put(r, BG_SWATCH_COL, b" " * 4, (i << 4) | A_NORM)
            put(r, BG_TEXT_COL, SAMPLE3, (i << 4) | A_BRIGHT)
    for r, attr in SAMPLE_ROWS.items():
        put(r, SAMPLE_COL, SAMPLE, attr)
    put(EXIT_ROW, 2, EXIT_TEXT, A_NORM)
    return s


def text_memory() -> bytes:
    """cells() as the 4000 bytes of VGA text memory at B800:0000 (character, attribute, ...)."""
    return bytes(b for row in cells() for cell in row for b in cell)
