#!/usr/bin/env python3
"""p102_gen2d.py -- conservative PCIe Gen2 keeper for NVIDIA P102-100 on Linux.

Empirically based on the 2026-12-21 P102-100 (10de:1b07) experiment on kernel
7.0 / NVIDIA 580.196.07:
  * cold state latches Gen2 after the short live group (LTSSM, PUNITS, release
    downgrade gates, LINK_CONFIG speed field, PL_LINK_RATE target, VSEC);
  * root-port TLS=2 + one Root Link Retrain brings both ends to 5.0 GT/s x4;
  * CUDA context creation makes nvidia.ko rewrite BAR0 0x8C040.SPEED back to 2
    while the capability declaration (LNKCAP2=0x06) stays latched.  Rewriting
    only the legal SPEED field and retraining the root port restores Gen2.

This daemon is deliberately different from the AI-generated p102_unlock.py:
  - preserves the strap-selected physical width: x4 on stock cards, x16 on a
    reworked/trained card whose LINK_CONFIG[31:27] already reads 16;
  - read-mostly: in steady state it only reads; writes only on a deviation;
  - never sets COMMIT, never changes width bits, never does reset/unbind;
  - one instance (flock); bounded retrain burst, cooldown, no busy loop on a
    dead device; errors are logged and writes are not attempted to sentinels;
  - all writes read back and checked; volatile only;
  - does not install itself; a separate systemd unit is used by the operator.

Root only. Stdlib only. No hardware writes happen when invoked with --dry-run.
"""
from __future__ import annotations

import argparse
import datetime
import errno
import fcntl
import glob
import mmap
import os
import re
import signal
import struct
import sys
import time

VID, DID = 0x10DE, 0x1B07
BAR_LEN = 0x90000
R_PRIV, R_VSEC_DEV, R_VSEC_HIER, R_LTSSM = 0x8841C, 0x8860C, 0x88610, 0x8872C
R_LINKCFG, R_PL_RATE, R_CYA, R_UNK300 = 0x8C040, 0x8C1C0, 0x8C2C0, 0x8C300
R_PUNITS = 0x2241C
R_MIRROR_LNKCAP, R_MIRROR_LNKCAP2 = 0x88084, 0x880A4
LINKCFG_SPEED_MASK = 0x000C0000
LINKCFG_GEN2 = 0x00040000
POISON = lambda v: v in (0xFFFFFFFF, 0xDEADBEEF, 0xDEADDEAD) or (v & 0xFFF00000) == 0xBAD00000

START = time.monotonic()


def stamp():
    return datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3]


def log(msg):
    print("%s [+%8.3fs] %s" % (stamp(), time.monotonic() - START, msg), flush=True)


def readfile(path):
    try:
        with open(path, "r") as f:
            return f.read().strip()
    except OSError:
        return None


class Fault(Exception):
    """Transient or fatal hardware/access anomaly; current action is aborted."""


