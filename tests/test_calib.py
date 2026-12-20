"""dos/CALIB.COM: the committed binary, the layout, and a real run under MS-DOS 6.22 in QEMU.

The QEMU test boots a COPY of a DOS boot floppy (never the original) with its AUTOEXEC.BAT replaced. While
CALIB shows its pattern, the test reads VGA text memory through the QEMU monitor and compares it with
screend.calib_layout byte for byte, then checks that the previous screen and the cursor come back.

The floppy is the image named by $SCREEND_DOS_FLOPPY. Without one, or without nasm or qemu-system-i386, those tests are skipped.
"""

import os
import shutil
import socket
import subprocess
import time
from pathlib import Path

import pytest

from screend import calib_layout as L

ROOT = Path(__file__).resolve().parent.parent
ASM, COM = ROOT / "dos" / "CALIB.ASM", ROOT / "dos" / "CALIB.COM"
FLOPPIES = [os.environ.get("SCREEND_DOS_FLOPPY", "")]
QEXIT = bytes([0xB0, 0x00, 0xE6, 0xF4, 0xC3])  # mov al,0 / out 0F4h,al / ret: QEMU isa-debug-exit
WAIT_ASM = """bits 16
org 0x100
        push word 0x40
        pop es
        mov bx, [es:0x6C]
.l:     sti
        hlt
        mov ax, [es:0x6C]
        sub ax, bx
        cmp ax, 36          ; about 2 s
        jb .l
        ret
"""

need_nasm = pytest.mark.skipif(not shutil.which("nasm"), reason="nasm not installed")


def nasm(src: Path, out: Path) -> None:
    subprocess.run(["nasm", "-f", "bin", "-w+all", "-o", str(out), str(src)], check=True, capture_output=True)


@need_nasm
def test_committed_com_matches_source(tmp_path):
    nasm(ASM, tmp_path / "CALIB.COM")
    assert (tmp_path / "CALIB.COM").read_bytes() == COM.read_bytes(), "rebuild dos/CALIB.COM from CALIB.ASM"


def test_layout_shape_and_contents():
    cells = L.cells()
    assert len(cells) == L.ROWS and all(len(r) == L.COLS for r in cells)
    seen = {}
    for code in range(256):
        r, c = L.grid_cell(code)
        assert cells[r][c] == (code, L.A_NORM)
        assert (r, c) not in seen
        seen[(r, c)] = code
        # blank cells either side of every glyph, so neighbours' blur never reaches it
        assert cells[r][c - 1] == (0x20, L.A_NORM) and cells[r][c + 1] == (0x20, L.A_NORM)
    for r, c in L.CORNERS:
        assert cells[r][c] == (0xDB, L.A_BRIGHT)
    assert bytes(ch for ch, _ in cells[0][2:2 + len(L.TITLE)]) == L.TITLE
    assert str(L.LAYOUT_VERSION).encode() in L.TITLE
    assert len(L.text_memory()) == 4000
    assert all(attr < 0x80 for row in cells for _, attr in row)  # no blink bit anywhere


def test_asm_constants_match_layout():
    src = ASM.read_text()
    for name in ("GRID_ROW", "GRID_COL", "LABEL_COL", "HDR_ROW", "FG_SWATCH_COL", "FG_TEXT_COL", "BG_SWATCH_COL",
                 "BG_TEXT_COL", "SAMPLE_COL", "EXIT_ROW"):
        line = next(x for x in src.splitlines() if x.startswith(name + " ") or x.startswith(name + "\t"))
        assert int(line.split("equ")[1].split(";")[0]) == getattr(L, name), name
    for text in (L.TITLE, L.SAMPLE, L.SAMPLE3, L.EXIT_TEXT):
        assert f'"{text.decode()}", 0' in src


# ---- QEMU ---------------------------------------------------------------------------------------------------------

def floppy_source():
    return next((p for p in FLOPPIES if p and os.path.isfile(p)), None)


class Monitor:
    def __init__(self, path: Path):
        self.s = socket.socket(socket.AF_UNIX)
        for _ in range(100):
            try:
                self.s.connect(str(path))
                break
            except OSError:
                time.sleep(0.05)
        self.s.settimeout(5)
        self._read_prompt()

    def _read_prompt(self) -> str:
        buf = b""
        while not buf.endswith(b"(qemu) "):
            chunk = self.s.recv(4096)
            if not chunk:
                raise ConnectionError("monitor closed")
            buf += chunk
        return buf.decode(errors="replace")

    def cmd(self, line: str) -> str:
        self.s.sendall(line.encode() + b"\n")
        return self._read_prompt()

    def mem(self, addr: int, size: int, tmp: Path) -> bytes:
        f = tmp / "mem.bin"
        self.cmd(f'pmemsave {addr:#x} {size} "{f}"')  # quoted: unquoted, "4000 /tmp" parses as a division
        return f.read_bytes()


