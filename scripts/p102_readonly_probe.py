#!/usr/bin/env python3
"""p102_readonly_probe.py -- read-only diagnostic for NVIDIA P102-100 (10de:1b07).

This script NEVER writes PCI config space or BAR0.  It opens sysfs files
O_RDONLY and maps resource0 PROT_READ only.  It is a diagnostic aid for an
experimental Gen2 investigation, not an unlock tool and not proof that a
particular card's writable register layout is safe.

Tested against a synthetic sysfs tree; not yet validated on a real P102-100.
Linux target.  Python >= 3.8, stdlib only.  Run: sudo python3 p102_readonly_probe.py
"""
from __future__ import annotations

import argparse
import glob
import mmap
import os
import re
import struct
import sys

VID, DID = 0x10DE, 0x1B07
PAGE_BAR = 0x88000
OFF_EXP_HEAD = 0x88078

# name, BAR0 offset, note
REGISTERS = [
    ("EXP_HEAD mirror",      0x88078, "PCIe capability header as exposed in BAR0"),
    ("PRIV_MISC_1/CONFIG",   0x8841C, "capability-generator inputs"),
    ("VSEC_DEVICE",          0x8860C, "bit0 may be self-clearing; not used by all recipes"),
    ("VSEC_HIERARCHY",       0x88610, "bit12 gates reprogramming; many recipes OR bit0"),
    ("XVE_OVR/LTSSM-named", 0x8872C, "experimentally write-6 trigger on P104/P106"),
    ("LINK_CONFIG/PPCI_2",   0x8C040, "speed[19:18], bit0 COMMIT, width[31:29]"),
    ("PL_LINK_RATE/UNK1C0",  0x8C1C0, "PPCI_2 speed/status; used by live recipes"),
    ("CYA_0 / DIS_G2 area",  0x8C2C0, "P2UNLOCK/community live recipes clear bit2"),
    ("PPCI_2 UNK300",        0x8C300, "P2UNLOCK/community live recipes clear bit4"),
    ("PPCI_2.WIDTH",         0x8C080, "width state reflection (not a control)"),
    ("XP3G_OVR0",            0x8E110, "override slot 0"),
    ("XP3G_OVR3",            0x8E11C, "override slot 3"),
    ("XP3G_VAL0",            0x8E120, "override value 0"),
    ("XP3G_VAL3",            0x8E12C, "override value 3"),
    ("PUNITS.PCI",           0x2241C, "bit0 PCIE_VERSION, bit7 PCIE_SPEED (live selector)"),
    ("GEN23_DIS (fuse echo)", 0x2157C, "read-only on research P104"),
    ("GEN3_DIS (fuse echo)", 0x21580, "read-only on research P104"),
    ("LANE_DIS (fuse echo)", 0x21394, "read-only on research P104"),
]

SPEED = {0: "?", 1: "2.5 GT/s (Gen1)", 2: "5.0 GT/s (Gen2)", 3: "8.0 GT/s (Gen3)", 4: "16.0 GT/s (Gen4)"}


def h(v):
    return "0x%08X" % (v & 0xFFFFFFFF)


def is_poison(v):
    return (v & 0xFFF00000) == 0xBAD00000 or v == 0xDEADBEEF or v == 0xDEADDEAD


def pci_class_text(v):
    return "0x%06X" % (v & 0xFFFFFF)


