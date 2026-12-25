#!/usr/bin/env python3
"""Synthetic smoke test for p102_readonly_probe.py (NO real hardware).

Builds fake sysfs config/resource0 files, checks PCIe-cap decoding/upstream
discovery, and verifies every mock file is byte-identical afterwards: the probe
is genuinely read-only. This is a software test, not proof of hardware support.
"""
from __future__ import annotations

import hashlib
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
PROBE = REPO / "scripts" / "p102_readonly_probe.py"


def w32(buf: bytearray, off: int, val: int) -> None:
    struct.pack_into("<I", buf, off, val)


def build_gpu(root: Path, bdf: str) -> Path:
    dev = root / "bus" / "pci" / "devices" / bdf.replace(":", "_")
    dev.mkdir(parents=True, exist_ok=True)
    (dev / "vendor").write_text("0x10de\n")
    (dev / "device").write_text("0x1b07\n")
    (dev / "class").write_text("0x030200\n")
    cfg = bytearray(4096)
    struct.pack_into("<HH", cfg, 0, 0x10DE, 0x1B07)
    cfg[0x34] = 0x78
    w32(cfg, 0x78, 0x00020010)
    w32(cfg, 0x78 + 0x0C, 0x00463C41)       # Gen1 x4 capable
    w32(cfg, 0x78 + 0x10, 0x10410140)
    w32(cfg, 0x78 + 0x2C, 0x00000002)
    w32(cfg, 0x78 + 0x30, 0x00000000)
    (dev / "config").write_bytes(cfg)
    bar = bytearray(0x100000)
    w32(bar, 0x88078, 0x00010010)
    w32(bar, 0x88084, 0x00463C41)
    w32(bar, 0x88088, 0x10410140)
    w32(bar, 0x880A4, 0x00000002)
    w32(bar, 0x880A8, 0x00000000)
    w32(bar, 0x8841C, 0xC0B46500)
    w32(bar, 0x8860C, 0x00000800)
    w32(bar, 0x8872C, 0x00000000)
    w32(bar, 0x8C040, 0x20585800)
    w32(bar, 0x2157C, 1)
    w32(bar, 0x21580, 1)
    w32(bar, 0x21394, 0)
    (dev / "resource0").write_bytes(bar)
    return dev


def digest_tree(root: Path):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file()}


def main() -> int:
    # Prefer workspace-local scratch (works in restricted Windows sandboxes too).
    scratch = Path(os.environ.get("P102_TEST_TMP", str(HERE)))
    with tempfile.TemporaryDirectory(prefix=".p102-probe-test-", dir=str(scratch)) as td:
        root = Path(td)
        build_gpu(root, "0000:51:00.0")
        bridge = root / "bus" / "pci" / "devices" / "0000_00_01.0"
        bridge.mkdir(parents=True, exist_ok=True)
        (bridge / "vendor").write_text("0x8086\n")
        (bridge / "device").write_text("0x1234\n")
        (bridge / "class").write_text("0x060400\n")
        bcfg = bytearray(4096)
        struct.pack_into("<HH", bcfg, 0, 0x8086, 0x1234)
        bcfg[0x34] = 0x40
        struct.pack_into("<I", bcfg, 0x18, (0x51 << 16) | (0x51 << 8))
        struct.pack_into("<I", bcfg, 0x40, 0x00020010)
        struct.pack_into("<I", bcfg, 0x40 + 0x0C, 0x0261AD03)  # Gen3 x16
        struct.pack_into("<I", bcfg, 0x40 + 0x10, 0x50410140)  # Gen1 x4 status
        struct.pack_into("<I", bcfg, 0x40 + 0x2C, 0x0000000E)
        struct.pack_into("<I", bcfg, 0x40 + 0x30, 0x00000001)
        (bridge / "config").write_bytes(bcfg)
        before = digest_tree(root)
        r = subprocess.run([sys.executable, str(PROBE), "--sysfs-root", str(root),
                            "--bdf", "51:00.0"], capture_output=True, text=True, timeout=30)
        after = digest_tree(root)
        print(r.stdout)
        if r.stderr:
            print("STDERR:", r.stderr)
        assert r.returncode == 0, r.returncode
        assert "upstream bridge: 0000:00:01.0" in r.stdout
        assert "max_speed=8.0 GT/s (Gen3) max_width=x16" in r.stdout
        assert "Upstream port can advertise >= Gen2." in r.stdout
        assert "BAR0 mirror fingerprint: MATCH" in r.stdout
        assert before == after, "probe modified a mock file!"
        print("\nRead-only synthetic test PASSED: decoded endpoint/root; %d files unchanged." % len(before))
    return 0


if __name__ == "__main__":
    sys.exit(main())