@pytest.fixture(scope="module")
def dos_run(tmp_path_factory):
    src = floppy_source()
    if not src or not shutil.which("qemu-system-i386") or not shutil.which("mcopy") or not shutil.which("nasm"):
        pytest.skip("needs a DOS boot floppy image, qemu-system-i386, mtools and nasm")
    tmp = tmp_path_factory.mktemp("calib")
    floppy = tmp / "floppy.img"
    shutil.copyfile(src, floppy)
    (tmp / "QEXIT.COM").write_bytes(QEXIT)
    (tmp / "WAIT.ASM").write_text(WAIT_ASM)
    nasm(tmp / "WAIT.ASM", tmp / "WAIT.COM")
    lines = [
        "@ECHO OFF", "CLS", "ECHO BEFORE-MARKER",
        "A:\\CALIB 4",
        "IF ERRORLEVEL 3 GOTO A3", "IF ERRORLEVEL 2 GOTO A2", "IF ERRORLEVEL 1 GOTO A1",
        "ECHO EXIT=0 >A:\\CALRES.TXT", "GOTO B", ":A1", "ECHO EXIT=1 >A:\\CALRES.TXT", "GOTO B",
        ":A2", "ECHO EXIT=2 >A:\\CALRES.TXT", "GOTO B", ":A3", "ECHO EXIT=3+ >A:\\CALRES.TXT", ":B",
        "A:\\WAIT",
        "A:\\CALIB /? >A:\\USAGE.TXT",
        "IF ERRORLEVEL 3 GOTO C3", "IF ERRORLEVEL 2 GOTO C2", "ECHO EXIT=0or1 >A:\\USAGERES.TXT", "GOTO D",
        ":C2", "ECHO EXIT=2 >A:\\USAGERES.TXT", "GOTO D", ":C3", "ECHO EXIT=3+ >A:\\USAGERES.TXT", ":D",
        "A:\\QEXIT",
    ]
    (tmp / "AUTOEXEC.BAT").write_bytes(("\r\n".join(lines) + "\r\n").encode())
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    for f, dst in ((COM, "::/CALIB.COM"), (tmp / "QEXIT.COM", "::/QEXIT.COM"), (tmp / "WAIT.COM", "::/WAIT.COM"),
                   (tmp / "AUTOEXEC.BAT", "::/AUTOEXEC.BAT")):
        subprocess.run(["mcopy", "-o", "-i", str(floppy), str(f), dst], env=env, check=True)
    sock = tmp / "mon.sock"
    accel = ["-accel", "kvm"] if os.access("/dev/kvm", os.R_OK | os.W_OK) else []
    qemu = subprocess.Popen(
        ["qemu-system-i386", *accel, "-m", "16", "-display", "none", "-serial", "none", "-no-reboot",
         "-monitor", f"unix:{sock},server,nowait", "-boot", "a",
         "-drive", f"file={floppy},if=floppy,format=raw", "-device", "isa-debug-exit,iobase=0xf4,iosize=1"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    result = {"tmp": tmp}
    try:
        mon = Monitor(sock)
        want = L.text_memory()
        deadline, during = time.monotonic() + 60, None
        while time.monotonic() < deadline:  # wait for the pattern to be fully drawn
            vram = mon.mem(0xB8000, 4000, tmp)
            if vram == want:
                during = vram
                break
            time.sleep(0.05)
        result["during"] = during if during is not None else vram
        result["cursor_during"] = int.from_bytes(mon.mem(0x460, 2, tmp), "little")
        mon.cmd(f'screendump "{tmp / "calib.ppm"}"')
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:  # CALIB times out after 4 s and restores the screen
            vram = mon.mem(0xB8000, 4000, tmp)
            if vram[:len(L.TITLE) * 2 + 4] != want[:len(L.TITLE) * 2 + 4]:
                time.sleep(0.3)  # let the restore finish
                result["after"] = mon.mem(0xB8000, 4000, tmp)
                result["cursor_after"] = int.from_bytes(mon.mem(0x460, 2, tmp), "little")
                break
            time.sleep(0.05)
        qemu.wait(timeout=60)
    finally:
        if qemu.poll() is None:
            qemu.kill()
            qemu.wait()
    for name in ("CALRES.TXT", "USAGE.TXT", "USAGERES.TXT"):
        r = subprocess.run(["mtype", "-i", str(floppy), "::/" + name], env=env, capture_output=True)
        result[name] = r.stdout.decode(errors="replace")
    return result


def describe_diff(got: bytes, want: bytes) -> str:
    out = []
    for i in range(0, 4000, 2):
        if got[i:i + 2] != want[i:i + 2]:
            out.append(f"row {i // 160} col {i % 160 // 2}: got {got[i]:02X}/{got[i + 1]:02X} "
                       f"want {want[i]:02X}/{want[i + 1]:02X}")
    return f"{len(out)} cells differ: " + "; ".join(out[:10])


@pytest.mark.qemu
def test_dos_pattern_is_exactly_the_layout(dos_run):
    got, want = dos_run["during"], L.text_memory()
    assert got == want, describe_diff(got, want)


@pytest.mark.qemu
def test_dos_cursor_hidden_then_restored(dos_run):
    assert dos_run["cursor_during"] == 0x2000
    assert "cursor_after" in dos_run, "the pattern never went away"
    assert dos_run["cursor_after"] != 0x2000


@pytest.mark.qemu
def test_dos_screen_restored_and_exit_code_1_on_timeout(dos_run):
    after = dos_run["after"]
    row0 = bytes(after[0:160:2]).decode("ascii", "replace")
    assert row0.startswith("BEFORE-MARKER"), row0
    assert L.TITLE not in bytes(after[0::2])
    assert dos_run["CALRES.TXT"].strip() == "EXIT=1"


@pytest.mark.qemu
def test_dos_usage_exit_2(dos_run):
    assert "CALIB [seconds]" in dos_run["USAGE.TXT"]
    assert dos_run["USAGERES.TXT"].strip() == "EXIT=2"