class Config:
    def __init__(self, path):
        self.fd = os.open(path, os.O_RDONLY)
        self.path = path

    def close(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def read(self, off, n):
        if hasattr(os, "pread"):
            data = os.pread(self.fd, n, off)
        else:
            os.lseek(self.fd, off, os.SEEK_SET)
            data = os.read(self.fd, n)
        if len(data) != n:
            raise IOError("short config read at 0x%X (%d/%d bytes)" % (off, len(data), n))
        return data

    def r32(self, off):
        return struct.unpack("<I", self.read(off, 4))[0]

    def r16(self, off):
        return struct.unpack("<H", self.read(off, 2))[0]

    def r8(self, off):
        return self.read(off, 1)[0]


def pcie_cap(cfg):
    """Return capability-base offset, or None.  Read-only capability-chain walk."""
    ptr = cfg.r8(0x34) & 0xFC
    seen = set()
    while ptr and ptr not in seen and 0x40 <= ptr <= 0xFC:
        seen.add(ptr)
        head = cfg.r32(ptr)
        if (head & 0xFF) == 0x10:
            return ptr
        ptr = (head >> 8) & 0xFC
    return None


class ReadOnlyBar:
    def __init__(self, path, length=0x90000):
        self.fd = os.open(path, os.O_RDONLY)
        self.size = os.fstat(self.fd).st_size
        if self.size < length:
            os.close(self.fd)
            raise IOError("resource0 smaller than 0x%X (st_size=0x%X)" % (length, self.size))
        if os.name == "nt":  # only for a synthetic-tree smoke test
            self.mm = mmap.mmap(self.fd, length, access=mmap.ACCESS_READ)
        else:
            self.mm = mmap.mmap(self.fd, length, flags=mmap.MAP_SHARED,
                                prot=mmap.PROT_READ, offset=0)
        self.length = length

    def r32(self, off):
        if off < 0 or off + 4 > self.length:
            raise ValueError("BAR0 offset out of mapped range")
        return struct.unpack_from("<I", self.mm, off)[0]

    def close(self):
        try:
            self.mm.close()
        finally:
            os.close(self.fd)


def read_text(path):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except OSError:
        return None


def devices(root):
    out = []
    pattern = os.path.join(root, "bus", "pci", "devices", "*")
    for d in sorted(glob.glob(pattern)):
        name = os.path.basename(d)
        vid = read_text(os.path.join(d, "vendor"))
        did = read_text(os.path.join(d, "device"))
        if vid is None or did is None:
            continue
        try:
            out.append({"name": name, "dir": d, "vid": int(vid, 16), "did": int(did, 16),
                        "cls": int(read_text(os.path.join(d, "class")) or "0", 16)})
        except ValueError:
            continue
    return out


def bdf_of(dev):
    """Real sysfs names are BDFs; tolerate '_' only for synthetic test trees."""
    name = dev["name"]
    if re.match(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]$", name):
        return name.lower()
    return name.replace("_", ":").lower()


def bus_of(dev):
    m = re.match(r"^[0-9a-fA-F]+:([0-9a-fA-F]{2}):", bdf_of(dev))
    return int(m.group(1), 16) if m else None


def link_config_lines(cfg, cap):
    lines = []
    lncap = cfg.r32(cap + 0x0C)
    lnctl_sta = cfg.r32(cap + 0x10)
    lncap2 = cfg.r32(cap + 0x2C)
    lnctl2 = cfg.r32(cap + 0x30)
    sta = lnctl_sta >> 16
    ctl = lnctl_sta & 0xFFFF
    lines.append("  PCIe cap @ config 0x%02X" % cap)
    lines.append("  LNKCAP  = %s  max_speed=%s max_width=x%d" %
                 (h(lncap), SPEED.get(lncap & 0xF, "?"), (lncap >> 4) & 0x3F))
    lines.append("  LNKCTL  = 0x%04X  LNKSTA(hardware) = %s  current_speed=%s current_width=x%d training=%s" %
                 (ctl, h(sta), SPEED.get(sta & 0xF, "?"), (sta >> 4) & 0x3F,
                  "yes" if sta & 0x800 else "no"))
    lines.append("  LNKCAP2 = %s  supported-speed vector bits[7:1]=0b%s (2.5=%s, 5.0=%s, 8.0=%s, 16.0=%s)" %
                 (h(lncap2), format((lncap2 >> 1) & 0x7F, "07b"),
                  "yes" if lncap2 & 0x2 else "no", "yes" if lncap2 & 0x4 else "no",
                  "yes" if lncap2 & 0x8 else "no", "yes" if lncap2 & 0x10 else "no"))
    tls = lnctl2 & 0xF
    lines.append("  LNKCTL2 = %s  TLS[3:0]=%d (%s)" %
                 (h(lnctl2), tls, SPEED.get(tls, "unspecified/other") if tls else "not requested/unspecified"))
    return lines, {"lncap": lncap, "lnctl_sta": lnctl_sta, "lncap2": lncap2, "lnctl2": lnctl2,
                   "max_speed": lncap & 0xF, "max_width": (lncap >> 4) & 0x3F,
                   "current_speed": sta & 0xF,
                   "current_width": (sta >> 4) & 0x3F}


def probe_one(root, gpu, all_devices):
    bdf = bdf_of(gpu)
    print("=" * 78)
    print("GPU %s  %04x:%04x  class=%s" % (bdf, VID, gpu["did"], pci_class_text(gpu["cls"])))
    drv = os.path.join(gpu["dir"], "driver")
    print("  driver: %s" % (os.path.basename(os.path.realpath(drv)) if os.path.exists(drv) else "unbound"))
    for fn in ("current_link_speed", "current_link_width", "max_link_speed", "max_link_width"):
        val = read_text(os.path.join(gpu["dir"], fn))
        if val is not None:
            print("  sysfs %-21s %s" % (fn + ":", val))

    cfg_path = os.path.join(gpu["dir"], "config")
    cfg = None
    try:
        cfg = Config(cfg_path)
        cap = pcie_cap(cfg)
        if cap is None:
            print("  ERROR: PCIe capability (id 0x10) not found in config space")
            return False
        print("GPU PCIe link:")
        g_lines, g_link = link_config_lines(cfg, cap)
        for line in g_lines:
            print(line)
    except Exception as e:
        print("  ERROR reading GPU config space: %s" % e)
        return False

    upinfo = None
    up = find_upstream_from(all_devices, gpu)
    if up is None:
        print("upstream bridge: NOT FOUND (cannot assess root-port side)")
    else:
        ubdf = bdf_of(up)
        print("upstream bridge: %s class=%s" % (ubdf, pci_class_text(up["cls"])))
        ucfg = None
        try:
            ucfg = Config(os.path.join(up["dir"], "config"))
            ucap = pcie_cap(ucfg)
            if ucap is None:
                print("  upstream has no PCIe capability")
            else:
                u_lines, upinfo = link_config_lines(ucfg, ucap)
                for line in u_lines:
                    print("  " + line.strip())
        except Exception as e:
            print("  ERROR reading upstream config space: %s" % e)
        finally:
            if ucfg is not None:
                ucfg.close()

    try:
        bar = ReadOnlyBar(os.path.join(gpu["dir"], "resource0"))
    except Exception as e:
        print("  BAR0 read-only map failed: %s" % e)
        print("  On Linux this can be CONFIG_IO_STRICT_DEVMEM/LSM/lockdown, not a hardware fault.")
        print("  See UT8IFG/p104-100-unlock-linux README: iomem=relaxed is one trade-off for some kernels.")
        return True

    try:
        print("  BAR0 read-only mmap: OK (resource st_size=%s)" % h(bar.size))
        # P106/P104 research maps the mirror page at 0x88000 and reads gcap+offset in that page.
        m_lncap_off = PAGE_BAR + ((cap + 0x0C) & 0xFFF)
        m_lncap2_off = PAGE_BAR + ((cap + 0x2C) & 0xFFF)
        m_lnctlsta_off = PAGE_BAR + ((cap + 0x10) & 0xFFF)
        m_lnctl2_off = PAGE_BAR + ((cap + 0x30) & 0xFFF)
        m1, m2 = bar.r32(m_lncap_off), bar.r32(m_lncap2_off)
        m3, m4 = bar.r32(m_lnctlsta_off), bar.r32(m_lnctl2_off)
        match = (m1 == g_link["lncap"] and m2 == g_link["lncap2"])
        print("  BAR0 mirror fingerprint: %s" % ("MATCH" if match else "MISMATCH"))
        print("    LNKCAP  cfg=%s  BAR0[%s]=%s" % (h(g_link["lncap"]), h(m_lncap_off), h(m1)))
        print("    LNKCAP2 cfg=%s  BAR0[%s]=%s" % (h(g_link["lncap2"]), h(m_lncap2_off), h(m2)))
        print("    LNK_CMD_STA cfg=%s  BAR0[%s]=%s%s" %
              (h(g_link["lnctl_sta"]), h(m_lnctlsta_off), h(m3), "" if m3 == g_link["lnctl_sta"] else "  (differs while link changes)"))
        print("    LNKCTL2 cfg=%s  BAR0[%s]=%s" % (h(g_link["lnctl2"]), h(m_lnctl2_off), h(m4)))
        print("    NOTE: MATCH validates two read-only mirror windows only. It does NOT prove")
        print("          that write offsets/bit meanings are identical on GP102/P102-100.")

        print("  BAR0 registers (raw, read-only):")
        vals = {}
        for name, off, note in REGISTERS:
            try:
                v = bar.r32(off)
            except Exception as e:
                print("    %-24s @ %s  READ ERROR: %s" % (name, h(off), e))
                continue
            vals[off] = v
            tag = ""
            if v == 0xFFFFFFFF:
                tag = "  [all ones: inaccessible/device gone]"
            elif is_poison(v):
                tag = "  [poison sentinel: not data]"
            print("    %-24s @ %s = %s%s" % (name, h(off), h(v), tag))
            # No elaborate interpretation for a sentinel value.

        v = vals.get(0x8C040)
        if v is not None and v != 0xFFFFFFFF and not is_poison(v):
            speed_field = (v >> 18) & 0x3
            width_field = v & 0xE0000000
            wn = {0x20000000: "x4 (bit29)", 0x40000000: "x8 (bit30)",
                  0x80000000: "x16 declaration (bit31)"}.get(width_field, "unrecognised")
            print("  Decode 0x8C040: speed[19:18]=%d (%s); width[31:29]=%s %s; COMMIT(bit0)=%d" %
                  (speed_field, {0: "Pascal encoding 8.0 GT/s", 1: "Pascal encoding 5.0 GT/s",
                                 2: "Pascal encoding 2.5 GT/s", 3: "reserved"}.get(speed_field, "?"),
                   h(width_field), wn, v & 1))
        v = vals.get(0x8841C)
        if v is not None and v != 0xFFFFFFFF and not is_poison(v):
            print("  Decode 0x8841C: bit15=%d bit14=%d bit13=%d bit12=%d bit11=%d" %
                  ((v >> 15) & 1, (v >> 14) & 1, (v >> 13) & 1, (v >> 12) & 1, (v >> 11) & 1))
        v = vals.get(0x2241C)
        if v is not None and v != 0xFFFFFFFF and not is_poison(v):
            print("  Decode 0x2241C: bit0(PCIE_VERSION)=%d bit7(PCIE_SPEED/FULL)=%d upper24=%s %s" %
                  (v & 1, (v >> 7) & 1, h(v >> 8),
                   "zero (matches P106 guarded layout)" if (v >> 8) == 0 else "NON-ZERO: do not blindly OR 0x81"))
        v = vals.get(0x8C2C0)
        if v is not None and v != 0xFFFFFFFF and not is_poison(v):
            print("  Decode 0x8C2C0: bit2(DIS_G2 per community sources)=%d" % ((v >> 2) & 1))
        v = vals.get(0x8C300)
        if v is not None and v != 0xFFFFFFFF and not is_poison(v):
            print("  Decode 0x8C300: bit4 (P2UNLOCK/Elohim live recipes clear it)=%d" % ((v >> 4) & 1))
        v = vals.get(0x8C1C0)
        if v is not None and v != 0xFFFFFFFF and not is_poison(v):
            print("  Decode 0x8C1C0: [19:16]=%d [17:16]=%d [21:20]=%d bit2(PCIE_V2_SUPPORTED per P104 notes)=%d; "
                  "P2UNLOCK/Elohim live recipes write [19:16]=2, duytoram does not write this register" %
                  ((v >> 16) & 0xF, (v >> 16) & 0x3, (v >> 20) & 0x3, (v >> 2) & 1))
        v = vals.get(0x8860C)
        if v is not None and v != 0xFFFFFFFF and not is_poison(v):
            print("  Decode 0x8860C: bit0=%d (research P104 calls it VSEC_DEVICE, bit0 self-clearing)" % (v & 1))

        print("  Read-only observations (hypotheses to verify, not a green light to write):")
        if g_link["max_speed"] < 2:
            print("    - GPU LNKCAP currently advertises only < 5.0 GT/s: a plain retrain without changing the declaration cannot reach Gen2.")
        else:
            print("    - GPU LNKCAP currently advertises at least 5.0 GT/s (Gen2).")
        if g_link["current_speed"] >= 2:
            print("    - Hardware LNKSTA already reports >= Gen2. No unlock is indicated.")
        else:
            print("    - Hardware LNKSTA currently below Gen2: candidate for the experimental live-group investigation.")
        if upinfo is None:
            print("    - Upstream root port was not inspected: no conclusion about its capabilities.")
        else:
            if upinfo["max_speed"] < 2:
                print("    - Upstream port LNKCAP max < Gen2: link cannot negotiate Gen2 through this port.")
            else:
                print("    - Upstream port can advertise >= Gen2.")
            if upinfo["current_speed"] != g_link["current_speed"]:
                print("    - Endpoint and upstream LNKSTA speeds differ: sample again / check topology.")
        if not match:
            print("    - MISMATCH: layout assumptions NOT confirmed. Do not run any writer, even with a force flag.")
        if g_link["max_width"] < 16:
            print("    - GPU LNKCAP max width x%d: software cannot train wider than this declaration." % g_link["max_width"])
        else:
            print("    - GPU LNKCAP declares max width x%d; actual trained width is x%d. Declaration != physical wiring." %
                  (g_link["max_width"], g_link["current_width"]))
        return True
    finally:
        bar.close()


def find_upstream_from(all_devices, gpu):
    """Nearest PCI-to-PCI bridge covering the GPU bus.

    all_devices entries only carry sysfs metadata; read bridge config O_RDONLY here.
    """
    gbus = bus_of(gpu)
    if gbus is None:
        return None
    best = None
    for d in all_devices:
        if d["name"] == gpu["name"] or (d["cls"] & 0xFFFF00) != 0x060400:
            continue
        cfg = None
        try:
            cfg = Config(os.path.join(d["dir"], "config"))
            v = cfg.r32(0x18)
            sec, sub = (v >> 8) & 0xFF, (v >> 16) & 0xFF
            if sec <= gbus <= sub and (best is None or sec > best[0]):
                best = (sec, d)
        except Exception:
            pass
        finally:
            if cfg is not None:
                cfg.close()
    return best[1] if best else None


def main():
    ap = argparse.ArgumentParser(description="READ-ONLY diagnostic for NVIDIA P102-100 (10de:1b07). Never writes hardware.")
    ap.add_argument("--bdf", help="only this BDF (e.g. 0000:51:00.0)")
    ap.add_argument("--sysfs-root", default="/sys", help=argparse.SUPPRESS)
    ap.add_argument("--did", action="append", type=lambda s: int(s, 16), help=argparse.SUPPRESS)
    args = ap.parse_args()
    if os.name != "nt" and hasattr(os, "geteuid") and os.geteuid() != 0:
        print("NOTE: root is normally required to read config space and resource0; nothing is written.")
    dids = {DID}
    if args.did:
        dids |= set(args.did)
    all_d = devices(args.sysfs_root)
    gpus = [d for d in all_d if d["vid"] == VID and d["did"] in dids]
    if args.bdf:
        gpus = [d for d in gpus if bdf_of(d) == args.bdf.lower() or bdf_of(d).endswith(":" + args.bdf.lower().lstrip("0000:"))]
    if not gpus:
        print("No NVIDIA device 10de:%s found under %s" % (":".join("%04x" % x for x in sorted(dids)), args.sysfs_root))
        return 1
    print("P102-100 READ-ONLY probe: no config writes, no BAR0 writes, PROT_READ mapping only.")
    print("Found %d candidate GPU(s): %s" % (len(gpus), ", ".join(bdf_of(g) for g in gpus)))
    for g in gpus:
        try:
            probe_one(args.sysfs_root, g, all_d)
        except Exception as e:
            print("ERROR probing %s: %s" % (bdf_of(g), e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
