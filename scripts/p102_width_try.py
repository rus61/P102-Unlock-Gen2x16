#!/usr/bin/env python3
"""p102_width_try.py -- EXPERIMENTAL, VOLATILE PCIe width exploration for P102-100.

Separate from p102_gen2d.py.  Only for a maintenance window on ONE card; the
Gen2 keeper must be stopped first (all write phases check its flock).

Phases:
  status    read-only detailed width snapshot
  arm16     change only 0x8C040[31:27] from x4 code (4) to x16 code (16),
            preserving the lower 27 bits (including speed/TLS-related policy)
  retrain   bounded conventional root-port Retrain Link, observe width
  detect    EXPERIMENTAL full link cycle: lower root TLS to 2.5 GT/s, set root
            LNKCTL.LinkDisable(bit4) for --hold-ms without touching GPU,
            clear it (PCIe Detect), poll, restore root TLS2, then root retrain.
            Based on public CMP100-100 native-width protocol; NOT yet proven on
            P102-100.  A failed Detect can leave the endpoint unavailable until
            reboot/full reset.  Never run on a card with active work.

No VBIOS/fuse/strap writes.  Original warm snapshot stored O_EXCL.
"""
from __future__ import annotations
import argparse, datetime, fcntl, json, mmap, os, struct, sys, time

VID, DID = 0x10DE, 0x1B07
BAR_LEN = 0x90000
R_PRIV, R_VSEC_DEV, R_VSEC_HIER, R_LTSSM = 0x8841C, 0x8860C, 0x88610, 0x8872C
R_LINKCFG, R_PL_RATE, R_CYA, R_UNK300, R_PUNITS = 0x8C040, 0x8C1C0, 0x8C2C0, 0x8C300, 0x2241C
R_WIDTH = 0x8C080
R_MIRROR_LNKCAP, R_MIRROR_LNKCAP2, R_MIRROR_LNKCTLSTA = 0x88084, 0x880A4, 0x88088
WIDTH_MASK = 0xF8000000


def h(v): return "0x%08X" % (v & 0xFFFFFFFF)
def bad(v): return v in (0xFFFFFFFF, 0xDEADBEEF, 0xDEADDEAD) or (v & 0xFFF00000) == 0xBAD00000
def log(s): print("%s %s" % (datetime.datetime.now().strftime("%H:%M:%S.%f")[:-3], s), flush=True)