class Keeper:
    def __init__(self, args, bdf, upbdf):
        self.args = args
        self.bdf = bdf
        self.upbdf = upbdf
        self.devdir = os.path.join(args.sysfs_root, "bus", "pci", "devices", bdf)
        self.cfgfd = os.open(os.path.join(self.devdir, "config"), os.O_RDWR)
        self.barfd = os.open(os.path.join(self.devdir, "resource0"), os.O_RDWR)
        size = os.fstat(self.barfd).st_size
        if size < BAR_LEN:
            raise Fault("resource0 too small (0x%X)" % size)
        self.mm = mmap.mmap(self.barfd, BAR_LEN, flags=mmap.MAP_SHARED,
                            prot=mmap.PROT_READ | mmap.PROT_WRITE, offset=0)
        self.upfd = None
        self.upcap = None
        self.gcap = self._find_cap_fd(self.cfgfd, 0x34)
        self.upcap = self._open_upstream()
        # Physical width is a separate, sticky strap/declaration.  The keeper
        # must preserve it: x4 on stock cards, x16 on a reworked card trained
        # by the controlled p102_width_try protocol.  0x8C040[31:27] encodes
        # the declared lane count (4 or 16 on this fleet).
        init_cfg = self.bar32(R_LINKCFG)
        if POISON(init_cfg) or (init_cfg & 1):
            raise Fault("initial LINK_CONFIG untrusted: %s" % hex(init_cfg))
        self.width_code = (init_cfg >> 27) & 0x1F
        if self.width_code not in (4, 8, 16):
            raise Fault("unsupported initial width code %d in LINK_CONFIG %s" % (self.width_code, hex(init_cfg)))
        self.expected_width = self.width_code
        # counters/state
        self.rate_fixes = 0
        self.group_applies = 0
        self.retrains = 0
        self.recoveries = 0
        self.up_events = 0
        self.first_bad = None
        self.last_retrain = -1e9
        self.last_group = -1e9
        self.burst = 0
        self.cooldown_until = 0.0
        self.err_streak = 0
        self.err_since = None
        self.last_err_log = 0.0
        self.last_err_text = ""
        self.healthy_once = False
        self.last_retrain_log = -1e9

    # ---------- raw access ----------
    def r32(self, off):
        d = os.pread(self.cfgfd, 4, off)
        if len(d) != 4:
            raise Fault("short config r32 at %s" % hex(off))
        return struct.unpack("<I", d)[0]

    def r16cfg(self, off):
        d = os.pread(self.cfgfd, 2, off)
        if len(d) != 2:
            raise Fault("short config r16 at %s" % hex(off))
        return struct.unpack("<H", d)[0]

    def w16cfg(self, off, val):
        if self.args.dry_run:
            return
        if os.pwrite(self.cfgfd, struct.pack("<H", val & 0xFFFF), off) != 2:
            raise Fault("short config write at %s" % hex(off))

    def bar32(self, off):
        return struct.unpack_from("<I", self.mm, off)[0]

    def barw(self, off, val):
        if self.args.dry_run:
            return
        struct.pack_into("<I", self.mm, off, val & 0xFFFFFFFF)

    def _find_cap_fd(self, fd, base_ptr_off, width32=False):
        def rd8(off):
            d = os.pread(fd, 1, off)
            if len(d) != 1:
                raise Fault("short cap pointer read")
            return d[0]
        def rd32(off):
            d = os.pread(fd, 4, off)
            if len(d) != 4:
                raise Fault("short cap dword read")
            return struct.unpack("<I", d)[0]
        ptr = rd8(base_ptr_off) & 0xFC
        seen = set()
        while ptr and ptr not in seen and 0x40 <= ptr <= 0xFC:
            seen.add(ptr)
            v = rd32(ptr)
            if (v & 0xFF) == 0x10:
                return ptr
            ptr = (v >> 8) & 0xFC
        raise Fault("PCIe capability 0x10 not found")

    def _open_upstream(self):
        if self.upfd is not None:
            try:
                os.close(self.upfd)
            except OSError:
                pass
            self.upfd = None
        if not self.upbdf:
            raise Fault("upstream bridge unknown")
        path = os.path.join(self.args.sysfs_root, "bus", "pci", "devices", self.upbdf, "config")
        self.upfd = os.open(path, os.O_RDWR)
        cap = self._find_cap_fd(self.upfd, 0x34)
        if cap != 0x40:
            raise Fault("unexpected upstream PCIe cap offset 0x%X" % cap)
        lncap = self.up32(cap + 0x0C)
        if (lncap & 0xF) < 2 or ((lncap >> 4) & 0x3F) < 4:
            raise Fault("upstream port lacks Gen2/x4 capability: %s" % hex(lncap))
        return cap

    def up16(self, off):
        d = os.pread(self.upfd, 2, off)
        if len(d) != 2:
            raise Fault("short upstream r16")
        return struct.unpack("<H", d)[0]

    def up32(self, off):
        d = os.pread(self.upfd, 4, off)
        if len(d) != 4:
            raise Fault("short upstream r32")
        return struct.unpack("<I", d)[0]

    def upw16(self, off, val):
        if self.args.dry_run:
            return
        if os.pwrite(self.upfd, struct.pack("<H", val & 0xFFFF), off) != 2:
            raise Fault("short upstream write")

    # ---------- guarded register operations ----------
    def mmio_exact(self, off, name, old, new):
        if POISON(old):
            raise Fault("BAR0[%s] %s reads sentinel %s before write" % (hex(off), name, hex(old)))
        if old == new:
            return False
        if self.args.dry_run:
            log("[%s] DRY-WOULD-WRITE %s BAR0[%s] %s -> %s" % (self.bdf, name, hex(off), hex(old), hex(new)))
            return True
        self.barw(off, new)
        back = self.bar32(off)
        if back != new:
            raise Fault("READBACK MISMATCH %s BAR0[%s]: wrote %s got %s" % (name, hex(off), hex(new), hex(back)))
        log("[%s] write %-22s BAR0[%s] %s -> %s readback OK" % (self.bdf, name, hex(off), hex(old), hex(new)))
        return True

    def _rmw(self, off, name, clear=0, set_=0, mask=None, value=None):
        old = self.bar32(off)
        if mask is not None:
            new = (old & ~mask) | (value & mask)
        else:
            new = ((old & ~clear) | set_) & 0xFFFFFFFF
        new &= 0xFFFFFFFF
        if off == R_LINKCFG:
            if old & 1:
                raise Fault("LINK_CONFIG has COMMIT=1 (%s); refusing to touch it" % hex(old))
            if ((old >> 27) & 0x1F) not in (4, 8, 16):
                raise Fault("LINK_CONFIG unexpected width code %s; refusing" % hex(old))
            if new & 1 or ((new >> 27) & 0x1F) != ((old >> 27) & 0x1F):
                raise Fault("internal LINK_CONFIG guard failed")
        if off == R_PUNITS and (old & 0xFFFFFF00):
            raise Fault("PUNITS upper 24 bits are nonzero (%s); refusing OR 0x81" % hex(old))
        return self.mmio_exact(off, name, old, new)

    def apply_group(self, now):
        """Short live group that latched LNKCAP2=0x06 on P102-100. Idempotent."""
        self.last_group = now
        self.group_applies += 1
        # Verify the two read-only mirrors before any batch write.
        lncap = self.r32(self.gcap + 0x0C)
        lncap2 = self.r32(self.gcap + 0x2C)
        if self.bar32(R_MIRROR_LNKCAP) != lncap or self.bar32(R_MIRROR_LNKCAP2) != lncap2:
            raise Fault("fingerprint mismatch: BAR mirror != config; refusing group")
        log("[%s] applying short live group (declaration not latched: LNKCAP2=%s)" % (self.bdf, hex(lncap2)))
        self._rmw(R_LTSSM, "LTSSM trigger", mask=0x0F, value=0x06)
        self._rmw(R_PUNITS, "PUNITS.PCI", mask=0x81, value=0x81)
        self._rmw(R_PRIV, "PRIV_MISC_1 release gate", clear=0x00006000)
        self._rmw(R_CYA, "CYA_0 clear DIS_G2", clear=0x00000004)
        self._rmw(R_UNK300, "UNK300 clear bit4", clear=0x00000010)
        self._rmw(R_LINKCFG, "LINKCFG speed=Gen2", mask=LINKCFG_SPEED_MASK, value=LINKCFG_GEN2)
        self._rmw(R_PL_RATE, "PL_LINK_RATE target", mask=0x000F0000, value=0x00020000)
        self._rmw(R_VSEC_HIER, "VSEC_HIERARCHY", clear=1 << 12, set_=1)

    def check_identity(self):
        vid, did = struct.unpack("<HH", os.pread(self.cfgfd, 4, 0))
        if (vid, did) != (VID, DID):
            raise Fault("unexpected identity %04x:%04x" % (vid, did))

    # ---------- per-tick state machine ----------
    def tick(self):
        now = time.monotonic()
        if now < self.cooldown_until:
            return
        self.check_identity()
        gcap, ucap = self.gcap, self.upcap
        l2 = self.r32(gcap + 0x2C)
        sta_g = self.r16cfg(gcap + 0x12)
        sta_u = self.up16(ucap + 0x12)
        decl_ok = (l2 & 0x6) == 0x6
        if not decl_ok:
            if now - self.last_group >= self.args.group_gap_ms / 1000.0:
                self.apply_group(now)
                if not self.args.dry_run:
                    time.sleep(0.01)
                l2 = self.r32(gcap + 0x2C)
                decl_ok = (l2 & 0x6) == 0x6
                if not decl_ok:
                    log("[%s] declaration still not latched after group: LNKCAP2=%s" % (self.bdf, hex(l2)))
        # 1) speed request in BAR0: driver resets this on CUDA context init
        lc = self.bar32(R_LINKCFG)
        if POISON(lc) or (lc & 1):
            raise Fault("LINK_CONFIG untrusted: %s" % hex(lc))
        if ((lc >> 18) & 3) != 1:
            if self._rmw(R_LINKCFG, "LINKCFG speed=Gen2", mask=LINKCFG_SPEED_MASK, value=LINKCFG_GEN2):
                self.rate_fixes += 1
        # 2) target link speed on both ends
        gt = self.r16cfg(gcap + 0x30)
        if (gt & 0xF) != 2:
            new = (gt & ~0xF) | 2
            self.w16cfg(gcap + 0x30, new)
            back = self.r16cfg(gcap + 0x30)
            log("[%s] set GPU LNKCTL2 0x%04X -> 0x%04X readback 0x%04X" % (self.bdf, gt, new, back))
            if (back & 0xF) != 2:
                raise Fault("GPU TLS did not stick")
        ut = self.up16(ucap + 0x30)
        if (ut & 0xF) != 2:
            new = (ut & ~0xF) | 2
            self.upw16(ucap + 0x30, new)
            back = self.up16(ucap + 0x30)
            log("[%s] set upstream LNKCTL2 0x%04X -> 0x%04X readback 0x%04X" % (self.bdf, ut, new, back))
            if (back & 0xF) != 2:
                raise Fault("upstream TLS did not stick")
        # 3) judge the real hardware state
        good = ((sta_g & 0xF) == 2 and ((sta_g >> 4) & 0x3F) == self.expected_width and
                (sta_u & 0xF) == 2 and ((sta_u >> 4) & 0x3F) == self.expected_width)
        if good:
            if self.first_bad is not None:
                ms = (now - self.first_bad) * 1000.0
                self.recoveries += 1
                log("[%s] RECOVERED Gen2 x%d after %.1f ms (retrains in burst=%d, rate_fixes=%d, recoveries=%d)" %
                    (self.bdf, self.expected_width, ms, self.burst, self.rate_fixes, self.recoveries))
                self.first_bad = None
                self.burst = 0
            elif not self.healthy_once:
                log("[%s] GEN2 ACTIVE both ends at x%d: GPU LNKSTA=%s upstream LNKSTA=%s LNKCAP2=%s LNKCTL2(gpu)=0x%04X(up)=0x%04X LINKCFG=%s" %
                    (self.bdf, self.expected_width, hex(sta_g), hex(sta_u), hex(l2), self.r16cfg(gcap + 0x30), self.up16(ucap + 0x30), hex(self.bar32(R_LINKCFG))))
            self.healthy_once = True
            self.err_streak = 0
            self.err_since = None
            return
        # Not Gen2 on both ends.
        if self.first_bad is None:
            self.first_bad = now
            self.burst = 0
            log("[%s] DROP/DEGRADED detected: GPU LNKSTA=%s upstream LNKSTA=%s; LNKCAP2=%s LINKCFG=%s TLS(gpu)=%d TLS(up)=%d" %
                (self.bdf, hex(sta_g), hex(sta_u), hex(l2), hex(self.bar32(R_LINKCFG)),
                 self.r16cfg(gcap + 0x30) & 0xF, self.up16(ucap + 0x30) & 0xF))
        if not decl_ok:
            return  # wait for declaration; do not retrain-spam
        if now - self.last_retrain < self.args.retrain_gap_ms / 1000.0:
            return
        if self.burst >= self.args.max_burst:
            log("[%s] retrain burst exhausted (%d); cooling down %.1f s before retrying group" %
                (self.bdf, self.burst, self.args.cooldown_s))
            self.cooldown_until = now + self.args.cooldown_s
            self.burst = 0
            self.last_group = -1e9  # after cooldown re-apply full live group
            self.last_retrain = -1e9
            return
        ctl = self.up16(ucap + 0x10)
        self.upw16(ucap + 0x10, ctl | 0x20)
        self.retrains += 1
        self.burst += 1
        self.last_retrain = now
        if self.burst == 1 or now - self.last_retrain_log >= 1.0:
            self.last_retrain_log = now
            log("[%s] root-port Retrain attempt %d/%d (LNKCTL 0x%04X -> 0x%04X)" %
                (self.bdf, self.burst, self.args.max_burst, ctl, ctl | 0x20))

    def note_error(self, e, now):
        self.err_streak += 1
        if self.err_since is None:
            self.err_since = now
        txt = "%s: %s" % (type(e).__name__, e)
        if txt != self.last_err_text or now - self.last_err_log >= 2.0:
            log("[%s] ACCESS ERROR (streak=%d): %s -- no writes while abnormal" % (self.bdf, self.err_streak, txt))
            self.last_err_log = now
            self.last_err_text = txt
        # Reopen upstream lazily if it was the failing descriptor; never unbind/reset.
        if self.err_streak in (3, 10, 30):
            try:
                self._open_upstream()
            except Exception:
                pass

    def counters(self):
        return ("rate_fixes=%d recoveries=%d retrains=%d groups=%d" %
                (self.rate_fixes, self.recoveries, self.retrains, self.group_applies))

    def close(self):
        for obj in ("mm", "barfd", "cfgfd", "upfd"):
            v = getattr(self, obj, None)
            if v is None:
                continue
            try:
                if obj == "mm":
                    v.close()
                else:
                    os.close(v)
            except Exception:
                pass
            setattr(self, obj, None)