class Dev:
    def __init__(self, root, bdf, upbdf):
        self.root, self.bdf, self.upbdf = root, bdf.lower(), upbdf.lower()
        self.dir = os.path.join(root, "bus", "pci", "devices", self.bdf)
        self.updir = os.path.join(root, "bus", "pci", "devices", self.upbdf)
        self.gfd = os.open(os.path.join(self.dir, "config"), os.O_RDWR)
        self.ufd = os.open(os.path.join(self.updir, "config"), os.O_RDWR)
        self.barfd = os.open(os.path.join(self.dir, "resource0"), os.O_RDWR)
        if os.fstat(self.barfd).st_size < BAR_LEN:
            raise RuntimeError("resource0 too small")
        self.mm = mmap.mmap(self.barfd, BAR_LEN, flags=mmap.MAP_SHARED, prot=mmap.PROT_READ | mmap.PROT_WRITE, offset=0)
        self.gcap = self.gcfg32(0x34) & 0xFF
        # proper chain walk
        self.gcap = self._cap(self.gfd)
        self.ucap = self._cap(self.ufd)
    def _cap(self, fd):
        ptr = os.pread(fd, 1, 0x34)[0] & 0xFC
        seen = set()
        while ptr and ptr not in seen and 0x40 <= ptr <= 0xFC:
            seen.add(ptr); v = struct.unpack("<I", os.pread(fd, 4, ptr))[0]
            if (v & 0xFF) == 0x10: return ptr
            ptr = (v >> 8) & 0xFC
        raise RuntimeError("PCIe capability not found")
    def gcfg32(self, off): return struct.unpack("<I", os.pread(self.gfd, 4, off))[0]
    def gcfg16(self, off): return struct.unpack("<H", os.pread(self.gfd, 2, off))[0]
    def gw16(self, off, val):
        if os.pwrite(self.gfd, struct.pack("<H", val & 0xFFFF), off) != 2: raise IOError("short g cfg write")
    def gw32(self, off, val):
        if os.pwrite(self.gfd, struct.pack("<I", val & 0xFFFFFFFF), off) != 4: raise IOError("short g cfg write32")
    def gw8(self, off, val):
        if os.pwrite(self.gfd, bytes([val & 0xFF]), off) != 1: raise IOError("short g cfg write8")
    def ucfg32(self, off): return struct.unpack("<I", os.pread(self.ufd, 4, off))[0]
    def ucfg16(self, off): return struct.unpack("<H", os.pread(self.ufd, 2, off))[0]
    def uw16(self, off, val):
        if os.pwrite(self.ufd, struct.pack("<H", val & 0xFFFF), off) != 2: raise IOError("short u cfg write")
    def bar32(self, off): return struct.unpack_from("<I", self.mm, off)[0]
    def barw(self, off, val):
        struct.pack_into("<I", self.mm, off, val & 0xFFFFFFFF)
        time.sleep(0.02)
        return self.bar32(off)
    def close(self):
        for x in ("mm", "barfd", "gfd", "ufd"):
            v = getattr(self, x, None)
            if v is None: continue
            try: v.close() if x == "mm" else os.close(v)
            except Exception: pass
            setattr(self, x, None)

class Up:
    """Read-only-ish upstream view, separate from Dev.ufd reopen for probing."""
    pass


def dec_width_field(v):
    code = (v >> 27) & 0x1F
    return code


def link_lines(dev):
    gcap, ucap = dev.gcap, dev.ucap
    gl = dev.gcfg32(gcap + 0x0C); gs = dev.gcfg16(gcap + 0x12); gc = dev.gcfg16(gcap + 0x10); gt = dev.gcfg16(gcap + 0x30)
    g2 = dev.gcfg32(gcap + 0x2C)
    ul = dev.ucfg32(ucap + 0x0C); us = dev.ucfg16(ucap + 0x12); uc = dev.ucfg16(ucap + 0x10); ut = dev.ucfg16(ucap + 0x30)
    lc = dev.bar32(R_LINKCFG); pw = dev.bar32(R_WIDTH); mir = dev.bar32(R_MIRROR_LNKCAP); mirs = dev.bar32(R_MIRROR_LNKCTLSTA)
    out = []
    out.append("GPU      %s cap@%s LNKCAP=%s(maxspd=%d,maxwidth=x%d) LNKCAP2=%s" % (dev.bdf, h(gcap), h(gl), gl & 0xF, (gl >> 4) & 0x3F, h(g2)))
    out.append("         LNKCTL=%s TLS=%d | LNKSTA=%s speed_code=%d width=x%d training=%d | BAR mirror LNKCAP=%s LNKCTLSTA=%s" % (h(gc), gt & 0xF, h(gs), gs & 0xF, (gs >> 4) & 0x3F, (gs >> 11) & 1, h(mir), h(mirs)))
    out.append("UPSTREAM %s cap@%s LNKCAP=%s(maxspd=%d,maxwidth=x%d) LNKCAP2=%s" % (dev.upbdf, h(ucap), h(ul), ul & 0xF, (ul >> 4) & 0x3F, h(dev.ucfg32(ucap + 0x2C))))
    out.append("         LNKCTL=%s TLS=%d | LNKSTA=%s speed_code=%d width=x%d training=%d" % (h(uc), ut & 0xF, h(us), us & 0xF, (us >> 4) & 0x3F, (us >> 11) & 1))
    out.append("BAR0     0x8C040=%s width[31:27]=%d speed[19:18]=%d COMMIT=%d | 0x8C080 PPCI_2.WIDTH=%s (low16=%s)" % (h(lc), dec_width_field(lc), (lc >> 18) & 3, lc & 1, h(pw), h(pw & 0xFFFF)))
    out.append("BAR0     PRIV=%s PUNITS=%s LTSSM=%s VSEC_HIER=%s PL_RATE=%s CYA=%s UNK300=%s" % (h(dev.bar32(R_PRIV)), h(dev.bar32(R_PUNITS)), h(dev.bar32(R_LTSSM)), h(dev.bar32(R_VSEC_HIER)), h(dev.bar32(R_PL_RATE)), h(dev.bar32(R_CYA)), h(dev.bar32(R_UNK300))))
    return "\n".join(out)