def discover(root):
    gpus = []
    for d in sorted(glob.glob(os.path.join(root, "bus", "pci", "devices", "*"))):
        name = os.path.basename(d)
        if not re.match(r"^[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]$", name):
            continue
        v, did = readfile(os.path.join(d, "vendor")), readfile(os.path.join(d, "device"))
        if v is None or did is None:
            continue
        try:
            if int(v, 16) == VID and int(did, 16) == DID and os.path.exists(os.path.join(d, "driver")):
                gpus.append(name.lower())
        except ValueError:
            pass
    return gpus


def upstream_of(root, bdf):
    bus = int(bdf.split(":")[1], 16)
    best = None
    for d in sorted(glob.glob(os.path.join(root, "bus", "pci", "devices", "*"))):
        cls = readfile(os.path.join(d, "class"))
        try:
            if cls is None or (int(cls, 16) & 0xFFFF00) != 0x060400:
                continue
            fd = os.open(os.path.join(d, "config"), os.O_RDONLY)
            try:
                v = struct.unpack("<I", os.pread(fd, 4, 0x18))[0]
            finally:
                os.close(fd)
            sec, sub = (v >> 8) & 0xFF, (v >> 16) & 0xFF
            if sec <= bus <= sub and (best is None or sec > best[0]):
                best = (sec, os.path.basename(d).lower())
        except Exception:
            continue
    return best[1] if best else None