def status_snapshot(dev):
    return (dev.gcfg16(dev.gcap + 0x12), dev.ucfg16(dev.ucap + 0x12), dev.bar32(R_WIDTH), dev.bar32(R_LINKCFG))


def keeper_running():
    path = "/run/p102-gen2d.lock"
    if not os.path.exists(path): return False
    fd = os.open(path, os.O_RDWR)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def require_keeper_stopped():
    if keeper_running():
        raise RuntimeError("p102-gen2d keeper is still running and would fight width changes; stop it first")


def cmd_status(args, dev):
    log("=== STATUS (read-only) %s ===" % dev.bdf)
    log("\n" + link_lines(dev))
    return True


def save_warm_backup(args, dev):
    os.makedirs(os.path.join(args.workdir, "backups"), exist_ok=True)
    p = os.path.join(args.workdir, "backups", "prewidth_%s_%s.json" % (dev.bdf.replace(":", "_").replace(".", "_"), datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")))
    regs = (R_MIRROR_LNKCAP, R_MIRROR_LNKCAP2, R_MIRROR_LNKCTLSTA, R_PRIV, R_VSEC_DEV, R_VSEC_HIER, R_LTSSM, R_LINKCFG, R_PL_RATE, R_CYA, R_UNK300, R_WIDTH, R_PUNITS, 0x8E110, 0x8E11C, 0x8E120, 0x8E12C)
    data = {"created_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(), "bdf": dev.bdf, "upstream": dev.upbdf,
            "gcap": dev.gcap, "ucap": dev.ucap, "gpu_config_hex": os.pread(dev.gfd, 4096, 0).hex(), "up_config_hex": os.pread(dev.ufd, 4096, 0).hex(),
            "bar0": {"0x%05X" % o: dev.bar32(o) for o in regs}, "link_text": link_lines(dev)}
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(fd, (json.dumps(data, indent=1) + "\n").encode()); os.fsync(fd)
    finally: os.close(fd)
    os.chmod(p, 0o644)
    log("saved warm pre-width snapshot: %s" % p)
    return p


def cmd_arm16(args, dev):
    log("=== ARM16: set only 0x8C040[31:27] to x16 declaration ===")
    require_keeper_stopped()
    s = status_snapshot(dev)
    log("before:\n" + link_lines(dev))
    if s[0] & 0xF < 2 or s[1] & 0xF < 2:
        # The CMP100-100 native-width protocol arms BEFORE nvidia init, when
        # the freshly reset endpoint is still at Gen1.  Permit only that very
        # specific cold/pre-init state, and only when explicitly requested.
        if not args.allow_cold:
            raise RuntimeError("link not at Gen2 before arm; for a deliberately reset/unbound pre-init card pass --allow-cold")
        if (s[0] & 0xF) != 1 or ((s[0] >> 4) & 0x3F) != 4 or ((s[1] >> 4) & 0x3F) != 4:
            raise RuntimeError("--allow-cold requires Gen1 x4 training state; got GPU LNKSTA=%s UP LNKSTA=%s" % (h(s[0]), h(s[1])))
        if (dev.gcfg32(dev.gcap + 0x0C) & 0xF) >= 2:
            raise RuntimeError("--allow-cold but endpoint already advertises Gen2; unexpected state")
    p = save_warm_backup(args, dev)
    old = dev.bar32(R_LINKCFG)
    if bad(old) or old & 1:
        raise RuntimeError("LINKCFG untrusted/COMMIT: %s" % h(old))
    code = dec_width_field(old)
    if code != 4:
        raise RuntimeError("expected current width code 4 (x4), got %d in %s; refusing blind change" % (code, h(old)))
    if args.allow_cold and old != 0x20089000:
        raise RuntimeError("cold pre-init LINKCFG expected 0x20089000, got %s; refusing" % h(old))
    new = (old & ~WIDTH_MASK) | 0x80000000
    log("BAR0 write 0x8C040 %s -> %s (lower27 preserved=%s)" % (h(old), h(new), h(new & 0x07FFFFFF)))
    back = dev.barw(R_LINKCFG, new)
    log("readback 0x8C040=%s %s" % (h(back), "OK" if back == new else "MISMATCH"))
    if back != new:
        return False
    # Observe only; no retrain in this phase.
    last = None; t0 = time.monotonic()
    while time.monotonic() - t0 < args.observe_s:
        try:
            cur = status_snapshot(dev)
            if cur != last:
                log("  t=%.2fs GPUSTA=%s width=0x%X UPSTA=%s PPCI_WIDTH=%s LNKCAP=%s" % (time.monotonic() - t0, h(cur[0]), cur[1], h(cur[1]), h(cur[2]), h(dev.gcfg32(dev.gcap + 0x0C))))
                last = cur
        except Exception as e:
            log("  observe error: %s: %s" % (type(e).__name__, e))
        time.sleep(0.05)
    log("after arm (no retrain):\n" + link_lines(dev))
    return True


def poll_after(args, dev, seconds):
    last = None; t0 = time.monotonic()
    while time.monotonic() - t0 < seconds:
        try:
            # During a fresh Detect only read PCI config space (never GPU BAR0)
            # until both ends report a trained link again.
            gs = dev.gcfg16(dev.gcap + 0x12)
            us = dev.ucfg16(dev.ucap + 0x12)
            if (gs & 0xF) >= 1 and (us & 0xF) >= 1 and ((gs >> 4) & 0x3F) >= 1 and ((us >> 4) & 0x3F) >= 1 and ((gs >> 11) & 1) == 0 and ((us >> 11) & 1) == 0:
                try:
                    cur = (gs, us, dev.bar32(R_WIDTH), dev.bar32(R_LINKCFG))
                except Exception:
                    cur = (gs, us, 0xDEADBEEF, 0xDEADBEEF)
            else:
                cur = (gs, us, 0, 0)
            if cur != last:
                log("  t=%.3fs GPU_LNKSTA=%s speed=%d width=x%d training=%d | UP_LNKSTA=%s speed=%d width=x%d training=%d | PPCI_WIDTH=%s LINKCFG=%s" % (time.monotonic() - t0, h(cur[0]), cur[0] & 0xF, (cur[0] >> 4) & 0x3F, (cur[0] >> 11) & 1, h(cur[1]), cur[1] & 0xF, (cur[1] >> 4) & 0x3F, (cur[1] >> 11) & 1, h(cur[2]), h(cur[3])))
                last = cur
            if (cur[0] >> 4) & 0x3F == 16 and (cur[1] >> 4) & 0x3F == 16 and (cur[0] & 0xF) >= 1 and (cur[1] & 0xF) >= 1 and ((cur[0] >> 11) & 1) == 0 and ((cur[1] >> 11) & 1) == 0:
                return cur
        except Exception as e:
            log("  poll error: %s: %s" % (type(e).__name__, e))
        time.sleep(0.03)
    return last


def root_retrain(dev, logit=True):
    ctl = dev.ucfg16(dev.ucap + 0x10)
    dev.uw16(dev.ucap + 0x10, ctl | 0x20)
    time.sleep(0.03)
    if logit: log("root retrain: upstream LNKCTL %s -> %s (self-clearing bit5)" % (h(ctl), h(ctl | 0x20)))


def cmd_retrain(args, dev):
    log("=== RETRAIN: conventional Retrain Link with current width declaration ===")
    require_keeper_stopped()
    log("before:\n" + link_lines(dev))
    for n in range(1, args.attempts + 1):
        root_retrain(dev)
        log("attempt %d root-only" % n)
        cur = poll_after(args, dev, args.poll_s)
        if cur is not None and ((cur[0] >> 4) & 0x3F) == 16 and ((cur[1] >> 4) & 0x3F) == 16 and (cur[0] & 0xF) == 2 and (cur[1] & 0xF) == 2 and ((cur[0] >> 11) & 1) == 0:
            log("SUCCESS: Gen2 x16 observed on both ends"); log(link_lines(dev)); return True
        log("after attempt %d: GPU LNKSTA=%s UP LNKSTA=%s PPCI_WIDTH=%s" % (n, h(cur[0]), h(cur[1]), h(cur[2])))
    log("RESULT: conventional retrain did not change trained width"); log(link_lines(dev)); return False


def cmd_detect(args, dev):
    log("=== DETECT experiment: full root-port Link Disable/Detect cycle, then root retrain ===")
    require_keeper_stopped()
    log("before:\n" + link_lines(dev))
    old_lc = dev.bar32(R_LINKCFG)
    if dec_width_field(old_lc) != 16:
        raise RuntimeError("width declaration is not armed x16 (0x8C040=%s); run arm16 first" % h(old_lc))
    # Save current root state to restore after the cycle.
    ctl_orig = dev.ucfg16(dev.ucap + 0x10)
    tls_orig = dev.ucfg16(dev.ucap + 0x30)
    log("root original LNKCTL=%s LNKCTL2=%s(TLS=%d)" % (h(ctl_orig), h(tls_orig), tls_orig & 0xF))
    # Lower target speed to Gen1 during initial Detect to avoid an unstable higher-speed bring-up.
    tls_low = (tls_orig & ~0xF) | 1
    dev.uw16(dev.ucap + 0x30, tls_low)
    log("root TLS %d -> 1 for Detect: LNKCTL2=%s (readback %s)" % (tls_orig & 0xF, h(tls_low), h(dev.ucfg16(dev.ucap + 0x30))))
    # PCIe Link Disable = LNKCTL bit4. Do not touch GPU config/MMIO until cleared.
    log("setting root LNKCTL.LinkDisable=1: %s -> %s; holding %.0f ms with NO GPU accesses" % (h(ctl_orig), h(ctl_orig | 0x10), args.hold_ms))
    dev.uw16(dev.ucap + 0x10, ctl_orig | 0x10)
    time.sleep(args.hold_ms / 1000.0)
    log("clearing LinkDisable: %s -> %s (PCIe Detect begins)" % (h(ctl_orig | 0x10), h(ctl_orig)))
    dev.uw16(dev.ucap + 0x10, ctl_orig)
    if args.post_clear_wait > 0:
        # Give the PHY time to finish initial training without ANY config/MMIO
        # polling of the endpoint or re-writing LinkDisable.
        log("post-clear quiet wait %.2f s (no GPU config/MMIO polling)" % args.post_clear_wait)
        time.sleep(args.post_clear_wait)
    cur = poll_after(args, dev, args.poll_s)
    if cur is None:
        log("NO readable link state after Detect; endpoint may be unavailable"); return False
    log("after Detect: GPU_LNKSTA=%s UP_LNKSTA=%s PPCI_WIDTH=%s" % (h(cur[0]), h(cur[1]), h(cur[2])))
    # Restore higher target speed for Gen2 promotion, then request Gen2.
    dev.uw16(dev.ucap + 0x30, tls_orig)
    log("restored root LNKCTL2=%s(TLS=%d)" % (h(dev.ucfg16(dev.ucap + 0x30)), dev.ucfg16(dev.ucap + 0x30) & 0xF))
    if ((cur[0] >> 4) & 0x3F) != 16 or ((cur[1] >> 4) & 0x3F) != 16:
        log("RESULT: Detect did not produce x16; no Gen2 promotion attempted"); log(link_lines(dev)); return False
    log("X16 TRAINED at Gen%d; now promote to Gen2 with bounded root retrains" % (cur[1] & 0xF))
    for n in range(1, args.attempts + 1):
        # Make sure GPU BAR speed request is Gen2 (lower27 unchanged by arm16; currently speed field should be1).
        lc = dev.bar32(R_LINKCFG)
        if bad(lc) or lc & 1:
            log("LINKCFG untrusted/COMMIT: %s" % h(lc)); break
        if ((lc >> 18) & 3) != 1:
            new = (lc & ~0x000C0000) | 0x00040000
            back = dev.barw(R_LINKCFG, new)
            log("GPU LINKCFG speed request %s -> %s readback=%s" % (h(lc), h(new), h(back)))
        root_retrain(dev)
        log("Gen2 promotion attempt %d" % n)
        cur = poll_after(args, dev, args.poll_s)
        if cur is not None and (cur[0] & 0xF) == 2 and (cur[1] & 0xF) == 2 and ((cur[0] >> 4) & 0x3F) == 16 and ((cur[1] >> 4) & 0x3F) == 16 and ((cur[0] >> 11) & 1) == 0:
            log("SUCCESS: physical Gen2 x16 on both ends"); log(link_lines(dev)); return True
        log("after promotion attempt %d: GPU LNKSTA=%s UP LNKSTA=%s PPCI_WIDTH=%s" % (n, h(cur[0]), h(cur[1]), h(cur[2])))
    log("RESULT: width changed but Gen2 promotion not confirmed; see state above"); log(link_lines(dev)); return False


def _rmw32(dev, off, name, clear=0, set_=0, mask=None, value=None, readback_alt=()):
    old = dev.bar32(off)
    if bad(old):
        raise RuntimeError("%s: BAR0[%s] reads sentinel %s before write" % (name, h(off), h(old)))
    new = ((old & ~mask) | (value & mask)) if mask is not None else ((old & ~clear) | set_)
    new &= 0xFFFFFFFF
    if off == R_LINKCFG:
        if old & 1 or new & 1:
            raise RuntimeError("LINKCFG COMMIT guard old=%s new=%s" % (h(old), h(new)))
        if dec_width_field(old) != 16 or dec_width_field(new) != 16:
            raise RuntimeError("LINKCFG width guard failed old=%s new=%s" % (h(old), h(new)))
    if off == R_PUNITS and (old & 0xFFFFFF00):
        raise RuntimeError("PUNITS upper bits nonzero %s" % h(old))
    if new == old:
        log("  NOOP %-25s BAR0[%s] already %s" % (name, h(off), h(old)))
        return False
    back = dev.barw(off, new)
    log("  WRITE %-24s BAR0[%s] %s -> %s readback=%s %s" % (name, h(off), h(old), h(new), h(back), "OK" if (back == new or back in readback_alt) else "MISMATCH"))
    if back != new and back not in readback_alt:
        raise RuntimeError("readback mismatch at %s" % h(off))
    return True


def cmd_promote(args, dev):
    log("=== PROMOTE: keep physical x16, latch Gen2 declaration and train Gen2 x16 ===")
    require_keeper_stopped()
    log("before:\n" + link_lines(dev))
    gs = dev.gcfg16(dev.gcap + 0x12); us = dev.ucfg16(dev.ucap + 0x12)
    if ((gs >> 4) & 0x3F) != 16 or ((us >> 4) & 0x3F) != 16 or ((gs >> 11) & 1) != 0:
        raise RuntimeError("both ends are not trained x16 now (GPU LNKSTA=%s UP LNKSTA=%s)" % (h(gs), h(us)))
    lc = dev.bar32(R_LINKCFG)
    if lc != 0x80085800:
        raise RuntimeError("expected post-init width16 Gen1 word 0x80085800, got %s; refusing" % h(lc))
    log("applying the empirically successful P102 short live group, preserving width[31:27]=16:")
    _rmw32(dev, R_LTSSM, "LTSSM trigger", mask=0x0F, value=0x06)
    _rmw32(dev, R_PUNITS, "PUNITS.PCI", mask=0x81, value=0x81)
    _rmw32(dev, R_PRIV, "PRIV_MISC_1 release gate", clear=0x00006000)
    _rmw32(dev, R_CYA, "CYA_0 clear DIS_G2", clear=0x00000004)
    _rmw32(dev, R_UNK300, "UNK300 clear bit4", clear=0x00000010)
    _rmw32(dev, R_LINKCFG, "LINKCFG speed=Gen2 keep x16", mask=0x000C0000, value=0x00040000)
    _rmw32(dev, R_PL_RATE, "PL_LINK_RATE target", mask=0x000F0000, value=0x00020000)
    _rmw32(dev, R_VSEC_HIER, "VSEC_HIERARCHY", clear=1 << 12, set_=1)
    time.sleep(0.05)
    l2 = dev.gcfg32(dev.gcap + 0x2C); lncap = dev.gcfg32(dev.gcap + 0x0C)
    log("after group: LNKCAP=%s(maxspd=%d,maxwidth=x%d) LNKCAP2=%s EXP_HEAD=%s LINKCFG=%s PPCI_WIDTH=%s" %
        (h(lncap), lncap & 0xF, (lncap >> 4) & 0x3F, h(l2), h(dev.bar32(0x88078)), h(dev.bar32(R_LINKCFG)), h(dev.bar32(R_WIDTH))))
    if (l2 & 0x6) != 0x6:
        log("RESULT: declaration did not latch Gen2"); return False
    # TLS=2 on both ends, preserving other bits.
    for name, getter, setter, off in (("GPU", dev.gcfg16, dev.gw16, dev.gcap + 0x30), ("upstream", dev.ucfg16, dev.uw16, dev.ucap + 0x30)):
        old = getter(off); new = (old & ~0xF) | 2
        if old != new:
            setter(off, new); time.sleep(0.02)
        back = getter(off)
        log("  TLS %-8s was 0x%04X -> target 0x%04X readback 0x%04X (TLS=%d)" % (name, old, new, back, back & 0xF))
        if (back & 0xF) != 2:
            raise RuntimeError("TLS did not stick on %s" % name)
    for n in range(1, args.attempts + 1):
        ctl = dev.ucfg16(dev.ucap + 0x10)
        root_retrain(dev)
        log("Gen2 promotion attempt %d" % n)
        cur = poll_after(args, dev, args.poll_s)
        if cur is None:
            log("  no status"); return False
        log("after attempt %d: GPU LNKSTA=%s UP LNKSTA=%s PPCI_WIDTH=%s LINKCFG=%s" % (n, h(cur[0]), h(cur[1]), h(cur[2]), h(cur[3])))
        if (cur[0] & 0xF) == 2 and (cur[1] & 0xF) == 2 and ((cur[0] >> 4) & 0x3F) == 16 and ((cur[1] >> 4) & 0x3F) == 16 and ((cur[0] >> 11) & 1) == 0:
            log("SUCCESS: PHYSICAL Gen2 x16 confirmed on both ends")
            log(link_lines(dev)); return True
        # Between attempts allow a small settle gap; retrain again if still Gen1 x16.
        time.sleep(0.15)
    log("RESULT: Gen2 x16 not confirmed; see state"); log(link_lines(dev)); return False


def cmd_fixbars(args, dev):
    """After an unbound endpoint bus reset / fresh Detect, Linux leaves PCI
    command/BAR registers cleared while sysfs still remembers the old window.
    Put back the original command and BAR words captured in the latest
    prewidth backup of THIS bdf (no link retrain is triggered by these writes).
    """
    log("=== FIXBARS: restore PCI command and BAR decoding from original snapshot ===")
    require_keeper_stopped()
    pat = os.path.join(args.workdir, "backups", "prewidth_%s_*.json" % dev.bdf.replace(":", "_").replace(".", "_"))
    import glob
    files = sorted(glob.glob(pat))
    if not files:
        raise RuntimeError("no prewidth backup matching %s" % pat)
    b = json.load(open(files[-1]))
    if b["bdf"] != dev.bdf:
        raise RuntimeError("backup bdf mismatch")
    orig = bytes.fromhex(b["gpu_config_hex"])
    def r16(o): return struct.unpack("<H", os.pread(dev.gfd, 2, o))[0]
    def r32(o): return struct.unpack("<I", os.pread(dev.gfd, 4, o))[0]
    log("using original snapshot: %s" % files[-1])
    log("before: cmd=%s LNKSTA=%s LNKCAP=%s BAR0=%s" % (h(r16(4)), h(r16(dev.gcap + 0x12)), h(dev.gcfg32(dev.gcap + 0x0C)), h(r32(0x10))))
    # Disable decode while programming BARs, then restore original command word.
    os.pwrite(dev.gfd, struct.pack("<H", 0), 4)
    for o in (0x10, 0x14, 0x1c):
        os.pwrite(dev.gfd, orig[o:o + 4], o)
    for o in (0x18, 0x20):
        os.pwrite(dev.gfd, orig[o:o + 4], o)
    os.pwrite(dev.gfd, orig[4:6], 4)
    time.sleep(0.2)
    log("after:  cmd=%s LNKSTA=%s LNKCAP=%s BAR0=%s" % (h(r16(4)), h(r16(dev.gcap + 0x12)), h(dev.gcfg32(dev.gcap + 0x0C)), h(r32(0x10))))
    # Report BAR0 is readable again through a fresh mapping only via a new process.
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("phase", choices=("status", "arm16", "retrain", "detect", "promote", "fixbars"))
    ap.add_argument("--bdf", default="0000:51:00.0")
    ap.add_argument("--upstream", default="0000:50:02.0")
    ap.add_argument("--workdir", default=os.path.dirname(os.path.abspath(__file__)))
    ap.add_argument("--sysfs-root", default="/sys")
    ap.add_argument("--observe-s", type=float, default=1.5)
    ap.add_argument("--attempts", type=int, default=2)
    ap.add_argument("--poll-s", type=float, default=2.0)
    ap.add_argument("--hold-ms", type=float, default=200.0)
    ap.add_argument("--allow-cold", action="store_true", help="permit arm16 on deliberately reset/unbound pre-init endpoint at Gen1 x4 (expected 0x8C040=0x20089000)")
    ap.add_argument("--post-clear-wait", type=float, default=0.0, help="quiet seconds after clearing LinkDisable before polling (try 3 for a marginal x16 link)")
    args = ap.parse_args()
    if os.geteuid() != 0:
        print("ERROR: root required", file=sys.stderr); return 2
    dev = None
    try:
        dev = Dev(args.sysfs_root, args.bdf, args.upstream)
        vid, did = struct.unpack("<HH", os.pread(dev.gfd, 4, 0))
        if (vid, did) != (VID, DID): raise RuntimeError("not P102-100: %04x:%04x" % (vid, did))
        fn = {"status": cmd_status, "arm16": cmd_arm16, "retrain": cmd_retrain, "detect": cmd_detect, "promote": cmd_promote, "fixbars": cmd_fixbars}[args.phase]
        ok = fn(args, dev)
        log("==== phase=%s %s ====" % (args.phase, "OK" if ok else "NOT_ACHIEVED"))
        return 0 if ok else 1
    except Exception as e:
        log("!!!! ERROR: %s: %s" % (type(e).__name__, e)); return 3
    finally:
        if dev is not None: dev.close()

if __name__ == "__main__":
    sys.exit(main())