def main():
    ap = argparse.ArgumentParser(description="Conservative P102-100 PCIe Gen2 keeper (keeps trained width x4/x16)")
    ap.add_argument("--interval-ms", type=float, default=20.0)
    ap.add_argument("--retrain-gap-ms", type=float, default=150.0)
    ap.add_argument("--max-burst", type=int, default=20)
    ap.add_argument("--cooldown-s", type=float, default=3.0)
    ap.add_argument("--group-gap-ms", type=float, default=500.0)
    ap.add_argument("--bdf", action="append", help="restrict to BDF (repeatable); default all 10de:1b07 with nvidia bound")
    ap.add_argument("--duration", type=float, default=0.0, help="stop after N seconds (0=forever; for tests)")
    ap.add_argument("--start-delay", type=float, default=0.0, help="wait N seconds after boot before first scan (service uses a safety delay)")
    ap.add_argument("--sysfs-root", default="/sys")
    ap.add_argument("--lock-file", default="/run/p102-gen2d.lock")
    ap.add_argument("--dry-run", action="store_true", help="do not perform writes; only log intended ones")
    ap.add_argument("--status-interval-s", type=float, default=30.0)
    args = ap.parse_args()
    if os.geteuid() != 0:
        print("ERROR: root required", file=sys.stderr)
        return 2
    lockfd = os.open(args.lock_file, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lockfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as e:
        if e.errno in (errno.EAGAIN, errno.EACCES):
            print("another p102_gen2d instance holds %s" % args.lock_file, file=sys.stderr)
            return 3
        raise
    os.ftruncate(lockfd, 0)
    os.write(lockfd, ("%d\n" % os.getpid()).encode())
    stop = {"flag": False}
    def on_signal(signum, frame):
        stop["flag"] = True
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    start = time.monotonic()
    log("p102_gen2d starting pid=%d interval=%.1fms retrain_gap=%.0fms max_burst=%d dry_run=%s" %
        (os.getpid(), args.interval_ms, args.retrain_gap_ms, args.max_burst, args.dry_run))
    if args.start_delay > 0:
        log("startup safety delay %.1f s (letting NVIDIA/udev finish boot initialization)" % args.start_delay)
        delay_end = time.monotonic() + args.start_delay
        while not stop["flag"] and time.monotonic() < delay_end:
            time.sleep(0.2)
    keepers = {}
    next_discovery = 0.0
    last_status = start
    while not stop["flag"]:
        now = time.monotonic()
        if args.duration and now - start >= args.duration:
            break
        if now >= next_discovery:
            next_discovery = now + 2.0
            try:
                found = discover(args.sysfs_root)
                if args.bdf:
                    wanted = [b.lower() for b in args.bdf]
                    found = [b for b in wanted if b in found]
                for b in found:
                    if b in keepers:
                        continue
                    up = upstream_of(args.sysfs_root, b)
                    try:
                        k = Keeper(args, b, up)
                        keepers[b] = k
                        log("[%s] attached (upstream=%s, GPU cap=0x%X, upstream cap=%s)" % (b, up, k.gcap, hex(k.upcap) if k.upcap else "?"))
                    except Exception as e:
                        log("[%s] attach failed: %s: %s" % (b, type(e).__name__, e))
                for b in list(keepers):
                    if args.bdf and b not in [x.lower() for x in args.bdf]:
                        continue
            except Exception as e:
                log("discovery error: %s" % e)
        if not keepers:
            if not args.bdf or True:
                time.sleep(0.2)
                continue
        for b, k in list(keepers.items()):
            if stop["flag"]:
                break
            now = time.monotonic()
            try:
                k.tick()
            except Exception as e:
                k.note_error(e, now)
        now = time.monotonic()
        if now - last_status >= args.status_interval_s:
            last_status = now
            for b, k in keepers.items():
                log("[%s] status: %s | up_events=%d bad_for=%s" %
                    (b, k.counters(), k.up_events, ("%.1fs" % (now - k.first_bad)) if k.first_bad is not None else "none"))
        time.sleep(max(0.001, args.interval_ms / 1000.0))
    for k in keepers.values():
        log("[%s] final counters: %s" % (k.bdf, k.counters()))
        k.close()
    log("p102_gen2d stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
